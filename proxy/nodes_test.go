package main

import (
	"bufio"
	"context"
	"crypto/tls"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/coder/websocket"
	"golang.org/x/net/http2"
)

// testNode: a node by the protocol of NODES.md (the real client is go_utils nodex).
type testNode struct {
	name string
	// buses: the bus streams the proxy opened (with withBus: the node says "bus").
	buses chan *testNodeBus
	conn  net.Conn
	// say: more lines of the control stream (key, unkey), sent while the node is ready.
	say      chan string
	draining chan struct{}
	inFlight atomic.Int64
	done     chan struct{}
}

// testNodeBus: a bus stream as the node sees it.
type testNodeBus struct {
	lines *bufio.Scanner
	w     http.ResponseWriter
	end   chan struct{}
}

func (b *testNodeBus) send(t *testing.T, frame busFrame) {
	t.Helper()
	data, _ := json.Marshal(frame)
	if _, err := b.w.Write(append(data, '\n')); err != nil {
		t.Fatal(err)
	}
	b.w.(http.Flusher).Flush()
}

func (b *testNodeBus) read(t *testing.T) busFrame {
	t.Helper()
	if !b.lines.Scan() {
		t.Fatalf("bus stream ended: %v", b.lines.Err())
	}
	var frame busFrame
	if err := json.Unmarshal(b.lines.Bytes(), &frame); err != nil {
		t.Fatal(err)
	}
	return frame
}

func dialNode(t *testing.T, busURL, token, name string, h http.Handler) (*testNode, error) {
	t.Helper()
	return dialNodeWith(t, busURL, token, name, h, false)
}

func dialNodeWith(t *testing.T, busURL, token, name string, h http.Handler, withBus bool) (*testNode, error) {
	t.Helper()
	conn, err := net.Dial("tcp", strings.TrimPrefix(busURL, "http://"))
	if err != nil {
		return nil, err
	}
	return upgradeTestNode(t, conn, NodePath, "proxy", token, name, h, withBus)
}

// upgradeTestNode: the node's side of the protocol on an open connection — the upgrade, then
// HTTP/2 with the proxy as the client.
func upgradeTestNode(t *testing.T, conn net.Conn, path, host, token, name string, h http.Handler, withBus bool) (*testNode, error) {
	t.Helper()
	fmt.Fprintf(conn, "GET %s HTTP/1.1\r\nHost: %s\r\nConnection: Upgrade\r\nUpgrade: %s\r\nAuthorization: Bearer %s\r\nX-Node-Instance: %s\r\n\r\n",
		path, host, nodeProtocol, token, name)
	br := bufio.NewReader(conn)
	resp, err := http.ReadResponse(br, nil)
	if err != nil {
		conn.Close()
		return nil, err
	}
	if resp.StatusCode != http.StatusSwitchingProtocols {
		conn.Close()
		return nil, fmt.Errorf("upgrade: %s", resp.Status)
	}
	n := &testNode{name: name, conn: conn, say: make(chan string, 16), draining: make(chan struct{}), done: make(chan struct{}), buses: make(chan *testNodeBus, 4)}
	h1 := &http.Server{Handler: h}
	handler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.URL.Path == nodeControlPath:
			fmt.Fprint(w, "ready\n")
			if withBus {
				fmt.Fprint(w, "bus\nbus\n") // repeated: still one stream
			}
			w.(http.Flusher).Flush()
		control:
			for {
				select {
				case line := <-n.say:
					fmt.Fprint(w, line+"\n")
					w.(http.Flusher).Flush()
				case <-n.draining:
					break control
				case <-r.Context().Done():
					return
				}
			}
			fmt.Fprint(w, "draining\n")
			w.(http.Flusher).Flush()
			<-r.Context().Done() // the proxy closes the connection when our answers are read
		case r.URL.Path == nodeBusPath && r.Method == http.MethodPost:
			w.WriteHeader(http.StatusOK)
			w.(http.Flusher).Flush()
			lines := bufio.NewScanner(r.Body)
			bus := &testNodeBus{lines: lines, w: w, end: make(chan struct{})}
			n.buses <- bus
			select {
			case <-bus.end:
			case <-r.Context().Done():
			}
		case r.Method == http.MethodConnect && r.Header.Get(nodePortHeader) != "":
			testPortServer(w, r)
		case r.Method == http.MethodConnect && r.Header.Get(nodeTunnelHeader) != "":
			w.WriteHeader(http.StatusOK)
			w.(http.Flusher).Flush()
			c := &testStreamConn{r: r.Body, w: w, done: make(chan struct{})}
			go h1.Serve(&testOneListener{conn: c}) //nolint:errcheck
			select {
			case <-c.done:
			case <-r.Context().Done():
			}
		default:
			n.inFlight.Add(1)
			defer n.inFlight.Add(-1)
			h.ServeHTTP(w, r)
		}
	})
	go func() {
		defer close(n.done)
		(&http2.Server{}).ServeConn(&bufConn{Conn: conn, r: br}, &http2.ServeConnOpts{Handler: handler})
	}()
	t.Cleanup(func() { conn.Close() })
	return n, nil
}

