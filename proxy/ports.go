package main

import (
	"bufio"
	"context"
	"crypto/tls"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"sort"
	"strconv"
	"sync"
	"sync/atomic"
	"time"
)

// Ports: TCP ports of the config files (ports_config.go) served by nodes. The proxy listens on
// every configured port (the container must publish it) and carries each connection to a node
// of the port's client over a CONNECT stream of the node connection (NODES.md, port streams):
// the raw bytes, after TLS when the proxy terminates it, or after the SMTP dialog up to STARTTLS
// (smtp.go). The node learns the client's address and the TLS parameters from the stream's
// headers.
const (
	nodePortHeader          = "X-Node-Port"
	nodeRemoteHeader        = "X-Node-Remote"
	nodeTLSVersionHeader    = "X-Node-TLS-Version"
	nodeTLSCipherHeader     = "X-Node-TLS-Cipher"
	nodeTLSServerNameHeader = "X-Node-TLS-Server-Name"
	portHandshakeTimeout    = 10 * time.Second
)

// PortListeners opens and closes the listeners of the configured ports. A port that cannot be
// opened (not published, taken) is logged and retried by Retry.
type PortListeners struct {
	serve  func(net.Conn, *Port)
	listen func(port int) (net.Listener, error)

	mu        sync.Mutex
	enabled   bool
	desired   []Port
	listeners map[int]*portListener
	failed    map[int]bool
}

type portListener struct {
	ln    net.Listener
	route atomic.Pointer[Port]
}

func NewPortListeners(serve func(net.Conn, *Port)) *PortListeners {
	return &PortListeners{
		serve:     serve,
		listen:    func(port int) (net.Listener, error) { return net.Listen("tcp", ":"+strconv.Itoa(port)) },
		listeners: map[int]*portListener{},
		failed:    map[int]bool{},
	}
}

// Enable starts listening (the proxy serves; never with -check).
func (l *PortListeners) Enable() {
	l.mu.Lock()
	l.enabled = true
	desired := l.desired
	l.mu.Unlock()
	l.Update(desired)
}

// Update makes the listeners those of ports: new ones are opened, removed ones closed (their
// connections continue), the others serve the new settings from their next connection.
func (l *PortListeners) Update(ports []Port) {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.desired = ports
	if !l.enabled {
		return
	}
	want := map[int]Port{}
	for _, port := range ports {
		want[port.Port] = port
	}
	for number, pl := range l.listeners {
		if _, ok := want[number]; !ok {
			pl.ln.Close()
			delete(l.listeners, number)
			slog.Info("port: closed", "port", number)
		}
	}
	l.failed = map[int]bool{}
	numbers := make([]int, 0, len(want))
	for number := range want {
		numbers = append(numbers, number)
	}
	sort.Ints(numbers)
	for _, number := range numbers {
		port := want[number]
		if pl, ok := l.listeners[number]; ok {
			pl.route.Store(&port)
			continue
		}
		ln, err := l.listen(number)
		if err != nil {
			slog.Error("port: cannot listen (is it published by the proxy's container?)", "port", number, "node", port.Node, "error", err)
			l.failed[number] = true
			continue
		}
		pl := &portListener{ln: ln}
		pl.route.Store(&port)
		l.listeners[number] = pl
		slog.Info("port: listening", "port", number, "node", port.Node, "target", port.Target, "protocol", port.Protocol, "tls", port.TLSDomain)
		go l.accept(pl)
	}
}

// Retry opens the ports that failed (called periodically).
func (l *PortListeners) Retry() {
	l.mu.Lock()
	failed := len(l.failed) > 0
	desired := l.desired
	l.mu.Unlock()
	if failed {
		l.Update(desired)
	}
}

// Addr: the address of a port's listener (tests).
func (l *PortListeners) Addr(port int) net.Addr {
	l.mu.Lock()
	defer l.mu.Unlock()
	if pl, ok := l.listeners[port]; ok {
		return pl.ln.Addr()
	}
	return nil
}

func (l *PortListeners) Close() {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.enabled = false
	for number, pl := range l.listeners {
		pl.ln.Close()
		delete(l.listeners, number)
	}
}

func (l *PortListeners) accept(pl *portListener) {
	backoff := 5 * time.Millisecond
	for {
		conn, err := pl.ln.Accept()
		if err != nil {
			if errors.Is(err, net.ErrClosed) {
				return
			}
			time.Sleep(backoff) // EMFILE and the like
			backoff = min(backoff*2, time.Second)
			continue
		}
		backoff = 5 * time.Millisecond
		go l.serve(conn, pl.route.Load())
	}
}

