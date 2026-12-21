package main

import (
	"bufio"
	"io"
	"net/http"
	"strings"
	"testing"
	"time"
)

// forwardReq: a request of a node of the client (its token) to the holder of key, through the
// internal listener.
func (e *nodeEnv) forwardReq(t *testing.T, method, token, key, path string, body io.Reader) *http.Response {
	t.Helper()
	req, err := http.NewRequest(method, e.busTS.URL+strings.TrimSuffix(NodeForwardPrefix, "/")+path, body)
	if err != nil {
		t.Fatal(err)
	}
	if token != "" {
		req.Header.Set("Authorization", "Bearer "+token)
	}
	if key != "" {
		req.Header.Set(nodeKeyHeader, key)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	return resp
}

func (e *nodeEnv) forward(t *testing.T, token, key, path string) (int, string, http.Header) {
	t.Helper()
	resp := e.forwardReq(t, http.MethodGet, token, key, path, nil)
	defer resp.Body.Close()
	body, _ := io.ReadAll(resp.Body)
	return resp.StatusCode, string(body), resp.Header
}

func (e *nodeEnv) waitHolder(t *testing.T, name, key, instance string) {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for e.bus.Nodes.KeyHolder(name, key) != instance {
		if time.Now().After(deadline) {
			t.Fatalf("holder of %s: %q, want %q", key, e.bus.Nodes.KeyHolder(name, key), instance)
		}
		time.Sleep(5 * time.Millisecond)
	}
}

func TestNodeKeyForward(t *testing.T) {
	env := newNodeEnv(t)
	a, err := dialNode(t, env.busTS.URL, tokenMail, "a", nodeApp("a"))
	if err != nil {
		t.Fatal(err)
	}
	if _, err := dialNode(t, env.busTS.URL, tokenMail, "b", nodeApp("b")); err != nil {
		t.Fatal(err)
	}
	env.waitReady(t, "greymail", 2)
	const key = "greymail.machine.42"
	a.say <- "key " + key
	env.waitHolder(t, "greymail", key, "a")

	// Always the holder (never round robin), the path after the prefix, the query, no token.
	for range 4 {
		status, body, _ := env.forward(t, tokenMail, key, "/api/request?x=1&y=%2F")
		if status != 200 || body != `a /api/request?x=1&y=%2F host=greymail.node auth="" key=greymail.machine.42` {
			t.Fatalf("forward: %d %s", status, body)
		}
	}
	// A body both ways, and a stream as it is written.
	resp := env.forwardReq(t, http.MethodPost, tokenMail, key, "/api/echo", strings.NewReader(strings.Repeat("x", 1<<20)))
	echoed, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != 200 || len(echoed) != 1<<20 {
		t.Fatalf("echo: %d, %d bytes", resp.StatusCode, len(echoed))
	}
	start := time.Now()
	resp = env.forwardReq(t, http.MethodGet, tokenMail, key, "/api/sse", nil)
	line, _ := bufio.NewReader(resp.Body).ReadString('\n')
	resp.Body.Close()
	if line != "data: 0\n" || time.Since(start) > 80*time.Millisecond {
		t.Fatalf("first event %q after %s", line, time.Since(start))
	}
}

func TestNodeKeyHolders(t *testing.T) {
	env := newNodeEnv(t)
	env.bus.Nodes.hold = 200 * time.Millisecond
	a, err := dialNode(t, env.busTS.URL, tokenMail, "a", nodeApp("a"))
	if err != nil {
		t.Fatal(err)
	}
	b, err := dialNode(t, env.busTS.URL, tokenMail, "b", nodeApp("b"))
	if err != nil {
		t.Fatal(err)
	}
	env.waitReady(t, "greymail", 2)
	const key = "greymail.machine.1"

	// The last announcement wins; an "unkey" of the previous holder changes nothing.
	a.say <- "key " + key
	env.waitHolder(t, "greymail", key, "a")
	b.say <- "key " + key
	env.waitHolder(t, "greymail", key, "b")
	a.say <- "unkey " + key
	time.Sleep(50 * time.Millisecond)
	if status, body, _ := env.forward(t, tokenMail, key, "/api/who"); status != 200 || !strings.HasPrefix(body, "b ") {
		t.Fatalf("after a's unkey: %d %s", status, body)
	}
	// Withdrawn by its holder: no holder within the hold time is the proxy's 503 with the header.
	b.say <- "unkey " + key
	env.waitHolder(t, "greymail", key, "")
	status, _, header := env.forward(t, tokenMail, key, "/api/who")
	if status != http.StatusServiceUnavailable || header.Get(nodeForwardErrorHeader) != "no-key" {
		t.Fatalf("no holder: %d %q", status, header.Get(nodeForwardErrorHeader))
	}

	// A request waits for the key to be announced.
	env.bus.Nodes.hold = 5 * time.Second
	result := make(chan string, 1)
	go func() {
		_, body, _ := env.forward(t, tokenMail, key, "/api/who")
		result <- body
	}()
	time.Sleep(100 * time.Millisecond)
	a.say <- "key " + key
	select {
	case body := <-result:
		if !strings.HasPrefix(body, "a ") {
			t.Fatalf("held request: %s", body)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("the held request was not served")
	}

	// A draining holder loses its keys at once; the end of a connection too.
	b.say <- "key greymail.machine.2"
	env.waitHolder(t, "greymail", "greymail.machine.2", "b")
	a.drain()
	env.waitHolder(t, "greymail", key, "")
	b.conn.Close()
	env.waitHolder(t, "greymail", "greymail.machine.2", "")
}

func TestNodeKeyIsolation(t *testing.T) {
	env := newNodeEnv(t)
	env.bus.Nodes.hold = 100 * time.Millisecond
	a, err := dialNode(t, env.busTS.URL, tokenMail, "a", nodeApp("a"))
	if err != nil {
		t.Fatal(err)
	}
	env.waitReady(t, "greymail", 1)
	a.say <- "key shared.key"
	a.say <- "key Not_Valid!" // ignored, logged
	env.waitHolder(t, "greymail", "shared.key", "a")

	// Another client's node never reaches greymail's keys.
	status, _, header := env.forward(t, tokenOther, "shared.key", "/api/who")
	if status != http.StatusServiceUnavailable || header.Get(nodeForwardErrorHeader) != "no-key" {
		t.Fatalf("other client: %d", status)
	}
	if status, _, _ := env.forward(t, "", "shared.key", "/api/who"); status != http.StatusUnauthorized {
		t.Fatalf("no token: %d", status)
	}
	if status, _, _ := env.forward(t, tokenMail, "", "/api/who"); status != http.StatusBadRequest {
		t.Fatalf("no key: %d", status)
	}
	if env.bus.Nodes.KeyHolder("greymail", "Not_Valid!") != "" {
		t.Fatal("an invalid key was registered")
	}
}
