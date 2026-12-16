package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

const logID = "1111111111111111111111111111111111111111111111111111111111111111"

// logDir: a containers directory with one container of the money stack, its Env a secret.
func logDir(t *testing.T) (*Collector, string) {
	t.Helper()
	root := t.TempDir()
	dir := filepath.Join(root, logID)
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	cfg := `{"Name":"/money_money-go.1.abc","State":{"Running":true},"Config":{"Env":["SECRET=never-shown"],
		"Labels":{"com.docker.stack.namespace":"money","com.docker.swarm.service.name":"money_money-go"}}}`
	if err := os.WriteFile(filepath.Join(dir, "config.v2.json"), []byte(cfg), 0o644); err != nil {
		t.Fatal(err)
	}
	c := newCollector()
	c.Containers = root
	return c, filepath.Join(dir, logID+"-json.log")
}

var logTime = time.Date(2026, 12, 16, 10, 0, 0, 0, time.UTC)

// line: a json-file line of the message part (a newline ends the message).
func line(i int, msg string) string {
	b, _ := json.Marshal(dockerLine{Log: msg, Stream: "stdout", Time: logTime.Add(time.Duration(i) * time.Second)})
	return string(b) + "\n"
}

func appendLog(t *testing.T, path string, lines ...string) {
	t.Helper()
	f, err := os.OpenFile(path, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o644)
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	if _, err := f.WriteString(strings.Join(lines, "")); err != nil {
		t.Fatal(err)
	}
}

func messages(entries []LogEntry) []string {
	var out []string
	for _, e := range entries {
		out = append(out, e.Log)
	}
	return out
}

func read(t *testing.T, c *Collector, cur LogCursor, max int64) *logsResponse {
	t.Helper()
	resp, err := c.ReadLogs(cur, max)
	if err != nil {
		t.Fatal(err)
	}
	if len(resp.Errors) > 0 {
		t.Fatalf("errors: %v", resp.Errors)
	}
	return resp
}

func TestReadLogs(t *testing.T) {
	c, path := logDir(t)
	appendLog(t, path,
		line(1, "one\n"),
		line(2, "split "), line(3, "in parts\n"), // Docker's parts of a long line
		"not json\n",
		line(4, "two\n"),
		`{"log":"being writ`, // a line still being written
	)
	resp := read(t, c, nil, 0)
	if got := messages(resp.Entries); fmt.Sprint(got) != "[one split in parts two]" {
		t.Fatalf("messages: %q", got)
	}
	e := resp.Entries[1]
	if e.Container != "money_money-go.1.abc" || e.Service != "money_money-go" || e.Stack != "money" || e.Stream != "stdout" ||
		!e.Time.Equal(logTime.Add(2*time.Second)) || resp.More {
		t.Fatalf("entry: %+v more %v", e, resp.More)
	}
	out, _ := json.Marshal(resp)
	if strings.Contains(string(out), "never-shown") {
		t.Fatal("the container's Env reached the output")
	}

	// The line is finished, a part of a split one written: only the finished one.
	appendLog(t, path, `ten\n","stream":"stderr","time":"2026-12-16T10:00:10Z"}`+"\n", line(11, "half "))
	resp = read(t, c, resp.Cursor, 0)
	if got := messages(resp.Entries); fmt.Sprint(got) != "[being written]" || resp.Entries[0].Stream != "stderr" {
		t.Fatalf("continued: %q", got)
	}

	// Rotation: the current file becomes .1 (its end still unread), a new current one.
	appendLog(t, path, line(12, "whole\n"), line(13, "after\n"))
	if err := os.Rename(path, path+".1"); err != nil {
		t.Fatal(err)
	}
	appendLog(t, path, line(14, "new file\n"))
	resp = read(t, c, resp.Cursor, 0)
	if got := messages(resp.Entries); fmt.Sprint(got) != "[half whole after new file]" {
		t.Fatalf("rotated: %q", got)
	}
	// Nothing new: nothing.
	if resp = read(t, c, resp.Cursor, 0); len(resp.Entries) != 0 || resp.More {
		t.Fatalf("again: %+v", resp)
	}

	// The container removed: out of the cursor.
	if err := os.RemoveAll(filepath.Dir(path)); err != nil {
		t.Fatal(err)
	}
	if resp = read(t, c, resp.Cursor, 0); len(resp.Cursor) != 0 {
		t.Fatalf("removed container kept: %v", resp.Cursor)
	}
}

// TestReadLogsBudget: a small budget reads in parts — nothing lost, nothing twice — and a message
// larger than the budget still goes through; a longer one than MaxMessageBytes is cut.
func TestReadLogsBudget(t *testing.T) {
	c, path := logDir(t)
	var want []string
	for i := range 3000 {
		msg := fmt.Sprintf("message %04d %s", i, strings.Repeat("x", 100))
		want = append(want, msg)
		appendLog(t, path, line(i, msg+"\n"))
	}
	big := strings.Repeat("y", 300<<10) // larger than the budget and than MaxMessageBytes
	for i := 0; i < len(big); i += 16 << 10 {
		part := big[i:min(i+16<<10, len(big))]
		if i+16<<10 >= len(big) {
			part += "\n"
		}
		appendLog(t, path, line(5000, part))
	}
	var got []LogEntry
	var cur LogCursor
	for range 100 {
		resp := read(t, c, cur, 1) // the least share: minContainerBytes
		got = append(got, resp.Entries...)
		cur = resp.Cursor
		if !resp.More {
			break
		}
	}
	if len(got) != len(want)+1 {
		t.Fatalf("read %d messages, want %d", len(got), len(want)+1)
	}
	for i, w := range want {
		if got[i].Log != w {
			t.Fatalf("message %d: %q", i, got[i].Log)
		}
	}
	if last := got[len(got)-1]; len(last.Log) != MaxMessageBytes || !last.Truncated {
		t.Fatalf("big message: %d bytes, truncated %v", len(last.Log), last.Truncated)
	}
}

func TestServeLogs(t *testing.T) {
	c, path := logDir(t)
	appendLog(t, path, line(1, "hello\n"))
	srv := httptest.NewServer(http.HandlerFunc(c.ServeLogs))
	defer srv.Close()
	resp, err := http.Post(srv.URL, "application/json", bytes.NewReader([]byte(`{"cursor":{},"max_bytes":1000}`)))
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	var body logsResponse
	if err := json.NewDecoder(resp.Body).Decode(&body); err != nil || resp.StatusCode != 200 ||
		len(body.Entries) != 1 || body.Entries[0].Log != "hello" || body.Cursor[logID].Offset == 0 {
		t.Fatalf("%d %+v %v", resp.StatusCode, body, err)
	}
	if resp, _ := http.Post(srv.URL, "application/json", strings.NewReader("{")); resp.StatusCode != http.StatusBadRequest {
		t.Fatalf("bad body: %d", resp.StatusCode)
	}
}
