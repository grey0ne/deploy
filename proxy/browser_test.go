package main

import (
	"context"
	"encoding/json"
	"fmt"
	"net"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/coder/websocket"
)

const tokenDrawr = "drawr-token-0123456789abcdef0123456789abcdef"

// browserSite: a.com with the browsers' bus at /_bus; the backend answers the auth checks.
func browserSite(backend string) string {
	return fmt.Sprintf(`
bus:
  clients:
    - {name: drawr, token_sha256: %s, publish: ["drawr.*"], subscribe: ["drawr.*"]}
sites:
  - domains: [a.com, www.a.com]
    tls: {acme: true}
    routes:
      - paths: [/]
        upstream: %s
      - paths: [/_bus]
        bus:
          client: drawr
          public: [drawr.main_page, drawr.game.*]
          auth: /api/bus/auth
`, tokenHash(tokenDrawr), backend)
}

// authBackend allows drawr.user.<n> to the cookie s=user<n>; channel drawr.broken fails.
func authBackend(t *testing.T, calls *atomic.Int32) *httptest.Server {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/api/bus/auth" || r.Header.Get("X-Bus-Auth") != "1" || (r.Host != "a.com" && r.Host != "www.a.com") ||
			r.Header.Get("X-Forwarded-For") == "" || r.Header.Get("Upgrade") != "" {
			http.Error(w, "unexpected request", http.StatusTeapot)
			return
		}
		calls.Add(1)
		channel := r.URL.Query().Get("channel")
		if channel == "drawr.broken" {
			http.Error(w, "boom", http.StatusInternalServerError)
			return
		}
		cookie, err := r.Cookie("s")
		if err == nil && "drawr.user."+strings.TrimPrefix(cookie.Value, "user") == channel {
			w.WriteHeader(http.StatusNoContent)
			return
		}
		http.Error(w, "no", http.StatusForbidden)
	}))
	t.Cleanup(server.Close)
	return server
}

type browserEnv struct {
	proxy  *Proxy
	https  *httptest.Server // the sites (plain HTTP in the test)
	bus    *httptest.Server // the services' listener
	config string           // the config file
	calls  *atomic.Int32
}

func newBrowserEnv(t *testing.T) *browserEnv {
	calls := &atomic.Int32{}
	backend := authBackend(t, calls)
	dir := t.TempDir()
	config := filepath.Join(dir, "drawr.yaml")
	writeFile(t, config, browserSite(backend.URL))
	proxy := NewProxy(Options{ConfigDir: dir, PollInterval: time.Hour})
	proxy.Reload()
	env := &browserEnv{proxy: proxy, https: httptest.NewServer(proxy.HTTPSHandler()), bus: httptest.NewServer(proxy.Bus), config: config, calls: calls}
	t.Cleanup(func() {
		proxy.Bus.Close()
		env.https.Close()
		env.bus.Close()
	})
	return env
}

// dialBrowser opens the bus of host as a page of origin would, with the cookie (may be empty).
func (e *browserEnv) dialBrowser(t *testing.T, host, origin, cookie string) (*testBusConn, *http.Response, error) {
	t.Helper()
	addr := e.https.Listener.Addr().String()
	client := &http.Client{Transport: &http.Transport{DialContext: func(ctx context.Context, network, _ string) (net.Conn, error) {
		return (&net.Dialer{}).DialContext(ctx, network, addr)
	}}}
	header := http.Header{"Origin": {origin}}
	if cookie != "" {
		header.Set("Cookie", cookie)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	ws, resp, err := websocket.Dial(ctx, "ws://"+host+"/_bus", &websocket.DialOptions{HTTPClient: client, HTTPHeader: header})
	if err != nil {
		return nil, resp, err
	}
	t.Cleanup(func() { ws.CloseNow() }) //nolint:errcheck
	return &testBusConn{t: t, ws: ws}, resp, nil
}

// subscribe returns "" for an ack, else the error code.
func subscribe(t *testing.T, conn *testBusConn, channel string) string {
	t.Helper()
	conn.id++
	conn.send(busFrame{Type: "subscribe", Channel: channel, ID: conn.id})
	reply, err := conn.read()
	if err != nil {
		t.Fatal(err)
	}
	if reply.ID != conn.id {
		t.Fatalf("reply %+v to %d", reply, conn.id)
	}
	if reply.Type == "error" && (reply.Code == "" || reply.Channel != channel) {
		t.Fatalf("an error without its code or channel: %+v", reply)
	}
	return reply.Code
}

func (e *browserEnv) publish(t *testing.T, token, channel, data string) int {
	t.Helper()
	req, _ := http.NewRequest(http.MethodPost, e.bus.URL+PublishPath, strings.NewReader(`{"channel":"`+channel+`","data":`+data+`}`))
	req.Header.Set("Authorization", "Bearer "+token)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	return resp.StatusCode
}

func expectMessage(t *testing.T, conn *testBusConn, channel, data string) {
	t.Helper()
	frame, err := conn.read()
	if err != nil || frame.Type != "message" || frame.Channel != channel || string(frame.Data) != data {
		t.Fatalf("got %+v, %v; want %s %s", frame, err, channel, data)
	}
}

// expectNothing: no frame within a moment. It ends the connection (a cancelled read closes a
// WebSocket): only at the end of a test.
func expectNothing(t *testing.T, conn *testBusConn) {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 150*time.Millisecond)
	defer cancel()
	if _, data, err := conn.ws.Read(ctx); err == nil {
		t.Fatalf("unexpected frame %s", data)
	}
}

