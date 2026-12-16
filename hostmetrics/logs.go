package main

import (
	"bufio"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"syscall"
	"time"
)

// The logs of the containers: POST /logs returns the lines Docker's json-file driver wrote since a
// cursor, with the container's name, service and stack. hostmetrics keeps no state and knows no
// destination: the reader (the metrics project) keeps the cursor and stores the lines, like it
// scrapes /metrics. See README.md.

// A container's log: <id>/<id>-json.log, rotated by Docker into <id>-json.log.1, .2 … (max-file).
var containerIDRe = regexp.MustCompile(`^[0-9a-f]{64}$`)

const (
	// DefaultLogBytes: what one request reads at most (of the log files), unless asked for less.
	DefaultLogBytes = 4 << 20
	// MaxLogBytes caps max_bytes of a request.
	MaxLogBytes = 32 << 20
	// minContainerBytes: the least share of a container in a request's budget.
	minContainerBytes = 256 << 10
	// MaxMessageBytes: a longer message (Docker splits a line into 16 KiB parts) is cut.
	MaxMessageBytes = 256 << 10
	// maxRotated: the rotated files looked at (<id>-json.log.1 … .9; deploy keeps 2).
	maxRotated = 9
)

// LogPosition in a container's log: the file (its inode, which stays through a rotation's rename)
// and the offset after the last message read.
type LogPosition struct {
	Inode  uint64 `json:"ino"`
	Offset int64  `json:"off"`
}

// LogCursor: the position of each container, by its id.
type LogCursor map[string]LogPosition

type logsRequest struct {
	Cursor   LogCursor `json:"cursor"`
	MaxBytes int64     `json:"max_bytes"`
}

// LogEntry: one message of a container (the parts of a split line joined, the newline dropped).
type LogEntry struct {
	Time      time.Time `json:"time"`
	Stream    string    `json:"stream"`
	Log       string    `json:"log"`
	Truncated bool      `json:"truncated,omitempty"`
	Container string    `json:"container"`
	Service   string    `json:"service,omitempty"`
	Stack     string    `json:"stack,omitempty"`
}

type logsResponse struct {
	Cursor  LogCursor  `json:"cursor"`
	Entries []LogEntry `json:"entries"`
	// More: something is left to read (the budget ran out): ask again at once.
	More bool `json:"more"`
	// Errors: containers whose log could not be read (the others are read).
	Errors []string `json:"errors,omitempty"`
}

// dockerLine: a line of the json-file driver.
type dockerLine struct {
	Log    string    `json:"log"`
	Stream string    `json:"stream"`
	Time   time.Time `json:"time"`
}

// logFile: one file of a container's log, oldest first.
type logFile struct {
	path  string
	inode uint64
	size  int64
}