func (n *testNode) drain() { close(n.draining) }

type bufConn struct {
	net.Conn
	r *bufio.Reader
}

func (c *bufConn) Read(p []byte) (int, error) { return c.r.Read(p) }

type testStreamConn struct {
	r    io.Reader
	w    http.ResponseWriter
	mu   sync.Mutex
	done chan struct{}
	once sync.Once
}

func (c *testStreamConn) Read(p []byte) (int, error) { return c.r.Read(p) }
func (c *testStreamConn) Write(p []byte) (int, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	n, err := c.w.Write(p)
	if err == nil {
		c.w.(http.Flusher).Flush()
	}
	return n, err
}
func (c *testStreamConn) Close() error                     { c.once.Do(func() { close(c.done) }); return nil }
func (c *testStreamConn) LocalAddr() net.Addr              { return &net.TCPAddr{} }
func (c *testStreamConn) RemoteAddr() net.Addr             { return &net.TCPAddr{} }
func (c *testStreamConn) SetDeadline(time.Time) error      { return nil }
func (c *testStreamConn) SetReadDeadline(time.Time) error  { return nil }
func (c *testStreamConn) SetWriteDeadline(time.Time) error { return nil }

type testOneListener struct {
	conn net.Conn
	once sync.Once
}

func (l *testOneListener) Accept() (net.Conn, error) {
	var c net.Conn
	l.once.Do(func() { c = l.conn })
	if c != nil {
		return c, nil
	}
	return nil, net.ErrClosed
}
func (l *testOneListener) Close() error   { return nil }
func (l *testOneListener) Addr() net.Addr { return &net.TCPAddr{} }

// nodeApp: what a service would serve.
func nodeApp(name string) http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /api/who", func(w http.ResponseWriter, r *http.Request) {
		fmt.Fprintf(w, "%s %s host=%s xff=%s proto=%s", name, r.Proto, r.Host, r.Header.Get("X-Forwarded-For"), r.Header.Get("X-Forwarded-Proto"))
	})
	mux.HandleFunc("GET /api/request", func(w http.ResponseWriter, r *http.Request) {
		fmt.Fprintf(w, "%s %s?%s host=%s auth=%q key=%s", name, r.URL.Path, r.URL.RawQuery, r.Host, r.Header.Get("Authorization"), r.Header.Get("X-Node-Key"))
	})
	mux.HandleFunc("POST /api/echo", func(w http.ResponseWriter, r *http.Request) {
		io.Copy(w, r.Body) //nolint:errcheck
	})
	mux.HandleFunc("GET /api/sse", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		for i := range 3 {
			fmt.Fprintf(w, "data: %d\n\n", i)
			w.(http.Flusher).Flush()
			time.Sleep(50 * time.Millisecond)
		}
	})
	mux.HandleFunc("GET /api/slow", func(w http.ResponseWriter, r *http.Request) {
		select {
		case <-time.After(time.Second):
		case <-r.Context().Done():
		}
	})
	mux.HandleFunc("GET /api/ws", func(w http.ResponseWriter, r *http.Request) {
		c, err := websocket.Accept(w, r, nil)
		if err != nil {
			return
		}
		defer c.CloseNow() //nolint:errcheck
		for {
			typ, data, err := c.Read(r.Context())
			if err != nil {
				return
			}
			c.Write(r.Context(), typ, append([]byte(name+":"), data...)) //nolint:errcheck
		}
	})
	return mux
}

type nodeEnv struct {
	bus   *Bus
	busTS *httptest.Server
	front *httptest.Server
}

