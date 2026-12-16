package main

import (
	"bufio"
	"crypto/tls"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// testPortServer: what a node serves on a port, a little SMTP-like server that tells what it
// knows of the connection: a greeting, EHLO answered with two lines, QUIT, other lines echoed.
func testPortServer(w http.ResponseWriter, r *http.Request) {
	w.WriteHeader(http.StatusOK)
	w.(http.Flusher).Flush()
	tlsVersion := r.Header.Get(nodeTLSVersionHeader)
	if tlsVersion == "" {
		tlsVersion = "plain"
	}
	about := fmt.Sprintf("port=%s tls=%q remote=%s", r.Header.Get(nodePortHeader), tlsVersion, r.Header.Get(nodeRemoteHeader))
	say := func(text string) {
		io.WriteString(w, text) //nolint:errcheck
		w.(http.Flusher).Flush()
	}
	say("220 node " + about + "\r\n")
	lines := bufio.NewScanner(r.Body)
	for lines.Scan() {
		line := strings.TrimRight(lines.Text(), "\r")
		switch {
		case strings.HasPrefix(line, "EHLO"):
			say("250-node\r\n250 8BITMIME\r\n")
		case line == "QUIT":
			say("221 bye\r\n")
			return
		default:
			say("250 echo: " + line + " " + about + "\r\n")
		}
	}
}

type portEnv struct {
	proxy *Proxy
}

func newPortEnv(t *testing.T) *portEnv {
	t.Helper()
	dir := t.TempDir()
	cert, key := writeCert(t, dir, "mail", "mail.example.com", 1)
	config := fmt.Sprintf(`
sites:
  - domains: [mail.example.com]
    tls: {cert: %s, key: %s}
    routes:
      - {paths: [/], node: greymail}
bus:
  clients:
    - {name: greymail, token_sha256: %s, publish: ["greymail.*"], subscribe: ["greymail.*"]}
ports:
  - {port: 2525, node: greymail}
  - {port: 993, node: greymail, tls: {domain: mail.example.com}}
  - {port: 25, node: greymail, protocol: smtp, tls: {domain: mail.example.com}}
`, cert, key, tokenHash(tokenMail))
	writeFile(t, filepath.Join(dir, "site.yaml"), config)
	proxy := NewProxy(Options{ConfigDir: dir, PollInterval: time.Hour})
	proxy.Bus.Nodes.hold = 300 * time.Millisecond
	proxy.Reload()
	proxy.Ports.listen = func(int) (net.Listener, error) { return net.Listen("tcp", "127.0.0.1:0") }
	proxy.Ports.Enable()
	busTS := httptest.NewServer(proxy.Bus)
	t.Cleanup(func() {
		proxy.Ports.Close()
		proxy.Bus.Close()
		busTS.Close()
	})
	if _, err := dialNode(t, busTS.URL, tokenMail, "a", nodeApp("a")); err != nil {
		t.Fatal(err)
	}
	deadline := time.Now().Add(5 * time.Second)
	for proxy.Bus.Nodes.Count("greymail")[nodeReady] != 1 {
		if time.Now().After(deadline) {
			t.Fatal("node not ready")
		}
		time.Sleep(5 * time.Millisecond)
	}
	return &portEnv{proxy: proxy}
}

func (e *portEnv) dial(t *testing.T, port int) net.Conn {
	t.Helper()
	conn, err := net.Dial("tcp", e.proxy.Ports.Addr(port).String())
	if err != nil {
		t.Fatal(err)
	}
	conn.SetDeadline(time.Now().Add(5 * time.Second)) //nolint:errcheck
	t.Cleanup(func() { conn.Close() })
	return conn
}

// smtpConn: a client side of a line protocol.
type smtpConn struct {
	t    *testing.T
	conn net.Conn
	r    *bufio.Reader
}

func newSMTPConn(t *testing.T, conn net.Conn) *smtpConn {
	return &smtpConn{t: t, conn: conn, r: bufio.NewReader(conn)}
}

func (c *smtpConn) send(line string) {
	c.t.Helper()
	if _, err := io.WriteString(c.conn, line+"\r\n"); err != nil {
		c.t.Fatal(err)
	}
}

// reply reads one reply, continuation lines included, joined by "|".
func (c *smtpConn) reply() string {
	c.t.Helper()
	var lines []string
	for {
		line, err := c.r.ReadString('\n')
		if err != nil {
			c.t.Fatalf("reply: %q %v", lines, err)
		}
		line = strings.TrimRight(line, "\r\n")
		lines = append(lines, line)
		if len(line) < 4 || line[3] != '-' {
			return strings.Join(lines, "|")
		}
	}
}

func TestPortRaw(t *testing.T) {
	env := newPortEnv(t)
	c := newSMTPConn(t, env.dial(t, 2525))
	if got := c.reply(); !strings.HasPrefix(got, `220 node port=2525 tls="plain" remote=127.0.0.1:`) {
		t.Fatalf("greeting %q", got)
	}
	c.send("hello")
	if got := c.reply(); !strings.HasPrefix(got, "250 echo: hello") {
		t.Fatalf("echo %q", got)
	}
}

func TestPortTLS(t *testing.T) {
	env := newPortEnv(t)
	conn := tls.Client(env.dial(t, 993), &tls.Config{InsecureSkipVerify: true}) // no server name: the port's certificate anyway
	c := newSMTPConn(t, conn)
	if got := c.reply(); !strings.HasPrefix(got, `220 node port=993 tls="TLS 1.3" remote=127.0.0.1:`) {
		t.Fatalf("greeting %q", got)
	}
	if name := conn.ConnectionState().PeerCertificates[0].Subject.CommonName; name != "mail.example.com" {
		t.Fatalf("certificate of %s", name)
	}
}

func TestSMTPStartTLS(t *testing.T) {
	env := newPortEnv(t)
	raw := env.dial(t, 25)
	c := newSMTPConn(t, raw)
	if got := c.reply(); got != "220 mail.example.com ESMTP" {
		t.Fatalf("greeting %q", got)
	}
	c.send("EHLO client.example.org")
	if got := c.reply(); !strings.Contains(got, "|250 STARTTLS") {
		t.Fatalf("ehlo %q", got)
	}
	c.send("STARTTLS")
	if got := c.reply(); !strings.HasPrefix(got, "220 ") {
		t.Fatalf("starttls %q", got)
	}
	conn := tls.Client(raw, &tls.Config{ServerName: "mail.example.com", InsecureSkipVerify: true})
	if err := conn.Handshake(); err != nil {
		t.Fatal(err)
	}
	c = newSMTPConn(t, conn)
	// The node's greeting is dropped: the client's next reply is the node's EHLO.
	c.send("EHLO client.example.org")
	if got := c.reply(); got != "250-node|250 8BITMIME" {
		t.Fatalf("ehlo after tls %q", got)
	}
	c.send("MAIL FROM:<a@example.org>")
	if got := c.reply(); !strings.HasPrefix(got, `250 echo: MAIL FROM:<a@example.org> port=25 tls="TLS 1.3" remote=127.0.0.1:`) {
		t.Fatalf("mail %q", got)
	}
	c.send("QUIT")
	if got := c.reply(); got != "221 bye" {
		t.Fatalf("quit %q", got)
	}
}

// A client that never starts TLS: the node gets the session from its first other command, the
// client's EHLO replayed.
func TestSMTPPlain(t *testing.T) {
	env := newPortEnv(t)
	c := newSMTPConn(t, env.dial(t, 25))
	c.reply()
	c.send("MAIL FROM:<a@example.org>")
	if got := c.reply(); !strings.HasPrefix(got, "503 ") {
		t.Fatalf("mail before ehlo %q", got)
	}
	c.send("HELO client.example.org")
	c.reply()
	c.send("NOOP")
	if got := c.reply(); !strings.HasPrefix(got, "250 ") {
		t.Fatalf("noop %q", got)
	}
	c.send("MAIL FROM:<a@example.org>")
	if got := c.reply(); !strings.HasPrefix(got, `250 echo: MAIL FROM:<a@example.org> port=25 tls="plain"`) {
		t.Fatalf("mail %q", got)
	}
	c.send("RCPT TO:<b@example.com>") // pipelined commands after the switch go to the node as they are
	if got := c.reply(); !strings.HasPrefix(got, "250 echo: RCPT TO:<b@example.com>") {
		t.Fatalf("rcpt %q", got)
	}
}

// Commands sent together with STARTTLS would be read as if encrypted (CVE-2011-0411): refused.
func TestSMTPStartTLSInjection(t *testing.T) {
	env := newPortEnv(t)
	raw := env.dial(t, 25)
	c := newSMTPConn(t, raw)
	c.reply()
	c.send("EHLO client.example.org")
	c.reply()
	io.WriteString(raw, "STARTTLS\r\nMAIL FROM:<evil@example.org>\r\n") //nolint:errcheck
	if got := c.reply(); !strings.HasPrefix(got, "554 ") {
		t.Fatalf("injection %q", got)
	}
	if _, err := c.r.ReadString('\n'); err == nil {
		t.Fatal("still open")
	}
}

func TestSMTPLimits(t *testing.T) {
	env := newPortEnv(t)
	c := newSMTPConn(t, env.dial(t, 25))
	c.reply()
	c.send(strings.Repeat("x", smtpMaxLine+10))
	if got := c.reply(); !strings.HasPrefix(got, "500 ") {
		t.Fatalf("long line %q", got)
	}
	c = newSMTPConn(t, env.dial(t, 25))
	c.reply()
	for range smtpMaxPreCommands {
		c.send("NOOP")
		c.reply()
	}
	if got := c.reply(); !strings.HasPrefix(got, "421 ") {
		t.Fatalf("too many commands %q", got)
	}
}

// No node: a raw connection is closed, an SMTP client hears 421.
func TestPortWithoutNode(t *testing.T) {
	env := newPortEnv(t)
	env.proxy.Bus.Nodes.Close()
	deadline := time.Now().Add(5 * time.Second)
	for len(env.proxy.Bus.Nodes.Count("greymail")) != 0 && time.Now().Before(deadline) {
		time.Sleep(5 * time.Millisecond)
	}
	raw := env.dial(t, 2525)
	if _, err := bufio.NewReader(raw).ReadString('\n'); err == nil {
		t.Fatal("raw port answered without a node")
	}
	c := newSMTPConn(t, env.dial(t, 25))
	c.reply()
	c.send("EHLO client.example.org")
	c.reply()
	c.send("MAIL FROM:<a@example.org>")
	if got := c.reply(); !strings.HasPrefix(got, "421 ") {
		t.Fatalf("without a node %q", got)
	}
}

func TestPortConfig(t *testing.T) {
	head := "sites:\n  - domains: [mail.example.com]\n    tls: {acme: true}\n    routes:\n      - {paths: [/], node: greymail}\n" +
		"bus:\n  clients:\n    - {name: greymail, token_sha256: " + tokenHash(tokenMail) + ", publish: [\"greymail.*\"]}\nports:\n"
	if _, err := ParseFile([]byte(head + "  - {port: 25, node: greymail, protocol: smtp, tls: {domain: mail.example.com}}\n")); err != nil {
		t.Fatalf("valid: %v", err)
	}
	for name, port := range map[string]string{
		"reserved":         "{port: 443, node: greymail}",
		"bus listener":     "{port: 7070, node: greymail}",
		"metrics listener": "{port: 9090, node: greymail}",
		"out of range":     "{port: 70000, node: greymail}",
		"smtp without tls": "{port: 25, node: greymail, protocol: smtp}",
		"unknown protocol": "{port: 25, node: greymail, protocol: http}",
		"foreign domain":   "{port: 993, node: greymail, tls: {domain: other.example.com}}",
		"foreign node":     "{port: 25, node: money}",
		"listed twice":     "{port: 25, node: greymail}\n  - {port: 25, node: greymail}",
		"bad target":       "{port: 25, node: greymail, target: 0x}",
	} {
		if _, err := ParseFile([]byte(head + "  - " + port + "\n")); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}
	// Another file cannot take a port.
	dir := t.TempDir()
	writeFile(t, filepath.Join(dir, "a.yaml"), head+"  - {port: 25, node: greymail}\n")
	other := strings.NewReplacer("greymail", "money", "mail.example.com", "money.example.com", tokenHash(tokenMail), tokenHash(tokenOther)).Replace(head)
	writeFile(t, filepath.Join(dir, "b.yaml"), other+"  - {port: 25, node: money}\n")
	accepted, errs, err := loadDir(dir, nil, NewCertFiles())
	if err != nil || len(accepted) != 1 || len(errs) != 1 || !strings.Contains(errs[0].Error(), "port 25 is already served by a.yaml") {
		t.Fatalf("conflict: %v %v %v", accepted, errs, err)
	}
}