func TestBrowserPublicAndAuthorized(t *testing.T) {
	env := newBrowserEnv(t)
	alice, _, err := env.dialBrowser(t, "a.com", "https://a.com", "s=user1")
	if err != nil {
		t.Fatal(err)
	}
	anon, _, err := env.dialBrowser(t, "www.a.com", "https://www.a.com", "")
	if err != nil {
		t.Fatal(err)
	}
	for _, conn := range []*testBusConn{alice, anon} {
		for _, channel := range []string{"drawr.main_page", "drawr.game.abc"} {
			if code := subscribe(t, conn, channel); code != "" {
				t.Fatalf("public %s: %s", channel, code)
			}
		}
	}
	if env.calls.Load() != 0 {
		t.Errorf("public channels asked the site %d times", env.calls.Load())
	}
	for channel, want := range map[string]string{
		"drawr.user.1": "", "drawr.user.2": codeForbidden, "drawr.broken": codeUnavailable,
		"money.user.1": codeForbidden, "drawr.Bad": codeInvalid, "drawr": codeForbidden,
	} {
		if code := subscribe(t, alice, channel); code != want {
			t.Errorf("alice %s: %q, want %q", channel, code, want)
		}
	}
	if code := subscribe(t, anon, "drawr.user.1"); code != codeForbidden {
		t.Errorf("anonymous drawr.user.1: %q", code)
	}

	// The services publish (HTTP here); every subscribed browser gets it, nobody else.
	if status := env.publish(t, tokenDrawr, "drawr.game.abc", `{"move":1}`); status != http.StatusNoContent {
		t.Fatalf("publish: %d", status)
	}
	expectMessage(t, alice, "drawr.game.abc", `{"move":1}`)
	expectMessage(t, anon, "drawr.game.abc", `{"move":1}`)
	env.publish(t, tokenDrawr, "drawr.user.1", `"hi"`)
	expectMessage(t, alice, "drawr.user.1", `"hi"`)
	// anon's next message is the marker: it did not get alice's.
	env.publish(t, tokenDrawr, "drawr.main_page", `"marker"`)
	expectMessage(t, anon, "drawr.main_page", `"marker"`)
	expectMessage(t, alice, "drawr.main_page", `"marker"`)

	// Unsubscribed: no more messages.
	anon.send(busFrame{Type: "unsubscribe", Channel: "drawr.game.abc", ID: 99})
	if reply, err := anon.read(); err != nil || reply.Type != "ack" {
		t.Fatalf("unsubscribe: %+v %v", reply, err)
	}
	env.publish(t, tokenDrawr, "drawr.game.abc", `2`)
	expectMessage(t, alice, "drawr.game.abc", `2`)
	env.publish(t, tokenDrawr, "drawr.main_page", `"marker2"`)
	expectMessage(t, anon, "drawr.main_page", `"marker2"`)
	expectMessage(t, alice, "drawr.main_page", `"marker2"`)

	// A service subscribed over the bus WebSocket gets it too.
	service, _, err := dialBus(t, env.bus, tokenDrawr)
	if err != nil {
		t.Fatal(err)
	}
	if e := service.call(busFrame{Type: "subscribe", Channel: "drawr.main_page"}); e != "" {
		t.Fatal(e)
	}
	env.publish(t, tokenDrawr, "drawr.main_page", `3`)
	expectMessage(t, alice, "drawr.main_page", `3`)
	expectMessage(t, service, "drawr.main_page", `3`)
}