const nodeSiteConfig = `
sites:
  - domains: [mail.example.com]
    tls: {acme: true}
    routes:
      - paths: [/api]
        node: greymail
        timeout: 300ms
bus:
  clients:
    - {name: greymail, token_sha256: %s, publish: ["greymail.*"], subscribe: ["greymail.*"]}
    - {name: money, token_sha256: %s, publish: ["money.*"], subscribe: ["money.*"]}
`

func newNodeEnv(t *testing.T) *nodeEnv {
	t.Helper()
	file, err := ParseFile([]byte(fmt.Sprintf(nodeSiteConfig, tokenHash(tokenMail), tokenHash(tokenOther))))
	if err != nil {
		t.Fatal(err)
	}
	bus := NewBus()
	bus.Update(file.BusClients)
	table := buildTable(map[string]*ParsedFile{"a.yaml": file}, NewTransports(), bus)
	env := &nodeEnv{bus: bus, busTS: httptest.NewServer(bus), front: httptest.NewServer(table.hosts["mail.example.com"])}
	t.Cleanup(func() {
		bus.Close()
		env.busTS.Close()
		env.front.Close()
	})
	return env
}

func (e *nodeEnv) get(t *testing.T, path string) (int, string) {
	t.Helper()
	resp, err := http.Get(e.front.URL + path)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	body, _ := io.ReadAll(resp.Body)
	return resp.StatusCode, string(body)
}

func (e *nodeEnv) waitReady(t *testing.T, name string, n int) {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for e.bus.Nodes.Count(name)[nodeReady] != n {
		if time.Now().After(deadline) {
			t.Fatalf("%s: %v ready nodes, want %d", name, e.bus.Nodes.Count(name), n)
		}
		time.Sleep(5 * time.Millisecond)
	}
}

func TestNodeRouteConfig(t *testing.T) {
	client := "bus:\n  clients:\n    - {name: greymail, token_sha256: " + tokenHash(tokenMail) + ", publish: [\"greymail.*\"]}\n"
	site := "sites:\n  - domains: [a.com]\n    tls: {acme: true}\n    routes:\n      - %s\n"
	if _, err := ParseFile([]byte(fmt.Sprintf(site, "{paths: [/], node: greymail}") + client)); err != nil {
		t.Fatalf("valid: %v", err)
	}
	for name, route := range map[string]string{
		"a client of another file": "{paths: [/], node: money}",
		"both":                     "{paths: [/], node: greymail, upstream: http://x:1}",
		"bad name":                 "{paths: [/], node: Grey}",
	} {
		if _, err := ParseFile([]byte(fmt.Sprintf(site, route) + client)); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}
}

func TestNodeRequests(t *testing.T) {
	env := newNodeEnv(t)
	if _, err := dialNode(t, env.busTS.URL, tokenMail, "a", nodeApp("a")); err != nil {
		t.Fatal(err)
	}
	env.waitReady(t, "greymail", 1)

	status, body := env.get(t, "/api/who")
	if status != 200 || !strings.HasPrefix(body, "a HTTP/2.0") || !strings.Contains(body, "xff=127.0.0.1") || !strings.Contains(body, "proto=https") {
		t.Fatalf("who: %d %s", status, body)
	}
	resp, err := http.Post(env.front.URL+"/api/echo", "text/plain", strings.NewReader(strings.Repeat("x", 1<<20)))
	if err != nil {
		t.Fatal(err)
	}
	echoed, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if len(echoed) != 1<<20 {
		t.Fatalf("echo: %d bytes", len(echoed))
	}
	// SSE arrives as written, not at the end.
	start := time.Now()
	resp, err = http.Get(env.front.URL + "/api/sse")
	if err != nil {
		t.Fatal(err)
	}
	line, _ := bufio.NewReader(resp.Body).ReadString('\n')
	resp.Body.Close()
	if line != "data: 0\n" || time.Since(start) > 80*time.Millisecond {
		t.Fatalf("first event %q after %s", line, time.Since(start))
	}
	// Timeout of the route (300 ms) while the handler takes a second: 504.
	if status, _ := env.get(t, "/api/slow"); status != http.StatusGatewayTimeout {
		t.Fatalf("slow: %d", status)
	}
	// WebSocket through the tunnel, with an unmodified library on both ends.
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	ws, _, err := websocket.Dial(ctx, "ws"+strings.TrimPrefix(env.front.URL, "http")+"/api/ws", nil)
	if err != nil {
		t.Fatal(err)
	}
	defer ws.CloseNow() //nolint:errcheck
	for i := range 3 {
		if err := ws.Write(ctx, websocket.MessageText, []byte(fmt.Sprint(i))); err != nil {
			t.Fatal(err)
		}
		if _, got, err := ws.Read(ctx); err != nil || string(got) != fmt.Sprintf("a:%d", i) {
			t.Fatalf("ws: %q %v", got, err)
		}
	}
}