// servePort carries one connection of a port to a node.
func (p *Proxy) servePort(conn net.Conn, port *Port) {
	start := time.Now()
	defer conn.Close()
	header := http.Header{}
	header.Set(nodePortHeader, strconv.Itoa(port.Target))
	header.Set(nodeRemoteHeader, conn.RemoteAddr().String())
	var err error
	switch {
	case port.Protocol == portSMTP:
		err = p.serveSMTP(conn, port, header)
	case port.TLSDomain != "":
		tlsConn := tls.Server(conn, p.portTLSConfig(port.TLSDomain))
		if err = handshake(tlsConn); err == nil {
			setTLSHeaders(header, tlsConn.ConnectionState())
			err = p.carry(tlsConn, tlsConn, port.Node, header, nil)
		}
	default:
		err = p.carry(conn, conn, port.Node, header, nil)
	}
	attrs := []any{"port", port.Port, "node", port.Node, "remote", conn.RemoteAddr().String(), "duration", time.Since(start).Round(time.Millisecond)}
	if err != nil && !errors.Is(err, io.EOF) {
		attrs = append(attrs, "error", err)
	}
	slog.Info("port: connection", attrs...)
}

// portTLSConfig: the certificate of the port's site whatever the client asks for (mail servers
// often send no server name).
func (p *Proxy) portTLSConfig(domain string) *tls.Config {
	return &tls.Config{
		MinVersion: tls.VersionTLS12,
		GetCertificate: func(hello *tls.ClientHelloInfo) (*tls.Certificate, error) {
			named := *hello
			named.ServerName = domain
			return p.GetCertificate(&named)
		},
	}
}

func handshake(conn *tls.Conn) error {
	conn.SetDeadline(time.Now().Add(portHandshakeTimeout)) //nolint:errcheck
	defer conn.SetDeadline(time.Time{})                    //nolint:errcheck
	if err := conn.Handshake(); err != nil {
		return fmt.Errorf("tls handshake: %w", err)
	}
	return nil
}

func setTLSHeaders(header http.Header, state tls.ConnectionState) {
	header.Set(nodeTLSVersionHeader, tls.VersionName(state.Version))
	header.Set(nodeTLSCipherHeader, tls.CipherSuiteName(state.CipherSuite))
	if state.ServerName != "" {
		header.Set(nodeTLSServerNameHeader, state.ServerName)
	}
}

// carry opens a port stream to a node of name and copies both ways until either side ends.
// clientReader may hold bytes already read from client; prepare, when set, runs on the
// stream first (the SMTP replay).
func (p *Proxy) carry(client net.Conn, clientReader io.Reader, name string, header http.Header, prepare func(*nodeStream, *bufio.Reader) error) error {
	stream, err := p.Bus.Nodes.openStream(name, header)
	if err != nil {
		return err
	}
	defer stream.Close()
	fromNode := bufio.NewReader(stream)
	if prepare != nil {
		if err := prepare(stream, fromNode); err != nil {
			return err
		}
	}
	return pipe(client, clientReader, stream, fromNode)
}

// pipe copies client → node and node → client; the end of the node's side ends the connection,
// the end of the client's closes the node's request body (the node sees EOF and may still answer).
func pipe(client net.Conn, clientReader io.Reader, stream *nodeStream, fromNode io.Reader) error {
	go func() {
		io.Copy(stream, clientReader) //nolint:errcheck
		stream.CloseWrite()
	}()
	_, err := io.Copy(client, fromNode)
	return err
}

// openStream opens a port stream to a ready node of name (waiting up to the hold time for one).
// The stream counts as an in-flight request of the node until closed.
func (n *NodeRegistry) openStream(name string, header http.Header) (*nodeStream, error) {
	ctx, cancel := context.WithCancel(context.Background())
	c, err := n.pick(ctx, name)
	if err != nil {
		cancel()
		return nil, err
	}
	body, send := io.Pipe()
	req, _ := http.NewRequestWithContext(ctx, http.MethodConnect, "http://"+name+".node", body)
	req.Header = header.Clone()
	c.begin()
	resp, err := c.cc.RoundTrip(req)
	if err != nil {
		send.Close()
		cancel()
		c.end()
		return nil, err
	}
	if resp.StatusCode != http.StatusOK {
		resp.Body.Close()
		send.Close()
		cancel()
		c.end()
		return nil, fmt.Errorf("node %s (%s) refused port %s: %s", name, c.instance, header.Get(nodePortHeader), resp.Status)
	}
	return &nodeStream{body: resp.Body, send: send, cancel: cancel, done: c.end}, nil
}

// nodeStream: a port stream; Read is the node's bytes, Write the client's.
type nodeStream struct {
	body   io.ReadCloser
	send   *io.PipeWriter
	cancel context.CancelFunc
	done   func()
	once   sync.Once
}

func (s *nodeStream) Read(p []byte) (int, error)  { return s.body.Read(p) }
func (s *nodeStream) Write(p []byte) (int, error) { return s.send.Write(p) }
func (s *nodeStream) CloseWrite()                 { s.send.Close() }

func (s *nodeStream) Close() error {
	s.once.Do(func() {
		s.send.Close()
		s.body.Close()
		s.cancel()
		s.done()
	})
	return nil
}
