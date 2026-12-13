package main

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/coder/websocket"
)

const (
	tokenMail  = "mail-token-0123456789abcdef0123456789abcdef"
	tokenOther = "other-token-0123456789abcdef0123456789abcde"
)

func tokenHash(token string) string {
	sum := sha256.Sum256([]byte(token))
	return hex.EncodeToString(sum[:])
}

func busClient(t *testing.T, name, token string, publish, subscribe []string) *BusClient {
	t.Helper()
	client, err := validateBusClient(BusClientConfig{Name: name, TokenSHA256: tokenHash(token), Publish: publish, Subscribe: subscribe})
	if err != nil {
		t.Fatal(err)
	}
	return client
}

func TestBusConfig(t *testing.T) {
	file, err := ParseFile([]byte(`
bus:
  clients:
    - name: greymail
      token_sha256: ` + tokenHash(tokenMail) + `
      publish: ["greymail.*"]
      subscribe: ["greymail.mailbox", "greymail"]
`))
	if err != nil {
		t.Fatal(err)
	}
	client := file.BusClients[0]
	for channel, want := range map[string]bool{"greymail.mailbox": true, "greymail.a.b": true, "greymail": false, "greymailx.a": false, "money.a": false} {
		if got := client.Publish.Allows(channel); got != want {
			t.Errorf("publish %s: %v, want %v", channel, got, want)
		}
	}
	if !client.Subscribe.Allows("greymail") || client.Subscribe.Allows("greymail.other") {
		t.Error("subscribe: exact names only")
	}

	for name, config := range map[string]string{
		"outside the namespace": `{name: greymail, token_sha256: ` + tokenHash(tokenMail) + `, publish: ["money.*"]}`,
		"prefix trick":          `{name: greymail, token_sha256: ` + tokenHash(tokenMail) + `, publish: ["greymailx.*"]}`,
		"wildcard everything":   `{name: greymail, token_sha256: ` + tokenHash(tokenMail) + `, subscribe: ["*"]}`,
		"plain token":           `{name: greymail, token_sha256: ` + tokenMail + `, publish: ["greymail.*"]}`,
		"no channels":           `{name: greymail, token_sha256: ` + tokenHash(tokenMail) + `}`,
		"bad name":              `{name: Grey, token_sha256: ` + tokenHash(tokenMail) + `, publish: ["grey.*"]}`,
	} {
		if _, err := ParseFile([]byte("bus:\n  clients:\n    - " + config + "\n")); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}
}