func TestNodeHold(t *testing.T) {
	env := newNodeEnv(t)
	// A request before any node: it waits, and is served once a node is ready.
	result := make(chan string, 1)
	go func() {
		_, body := env.get(t, "/api/who")
		result <- body
	}()
	time.Sleep(100 * time.Millisecond)
	if _, err := dialNode(t, env.busTS.URL, tokenMail, "late", nodeApp("late")); err != nil {
		t.Fatal(err)
	}
	select {
	case body := <-result:
		if !strings.HasPrefix(body, "late ") {
			t.Fatalf("held request: %s", body)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("the held request was not served")
	}
	// No node within the hold time: 503.
	env.bus.Nodes.hold = 100 * time.Millisecond
	env.bus.Nodes.Close()
	time.Sleep(50 * time.Millisecond)
	if status, _ := env.get(t, "/api/who"); status != http.StatusServiceUnavailable {
		t.Fatalf("no node: %d", status)
	}
}

func TestNodeAuthorization(t *testing.T) {
	env := newNodeEnv(t)
	if _, err := dialNode(t, env.busTS.URL, tokenHash(tokenMail), "x", nodeApp("x")); err == nil || !strings.Contains(err.Error(), "401") {
		t.Fatalf("unknown token: %v", err)
	}
	// Another project's node never serves greymail's routes.
	if _, err := dialNode(t, env.busTS.URL, tokenOther, "money", nodeApp("money")); err != nil {
		t.Fatal(err)
	}
	env.waitReady(t, "money", 1)
	env.bus.Nodes.hold = 100 * time.Millisecond
	if status, body := env.get(t, "/api/who"); status != http.StatusServiceUnavailable {
		t.Fatalf("greymail route served by money's node: %d %s", status, body)
	}
	// A config change that removes the client closes its nodes.
	node, err := dialNode(t, env.busTS.URL, tokenMail, "a", nodeApp("a"))
	if err != nil {
		t.Fatal(err)
	}
	env.waitReady(t, "greymail", 1)
	env.bus.Update([]*BusClient{busClient(t, "money", tokenOther, []string{"money.*"}, []string{"money.*"})})
	select {
	case <-node.done:
	case <-time.After(5 * time.Second):
		t.Fatal("the removed client's node is still connected")
	}
	if env.bus.Nodes.Count("money")[nodeReady] != 1 {
		t.Fatal("money's node was closed too")
	}
}

// A rollout under load: node a drains while b serves, then c joins: no request fails.
func TestNodeDrainWithoutErrors(t *testing.T) {
	env := newNodeEnv(t)
	a, err := dialNode(t, env.busTS.URL, tokenMail, "a", nodeApp("a"))
	if err != nil {
		t.Fatal(err)
	}
	if _, err := dialNode(t, env.busTS.URL, tokenMail, "b", nodeApp("b")); err != nil {
		t.Fatal(err)
	}
	env.waitReady(t, "greymail", 2)

	ctx, cancel := context.WithTimeout(context.Background(), 1500*time.Millisecond)
	defer cancel()
	client := &http.Client{Timeout: 3 * time.Second}
	var ok, failed atomic.Int64
	var mu sync.Mutex
	seen := map[string]int{}
	var errs []string
	var wg sync.WaitGroup
	for range 8 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for ctx.Err() == nil {
				path := "/api/who"
				if ok.Load()%10 == 0 {
					path = "/api/sse" // longer requests in flight while draining
				}
				resp, err := client.Get(env.front.URL + path)
				if err != nil || resp.StatusCode != 200 {
					failed.Add(1)
					mu.Lock()
					errs = append(errs, fmt.Sprint(err, resp))
					mu.Unlock()
					if resp != nil {
						resp.Body.Close()
					}
					continue
				}
				body, err := io.ReadAll(resp.Body)
				resp.Body.Close()
				if err != nil {
					failed.Add(1)
					continue
				}
				ok.Add(1)
				if path == "/api/who" {
					mu.Lock()
					seen[strings.Fields(string(body))[0]]++
					mu.Unlock()
				}
			}
		}()
	}
	time.Sleep(400 * time.Millisecond)
	a.drain()
	time.Sleep(300 * time.Millisecond)
	if _, err := dialNode(t, env.busTS.URL, tokenMail, "c", nodeApp("c")); err != nil {
		t.Fatal(err)
	}
	wg.Wait()
	select {
	case <-a.done:
	case <-time.After(3 * time.Second):
		t.Fatal("the drained node did not finish")
	}
	if failed.Load() != 0 || ok.Load() == 0 || seen["c"] == 0 || seen["b"] == 0 {
		t.Fatalf("ok=%d failed=%d seen=%v errors=%v", ok.Load(), failed.Load(), seen, errs)
	}
	if errors.Is(ctx.Err(), context.Canceled) {
		t.Fatal("unexpected")
	}
}