// ServeLogs: POST /logs {"cursor": {...}, "max_bytes": n} → {"cursor", "entries", "more"}.
func (c *Collector) ServeLogs(w http.ResponseWriter, r *http.Request) {
	var req logsRequest
	if err := json.NewDecoder(io.LimitReader(r.Body, 4<<20)).Decode(&req); err != nil && !errors.Is(err, io.EOF) {
		http.Error(w, "bad request: "+err.Error(), http.StatusBadRequest)
		return
	}
	resp, err := c.ReadLogs(req.Cursor, req.MaxBytes)
	if err != nil {
		http.Error(w, err.Error(), http.StatusInternalServerError)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(resp)
}

// ReadLogs reads the messages after the cursor: maxBytes of the files (DefaultLogBytes when 0)
// shared by the containers, at least minContainerBytes each. A container not in the cursor is read from the start of its current file; the cursor
// returned holds the containers that still have a directory.
func (c *Collector) ReadLogs(cursor LogCursor, maxBytes int64) (*logsResponse, error) {
	if maxBytes <= 0 {
		maxBytes = DefaultLogBytes
	}
	maxBytes = min(maxBytes, MaxLogBytes)
	dirs, err := os.ReadDir(c.Containers)
	if err != nil {
		return nil, err
	}
	var ids []string
	for _, d := range dirs {
		if d.IsDir() && containerIDRe.MatchString(d.Name()) {
			ids = append(ids, d.Name())
		}
	}
	slices.Sort(ids)
	resp := &logsResponse{Cursor: LogCursor{}, Entries: []LogEntry{}}
	share := max(maxBytes/int64(max(len(ids), 1)), minContainerBytes)
	for _, id := range ids {
		pos, known := cursor[id]
		files, err := c.logFiles(id)
		if err != nil {
			resp.Errors = append(resp.Errors, fmt.Sprintf("%.12s: %v", id, err))
			if known {
				resp.Cursor[id] = pos
			}
			continue
		}
		if len(files) == 0 {
			continue // no json-file log (another driver, or nothing written yet)
		}
		cfg, err := c.readConfig(id)
		if err != nil {
			resp.Errors = append(resp.Errors, fmt.Sprintf("%.12s: %v", id, err))
			if known {
				resp.Cursor[id] = pos
			}
			continue
		}
		meta := LogEntry{
			Container: strings.TrimPrefix(cfg.Name, "/"),
			Service:   cfg.Config.Labels["com.docker.swarm.service.name"],
			Stack:     cfg.Config.Labels["com.docker.stack.namespace"],
		}
		entries, next, more, err := readContainerLog(files, pos, known, share, meta)
		if err != nil {
			resp.Errors = append(resp.Errors, fmt.Sprintf("%s: %v", meta.Container, err))
		}
		resp.Entries = append(resp.Entries, entries...)
		resp.Cursor[id] = next
		resp.More = resp.More || more
	}
	return resp, nil
}

// logFiles: the files of a container's log, oldest first (…, .2, .1, the current one).
func (c *Collector) logFiles(id string) ([]logFile, error) {
	base := filepath.Join(c.Containers, id, id+"-json.log")
	var files []logFile
	for i := maxRotated; i >= 0; i-- {
		path := base
		if i > 0 {
			path += "." + strconv.Itoa(i)
		}
		st, err := os.Stat(path)
		if errors.Is(err, os.ErrNotExist) {
			continue
		}
		if err != nil {
			return nil, err
		}
		f := logFile{path: path, size: st.Size()}
		if sys, ok := st.Sys().(*syscall.Stat_t); ok {
			f.inode = uint64(sys.Ino)
		}
		files = append(files, f)
	}
	return files, nil
}

// readContainerLog reads from the position on through the newer files, within the budget. The
// position returned is after the last whole message read: a message still being written (a line
// without its newline, a split line without its last part) at the end of the current file is left
// for the next request. more: the budget stopped it before the end.
func readContainerLog(files []logFile, pos LogPosition, known bool, budget int64, meta LogEntry) ([]LogEntry, LogPosition, bool, error) {
	start, offset := len(files)-1, int64(0)
	if known {
		start = -1
		for i, f := range files {
			if f.inode == pos.Inode {
				start, offset = i, pos.Offset
				break
			}
		}
		if start < 0 {
			start = 0 // the file of the position was rotated away: from the oldest one kept
		}
		if offset > files[start].size {
			offset = 0 // truncated
		}
	}
	var entries []LogEntry
	current := LogPosition{Inode: files[start].inode, Offset: offset}
	for i := start; i < len(files); i++ {
		f, last := files[i], i == len(files)-1
		if i > start {
			offset = 0
		}
		got, end, read, err := readLogFile(f, offset, budget, last, meta)
		entries = append(entries, got...)
		budget -= read
		current = LogPosition{Inode: f.inode, Offset: end}
		if err != nil {
			return entries, current, false, err
		}
		if end < f.size {
			// Stopped inside the file: by the budget, or by a message still being written.
			return entries, current, budget <= 0, nil
		}
		if budget <= 0 {
			return entries, current, !last, nil
		}
	}
	return entries, current, false, nil
}

// readLogFile reads the messages of one file from the offset: they, the offset after the last
// whole message and the bytes read. The budget may be passed to finish the first message (one
// larger than the budget would stop the log for good). In the current file (last) a message
// without its end is left unread; the end of a rotated file ends its message.
func readLogFile(f logFile, offset, budget int64, last bool, meta LogEntry) ([]LogEntry, int64, int64, error) {
	fh, err := os.Open(f.path)
	if err != nil {
		return nil, offset, 0, err
	}
	defer fh.Close()
	if _, err := fh.Seek(offset, io.SeekStart); err != nil {
		return nil, offset, 0, err
	}
	br := bufio.NewReaderSize(fh, 64<<10)
	var (
		entries   []LogEntry
		pending   *LogEntry // a split line being joined
		pendingSz int
		committed = offset // after the last whole message
		at        = offset // after the last line read
		eof       bool
	)
	flush := func() {
		if pending != nil {
			entries = append(entries, *pending)
			pending, pendingSz = nil, 0
		}
		committed = at
	}
	for at-offset < budget || (committed == offset && pending != nil) {
		line, err := br.ReadBytes('\n')
		if len(line) == 0 || line[len(line)-1] != '\n' {
			// The end of the file: a line still being written is not read.
			if err != nil && !errors.Is(err, io.EOF) {
				return entries, committed, at - offset, err
			}
			eof = true
			break
		}
		at += int64(len(line))
		var dl dockerLine
		if json.Unmarshal(line, &dl) != nil {
			flush() // not a json-file line: skipped (and ends a split one)
			continue
		}
		text, complete := strings.CutSuffix(dl.Log, "\n")
		if pending == nil {
			e := meta
			e.Time, e.Stream = dl.Time, dl.Stream
			pending = &e
		}
		if room := MaxMessageBytes - pendingSz; len(text) > room {
			text, pending.Truncated = text[:max(room, 0)], true
		}
		pending.Log += text
		pendingSz += len(text)
		if complete {
			flush()
		}
	}
	if eof && pending != nil && !last {
		flush()
	}
	return entries, committed, at - offset, nil
}