// A file may not take the name (namespace) or the token of a client of another file.
func TestBusClientOwnedByOneFile(t *testing.T) {
	dir := t.TempDir()
	write := func(name, client, token string) {
		data := "bus:\n  clients:\n    - {name: " + client + ", token_sha256: " + tokenHash(token) + ", publish: [\"" + client + ".*\"]}\n"
		if err := os.WriteFile(filepath.Join(dir, name), []byte(data), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	write("a.yaml", "greymail", tokenMail)
	write("b.yaml", "greymail", tokenOther)
	write("c.yaml", "money", tokenMail)
	accepted, errs, err := loadDir(dir, nil, NewCertFiles())
	if err != nil {
		t.Fatal(err)
	}
	if len(accepted) != 1 || accepted["a.yaml"] == nil || len(errs) != 2 {
		t.Fatalf("accepted %v, errors %v", accepted, errs)
	}
}

type testBusConn struct {
	t  *testing.T
	ws *websocket.Conn
	id int64
}

func dialBus(t *testing.T, server *httptest.Server, token string) (*testBusConn, *http.Response, error) {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	ws, resp, err := websocket.Dial(ctx, "ws"+strings.TrimPrefix(server.URL, "http")+BusPath, &websocket.DialOptions{
		HTTPHeader: http.Header{"Authorization": {"Bearer " + token}},
	})
	if err != nil {
		return nil, resp, err
	}
	conn := &testBusConn{t: t, ws: ws}
	t.Cleanup(func() { ws.CloseNow() }) //nolint:errcheck
	return conn, resp, nil
}

func (c *testBusConn) send(frame busFrame) {
	c.t.Helper()
	data, _ := json.Marshal(frame)
	if err := c.ws.Write(context.Background(), websocket.MessageText, data); err != nil {
		c.t.Fatal(err)
	}
}

func (c *testBusConn) read() (busFrame, error) {
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	_, data, err := c.ws.Read(ctx)
	if err != nil {
		return busFrame{}, err
	}
	var frame busFrame
	err = json.Unmarshal(data, &frame)
	return frame, err
}

// call sends a frame with an id and returns the reply to it ("" for an ack, else the error).
func (c *testBusConn) call(frame busFrame) string {
	c.t.Helper()
	c.id++
	frame.ID = c.id
	c.send(frame)
	reply, err := c.read()
	if err != nil {
		c.t.Fatal(err)
	}
	if reply.ID != c.id {
		c.t.Fatalf("reply %+v to frame %d", reply, c.id)
	}
	return reply.Error
}

func newTestBus(t *testing.T) (*Bus, *httptest.Server) {
	bus := NewBus()
	bus.Update([]*BusClient{
		busClient(t, "greymail", tokenMail, []string{"greymail.*"}, []string{"greymail.*"}),
		busClient(t, "money", tokenOther, []string{"money.*"}, []string{"money.*"}),
	})
	server := httptest.NewServer(bus)
	t.Cleanup(func() {
		bus.Close()
		server.Close()
	})
	return bus, server
}

func TestBusRejectsUnknownTokens(t *testing.T) {
	_, server := newTestBus(t)
	for _, token := range []string{"", "short", tokenMail + "x", tokenHash(tokenMail)} {
		if _, resp, err := dialBus(t, server, token); err == nil || resp == nil || resp.StatusCode != http.StatusUnauthorized {
			t.Errorf("token %q: %v", token, err)
		}
	}
}

func TestBusDelivery(t *testing.T) {
	_, server := newTestBus(t)
	a, _, err := dialBus(t, server, tokenMail) // two instances of greymail
	if err != nil {
		t.Fatal(err)
	}
	b, _, err := dialBus(t, server, tokenMail)
	if err != nil {
		t.Fatal(err)
	}
	other, _, err := dialBus(t, server, tokenOther)
	if err != nil {
		t.Fatal(err)
	}
	for _, conn := range []*testBusConn{a, b} {
		if e := conn.call(busFrame{Type: "subscribe", Channel: "greymail.mailbox"}); e != "" {
			t.Fatal(e)
		}
	}
	// Another project can neither subscribe to nor publish into greymail's channels.
	if e := other.call(busFrame{Type: "subscribe", Channel: "greymail.mailbox"}); !strings.Contains(e, "not allowed") {
		t.Fatalf("foreign subscribe: %q", e)
	}
	if e := other.call(busFrame{Type: "publish", Channel: "greymail.mailbox", Data: json.RawMessage(`"x"`)}); !strings.Contains(e, "not allowed") {
		t.Fatalf("foreign publish: %q", e)
	}
	if e := a.call(busFrame{Type: "publish", Channel: "greymail.mailbox", Data: json.RawMessage(`{"id":42}`)}); e != "" {
		t.Fatal(e)
	}
	got, err := b.read()
	if err != nil || got.Type != "message" || got.Channel != "greymail.mailbox" || string(got.Data) != `{"id":42}` {
		t.Fatalf("delivered %+v, %v", got, err)
	}
	// Not echoed to the publisher: its next frame is the ack of the next call.
	if e := a.call(busFrame{Type: "unsubscribe", Channel: "greymail.mailbox"}); e != "" {
		t.Fatal(e)
	}
	for _, frame := range []busFrame{
		{Type: "publish", Channel: "greymail.mailbox"},
		{Type: "publish", Channel: "greymail.mailbox", Data: json.RawMessage(`"` + strings.Repeat("x", maxBusData) + `"`)},
		{Type: "subscribe", Channel: "Greymail"},
		{Type: "nonsense", Channel: "greymail.x"},
	} {
		if e := a.call(frame); e == "" {
			t.Errorf("%+v accepted", frame.Type)
		}
	}
}

func TestBusAccessChangeCloses(t *testing.T) {
	bus, server := newTestBus(t)
	conn, _, err := dialBus(t, server, tokenMail)
	if err != nil {
		t.Fatal(err)
	}
	if e := conn.call(busFrame{Type: "subscribe", Channel: "greymail.x"}); e != "" {
		t.Fatal(e)
	}
	// Unchanged clients keep their connections.
	bus.Update([]*BusClient{busClient(t, "greymail", tokenMail, []string{"greymail.*"}, []string{"greymail.*"})})
	if e := conn.call(busFrame{Type: "subscribe", Channel: "greymail.y"}); e != "" {
		t.Fatal(e)
	}
	bus.Update([]*BusClient{busClient(t, "greymail", tokenMail, []string{"greymail.*"}, []string{"greymail.x"})})
	if _, err := conn.read(); websocket.CloseStatus(err) != statusAccessChanged {
		t.Fatalf("after the change: %v", err)
	}
	// The removed token no longer connects.
	bus.Update(nil)
	if _, resp, err := dialBus(t, server, tokenMail); err == nil || resp.StatusCode != http.StatusUnauthorized {
		t.Fatalf("removed client: %v", err)
	}
}

func TestBusSlowSubscriberIsDisconnected(t *testing.T) {
	_, server := newTestBus(t)
	slow, _, err := dialBus(t, server, tokenMail)
	if err != nil {
		t.Fatal(err)
	}
	publisher, _, err := dialBus(t, server, tokenMail)
	if err != nil {
		t.Fatal(err)
	}
	if e := slow.call(busFrame{Type: "subscribe", Channel: "greymail.x"}); e != "" {
		t.Fatal(e)
	}
	// The slow one does not read; its buffer and the socket fill up.
	data := json.RawMessage(`"` + strings.Repeat("x", 32<<10) + `"`)
	for range busSendBuffer * 4 {
		publisher.send(busFrame{Type: "publish", Channel: "greymail.x", Data: data})
	}
	deadline := time.Now().Add(5 * time.Second)
	for {
		_, err := slow.read()
		if status := websocket.CloseStatus(err); status == statusSlowConsumer {
			return
		} else if err != nil && status != -1 {
			t.Fatalf("closed with %v", err)
		}
		if time.Now().After(deadline) {
			t.Fatal("the slow subscriber was not disconnected")
		}
	}
}

// A rejection says why (for the logs) and never contains the token.
func TestBusRejectionReasons(t *testing.T) {
	bus, _ := newTestBus(t)
	for header, want := range map[string]string{
		"":                          "no Authorization header",
		"Basic x":                   "not a Bearer token",
		"Bearer short":              "token too short",
		"Bearer " + tokenMail + "x": "unknown token",
	} {
		r := httptest.NewRequest("GET", BusPath, nil)
		if header != "" {
			r.Header.Set("Authorization", header)
		}
		client, why := bus.authenticate(r)
		text := fmt.Sprint(why...)
		if client != nil || !strings.Contains(text, want) || strings.Contains(text, tokenMail) {
			t.Errorf("%q: %v %s", header, client, text)
		}
	}
	r := httptest.NewRequest("GET", BusPath, nil)
	r.Header.Set("Authorization", "Bearer "+tokenMail+"x")
	_, why := bus.authenticate(r)
	if text := fmt.Sprint(why...); !strings.Contains(text, "greymail:"+tokenHash(tokenMail)[:8]) {
		t.Errorf("known clients missing: %s", text)
	}
	r.Header.Set("Authorization", "Bearer "+tokenMail)
	if client, _ := bus.authenticate(r); client == nil || client.Name != "greymail" {
		t.Errorf("valid token: %v", client)
	}
}