// The bus over a node's connection: the node says "bus" (twice: one stream), the proxy opens a
// bus stream, and the node is a client of the bus like a WebSocket one, with the same rules.
func TestNodeBus(t *testing.T) {
	env := newNodeEnv(t)
	node, err := dialNodeWith(t, env.busTS.URL, tokenMail, "a", nodeApp("a"), true)
	if err != nil {
		t.Fatal(err)
	}
	var bus *testNodeBus
	select {
	case bus = <-node.buses:
	case <-time.After(5 * time.Second):
		t.Fatal("no bus stream opened")
	}
	bus.send(t, busFrame{Type: "subscribe", Channel: "greymail.mailbox", ID: 1})
	if f := bus.read(t); f.Type != "ack" || f.ID != 1 {
		t.Fatalf("subscribe: %+v", f)
	}
	ws, _, err := dialBus(t, httptest.NewServer(env.bus), tokenMail) // another instance, over WebSocket
	if err != nil {
		t.Fatal(err)
	}
	if e := ws.call(busFrame{Type: "subscribe", Channel: "greymail.mailbox"}); e != "" {
		t.Fatal(e)
	}
	if e := ws.call(busFrame{Type: "publish", Channel: "greymail.mailbox", Data: json.RawMessage("{\"id\":\n 7}")}); e != "" {
		t.Fatal(e)
	}
	if f := bus.read(t); f.Type != "message" || f.Channel != "greymail.mailbox" || string(f.Data) != `{"id":7}` {
		t.Fatalf("delivered to the node: %+v", f)
	}
	bus.send(t, busFrame{Type: "publish", Channel: "greymail.mailbox", Data: json.RawMessage(`{"id":8}`)})
	if f, err := ws.read(); err != nil || f.Type != "message" || string(f.Data) != `{"id":8}` {
		t.Fatalf("delivered from the node: %+v %v", f, err)
	}
	bus.send(t, busFrame{Type: "publish", Channel: "money.x", Data: json.RawMessage(`1`), ID: 2})
	if f := bus.read(t); f.Type != "error" || f.ID != 2 || !strings.Contains(f.Error, "not allowed") {
		t.Fatalf("foreign publish: %+v", f)
	}
	select {
	case <-node.buses:
		t.Fatal("a second bus stream for a repeated \"bus\"")
	case <-time.After(100 * time.Millisecond):
	}
	// The node goes away: its bus connection with it.
	node.conn.Close()
	deadline := time.Now().Add(5 * time.Second)
	for {
		env.bus.mu.Lock()
		subscribers := len(env.bus.subs["greymail.mailbox"])
		env.bus.mu.Unlock()
		if subscribers == 1 {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("%d subscribers after the node left", subscribers)
		}
		time.Sleep(5 * time.Millisecond)
	}
}

// ---- remote nodes: over the public HTTPS listener ----

const remoteNodeConfig = `
sites:
  - domains: [ci.example.com]
    tls: {acme: true}
    routes: [{paths: [/], node: greyci}]
  - domains: [mail.example.com]
    tls: {acme: true}
    routes: [{paths: [/api], node: greymail}]
bus:
  clients:
    - {name: greyci, token_sha256: %s, publish: ["greyci.*"], remote_nodes: true}
    - {name: greymail, token_sha256: %s, publish: ["greymail.*"]}
`

const tokenCI = "ci-token-0123456789abcdef0123456789abcdef012"