func TestBrowserRefusals(t *testing.T) {
	env := newBrowserEnv(t)
	// Another site's page cannot open it with the visitor's cookies. (No Origin at all is not a
	// browser: browsers always send it with a WebSocket.)
	for _, origin := range []string{"https://evil.com", "https://a.com.evil.com", "https://www.a.com"} {
		if _, resp, err := env.dialBrowser(t, "a.com", origin, "s=user1"); err == nil || resp == nil || resp.StatusCode != http.StatusForbidden {
			t.Errorf("origin %q: %v", origin, err)
		}
	}
	// Browsers only subscribe.
	conn, _, err := env.dialBrowser(t, "a.com", "https://a.com", "")
	if err != nil {
		t.Fatal(err)
	}
	conn.send(busFrame{Type: "publish", Channel: "drawr.game.abc", Data: json.RawMessage(`1`), ID: 1})
	if reply, _ := conn.read(); reply.Code != codeInvalid {
		t.Errorf("publish from a browser: %+v", reply)
	}
	// At most 100 subscriptions.
	for i := range maxBrowserSubscriptions {
		if code := subscribe(t, conn, fmt.Sprintf("drawr.game.g%d", i)); code != "" {
			t.Fatal(code)
		}
	}
	if code := subscribe(t, conn, "drawr.game.more"); code != codeLimit {
		t.Errorf("subscription %d: %q", maxBrowserSubscriptions+1, code)
	}
	// Not JSON: closed.
	if err := conn.ws.Write(context.Background(), websocket.MessageText, []byte("nope")); err != nil {
		t.Fatal(err)
	}
	if _, err := conn.read(); websocket.CloseStatus(err) != statusProtocolViolation {
		t.Errorf("garbage: %v", err)
	}
	// Not an upgrade.
	req, _ := http.NewRequest(http.MethodGet, env.https.URL+"/_bus", nil)
	req.Host = "a.com"
	resp, err := http.DefaultClient.Do(req)
	if err == nil {
		resp.Body.Close()
	}
	if err != nil || resp.StatusCode != http.StatusUpgradeRequired {
		t.Errorf("plain GET: %v %v", resp, err)
	}
	// Publishing over HTTP: the client's grants and the size.
	for _, c := range []struct {
		token, channel, data string
		want                 int
	}{
		{tokenDrawr, "money.x", `1`, http.StatusForbidden},
		{tokenDrawr, "drawr.Bad", `1`, http.StatusBadRequest},
		{tokenDrawr + "x", "drawr.x", `1`, http.StatusUnauthorized},
		{tokenDrawr, "drawr.x", `"` + strings.Repeat("a", maxBusData) + `"`, http.StatusRequestEntityTooLarge},
	} {
		if got := env.publish(t, c.token, c.channel, c.data); got != c.want {
			t.Errorf("publish %s: %d, want %d", c.channel, got, c.want)
		}
	}
}

// A reload that changes the route closes its browsers (4001); other changes keep them.
func TestBrowserRouteReload(t *testing.T) {
	env := newBrowserEnv(t)
	conn, _, err := env.dialBrowser(t, "a.com", "https://a.com", "")
	if err != nil {
		t.Fatal(err)
	}
	if code := subscribe(t, conn, "drawr.main_page"); code != "" {
		t.Fatal(code)
	}
	env.proxy.Reload() // unchanged
	env.publish(t, tokenDrawr, "drawr.main_page", `1`)
	expectMessage(t, conn, "drawr.main_page", `1`)

	writeFile(t, env.config, strings.Replace(browserSite("http://127.0.0.1:1"), "drawr.game.*", "drawr.games.*", 1))
	env.proxy.Reload()
	if _, err := conn.read(); websocket.CloseStatus(err) != statusAccessChanged {
		t.Errorf("after the route changed: %v", err)
	}
}

func TestBrowserRouteConfig(t *testing.T) {
	base := browserSite("http://127.0.0.1:1")
	if _, err := ParseFile([]byte(base)); err != nil {
		t.Fatal(err)
	}
	for name, config := range map[string]string{
		"client of another file": strings.Replace(base, "client: drawr", "client: money", 1),
		"public outside":         strings.Replace(base, "drawr.main_page", "money.main_page", 1),
		"auth to itself":         strings.Replace(base, "auth: /api/bus/auth", "auth: /_bus/x", 1),
		"auth not clean":         strings.Replace(base, "auth: /api/bus/auth", "auth: /api/../x", 1),
		"bus and upstream":       strings.Replace(base, "      - paths: [/_bus]\n", "      - paths: [/_bus]\n        upstream: http://x:1\n", 1),
		"nothing allowed": strings.Replace(strings.Replace(base, "          public: [drawr.main_page, drawr.game.*]\n", "", 1),
			"          auth: /api/bus/auth\n", "", 1),
	} {
		if _, err := ParseFile([]byte(config)); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}
}