type remoteEnv struct {
	proxy  *Proxy
	front  *httptest.Server
	config string
}

func newRemoteEnv(t *testing.T) *remoteEnv {
	t.Helper()
	dir := t.TempDir()
	config := filepath.Join(dir, "sites.yaml")
	writeFile(t, config, fmt.Sprintf(remoteNodeConfig, tokenHash(tokenCI), tokenHash(tokenMail)))
	proxy := NewProxy(Options{ConfigDir: dir, PollInterval: time.Hour})
	proxy.Reload()
	front := httptest.NewUnstartedServer(proxy.HTTPSHandler())
	front.Config.ReadHeaderTimeout = 200 * time.Millisecond // must not end the node's connection
	front.StartTLS()
	t.Cleanup(func() {
		proxy.Bus.Close()
		front.Close()
	})
	return &remoteEnv{proxy: proxy, front: front, config: config}
}

// dial opens a TLS connection to the front as a client of host (SNI and Host).
func (e *remoteEnv) dial(t *testing.T, host string) net.Conn {
	t.Helper()
	conn, err := tls.Dial("tcp", e.front.Listener.Addr().String(), &tls.Config{ServerName: host, InsecureSkipVerify: true, NextProtos: []string{"http/1.1"}}) //nolint:gosec // the test's certificate
	if err != nil {
		t.Fatal(err)
	}
	return conn
}

func (e *remoteEnv) get(t *testing.T, host, path string) (int, string) {
	t.Helper()
	req, _ := http.NewRequest(http.MethodGet, e.front.URL+path, nil)
	req.Host = host
	resp, err := e.front.Client().Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	body, _ := io.ReadAll(resp.Body)
	return resp.StatusCode, string(body)
}

func (e *remoteEnv) waitReady(t *testing.T, name string, n int) {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for e.proxy.Bus.Nodes.Count(name)[nodeReady] != n {
		if time.Now().After(deadline) {
			t.Fatalf("%s: %v ready nodes, want %d", name, e.proxy.Bus.Nodes.Count(name), n)
		}
		time.Sleep(5 * time.Millisecond)
	}
}

func TestRemoteNode(t *testing.T) {
	env := newRemoteEnv(t)
	node, err := upgradeTestNode(t, env.dial(t, "ci.example.com"), RemoteNodePath, "ci.example.com", tokenCI, "mac", nodeApp("mac"), false)
	if err != nil {
		t.Fatal(err)
	}
	env.waitReady(t, "greyci", 1)
	time.Sleep(300 * time.Millisecond) // past the listener's header timeout
	if status, body := env.get(t, "ci.example.com", "/api/who"); status != http.StatusOK || !strings.HasPrefix(body, "mac HTTP/2.0 host=ci.example.com") || !strings.Contains(body, "proto=https") {
		t.Fatalf("through the remote node: %d %s", status, body)
	}
	// Without the upgrade the path is the site's like any other (the node's own 404 here).
	if status, body := env.get(t, "ci.example.com", RemoteNodePath); status != http.StatusNotFound || strings.Contains(body, "node") {
		t.Fatalf("a plain request of the path: %d %s", status, body)
	}

	refused := func(host, token string, want int) {
		t.Helper()
		_, err := upgradeTestNode(t, env.dial(t, host), RemoteNodePath, host, token, "x", nodeApp("x"), false)
		if err == nil || !strings.Contains(err.Error(), fmt.Sprint(want)) {
			t.Errorf("%s with %.8s…: %v, want %d", host, token, err, want)
		}
	}
	refused("ci.example.com", tokenHash(tokenCI), http.StatusUnauthorized) // the hash is no token
	refused("mail.example.com", tokenCI, http.StatusForbidden)             // a site not routing to greyci
	refused("mail.example.com", tokenMail, http.StatusForbidden)           // greymail: no remote_nodes

	// remote_nodes turned off: the external node is closed.
	writeFile(t, env.config, strings.Replace(fmt.Sprintf(remoteNodeConfig, tokenHash(tokenCI), tokenHash(tokenMail)), ", remote_nodes: true", "", 1))
	env.proxy.Reload()
	select {
	case <-node.done:
	case <-time.After(5 * time.Second):
		t.Fatal("the external node is still connected after remote_nodes was removed")
	}
	refused("ci.example.com", tokenCI, http.StatusForbidden)
}
