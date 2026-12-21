package main

import (
	"bufio"
	"context"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"golang.org/x/net/http2"
)

// Nodes: services that open their own connection to the proxy and serve the routes `node: <name>`
// over it (protocol in NODES.md). The node dials the internal listener (-bus), upgrades with the
// token of the bus client <name>, then the connection carries HTTP/2 with the proxy as the client.
// A control stream says when the node is ready and when it drains; the proxy keeps that state
// itself and never asks the HTTP/2 connection under its own lock.
const (
	NodePath = "/node"
	// RemoteNodePath: where a node outside the server's network connects, on the public HTTPS
	// listener of a domain of its own site (remote_nodes: true): https://ci.example.com/_grey/node.
	RemoteNodePath  = "/_grey/node"
	nodeProtocol    = "grey-node/1"
	nodeControlPath = "/_node/control"
	// nodeBusPath: the bus stream the proxy opens when the node says "bus" (bus.go, streamWire).
	nodeBusPath = "/_node/bus"
	// nodeTunnelHeader marks a CONNECT stream carrying the raw bytes of an upgraded HTTP/1.1
	// connection (WebSocket), served by the node with an in-process HTTP/1.1 server.
	nodeTunnelHeader = "X-Node-Tunnel"
	// nodeHold: how long a request waits for a ready node of its route (a node restarting, the
	// proxy just started) before 503.
	nodeHold = 10 * time.Second
	// nodeReadyTimeout: a connected node must say "ready" within it.
	nodeReadyTimeout = 30 * time.Second
)

// errNoNode: no ready node of the route within the hold time (503).
var errNoNode = errors.New("no ready node")

type nodeState int32

const (
	nodeConnecting nodeState = iota
	nodeReady
	nodeDraining
	nodeClosed
)

func (s nodeState) String() string {
	return [...]string{"connecting", "ready", "draining", "closed"}[s]
}

type nodeConn struct {
	client   *BusClient
	instance string
	remote   string
	// external: connected over the public HTTPS listener (RemoteNodePath), not -bus.
	external bool
	cc       *http2.ClientConn
	conn     net.Conn
	state    atomic.Int32
	// inFlight: requests sent to the node whose response is not yet fully read (or tunnels
	// open). A draining node is closed by the proxy when it reaches 0: the proxy, not the node,
	// knows when the last byte of every answer has arrived.
	inFlight atomic.Int64
	// busOpen: a bus stream is open (a repeated "bus" opens no second one).
	busOpen atomic.Bool
	// keys: the keys the node announced and still holds (node_keys.go), under the registry's mutex.
	keys map[string]struct{}
}

func (c *nodeConn) begin() { c.inFlight.Add(1) }

func (c *nodeConn) end() {
	if c.inFlight.Add(-1) == 0 && c.State() == nodeDraining {
		c.close()
	}
}

func (c *nodeConn) State() nodeState { return nodeState(c.state.Load()) }

func (c *nodeConn) close() {
	c.state.Store(int32(nodeClosed))
	c.conn.Close()
}

type NodeRegistry struct {
	// bus: the message bus whose clients the nodes' bus streams are (nil in tests without one).
	bus   *Bus
	mu    sync.Mutex
	nodes map[string][]*nodeConn // by client name
	// keys: the holder of each announced key, by client name and key (node_keys.go).
	keys map[string]map[string]*nodeConn
	// changed is closed (and replaced) whenever a node becomes ready: waiting requests look again.
	changed chan struct{}
	next    atomic.Uint64
	hold    time.Duration
}

func NewNodeRegistry() *NodeRegistry {
	return &NodeRegistry{nodes: map[string][]*nodeConn{}, keys: map[string]map[string]*nodeConn{}, changed: make(chan struct{}), hold: nodeHold}
}

// Count: the nodes of a name by state (for logs and tests).
func (n *NodeRegistry) Count(name string) map[nodeState]int {
	n.mu.Lock()
	defer n.mu.Unlock()
	counts := map[nodeState]int{}
	for _, c := range n.nodes[name] {
		counts[c.State()]++
	}
	return counts
}

// Update closes the nodes of clients that are gone or whose token or grants changed (a config
// reload): they reconnect with the new access.
func (n *NodeRegistry) Update(clients map[[32]byte]*BusClient) {
	n.mu.Lock()
	var stale []*nodeConn
	for _, list := range n.nodes {
		for _, c := range list {
			if current, ok := clients[c.client.TokenHash]; !ok || !current.Same(c.client) || (c.external && !current.RemoteNodes) {
				stale = append(stale, c)
			}
		}
	}
	n.mu.Unlock()
	for _, c := range stale {
		slog.Info("node: access changed, closing", "node", c.client.Name, "instance", c.instance)
		c.close()
	}
}

// Close disconnects every node (the proxy stops).
func (n *NodeRegistry) Close() {
	n.mu.Lock()
	var all []*nodeConn
	for _, list := range n.nodes {
		all = append(all, list...)
	}
	n.mu.Unlock()
	for _, c := range all {
		c.close()
	}
}

// Accept serves the upgrade of an authenticated client into a node connection, until it ends.
func (n *NodeRegistry) Accept(w http.ResponseWriter, r *http.Request, client *BusClient) {
	n.accept(w, r, client, false)
}

// AcceptRemote serves a node connecting from outside over the public HTTPS listener: the client
// must allow it (remote_nodes) and the site of the request's domain must route to it.
func (n *NodeRegistry) AcceptRemote(w http.ResponseWriter, r *http.Request, bus *Bus, site *siteHandler) {
	if r.ProtoMajor != 1 {
		http.Error(w, "HTTP/1.1 with Upgrade: "+nodeProtocol+" expected", http.StatusBadRequest)
		return
	}
	client, why := bus.authenticate(r)
	if client == nil {
		slog.Warn("node: rejected remote connection", append([]any{"remote", r.RemoteAddr, "host", requestHost(r)}, why...)...)
		http.Error(w, "unknown node token", http.StatusUnauthorized)
		return
	}
	if !client.RemoteNodes {
		slog.Warn("node: remote connection of a client without remote_nodes", "node", client.Name, "remote", r.RemoteAddr)
		http.Error(w, "the nodes of "+client.Name+" may not connect from outside (remote_nodes)", http.StatusForbidden)
		return
	}
	if !site.routesTo(client.Name) {
		slog.Warn("node: remote connection on another site", "node", client.Name, "host", requestHost(r), "remote", r.RemoteAddr)
		http.Error(w, requestHost(r)+" does not route to "+client.Name, http.StatusForbidden)
		return
	}
	n.accept(w, r, client, true)
}

func (n *NodeRegistry) accept(w http.ResponseWriter, r *http.Request, client *BusClient, external bool) {
	if !strings.EqualFold(r.Header.Get("Upgrade"), nodeProtocol) {
		http.Error(w, "Upgrade: "+nodeProtocol+" expected", http.StatusBadRequest)
		return
	}
	instance := r.Header.Get("X-Node-Instance")
	conn, brw, err := http.NewResponseController(w).Hijack()
	if err != nil {
		return
	}
	_ = conn.SetDeadline(time.Time{}) // the listener's header timeout must not end the connection
	if _, err := fmt.Fprintf(brw, "HTTP/1.1 101 Switching Protocols\r\nUpgrade: %s\r\nConnection: Upgrade\r\n\r\n", nodeProtocol); err != nil || brw.Flush() != nil {
		conn.Close()
		return
	}
	if brw.Reader.Buffered() > 0 { // the node must wait for 101; HTTP/2 starts with our preface
		slog.Warn("node: data before 101, closing", "node", client.Name, "instance", instance)
		conn.Close()
		return
	}
	// Pings detect a node that vanished without closing (a killed container behind the overlay).
	transport := &http2.Transport{AllowHTTP: true, ReadIdleTimeout: 30 * time.Second, PingTimeout: 10 * time.Second}
	cc, err := transport.NewClientConn(conn)
	if err != nil {
		conn.Close()
		return
	}
	c := &nodeConn{client: client, instance: instance, remote: r.RemoteAddr, external: external, cc: cc, conn: conn, keys: map[string]struct{}{}}
	n.add(c)
	defer n.remove(c)
	n.control(c)
}

// control reads the node's control stream: "ready", later "draining", "bus", "key <k>" and
// "unkey <k>" (node_keys.go); its end is the node's.
func (n *NodeRegistry) control(c *nodeConn) {
	defer c.close()
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	ready := time.AfterFunc(nodeReadyTimeout, func() {
		if c.State() == nodeConnecting {
			slog.Warn("node: not ready in time, closing", "node", c.client.Name, "instance", c.instance)
			c.close()
		}
	})
	defer ready.Stop()
	req, _ := http.NewRequestWithContext(ctx, http.MethodGet, "http://"+c.client.Name+".node"+nodeControlPath, nil)
	resp, err := c.cc.RoundTrip(req)
	if err != nil {
		slog.Warn("node: control stream", "node", c.client.Name, "instance", c.instance, "error", err)
		return
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		slog.Warn("node: control stream refused", "node", c.client.Name, "instance", c.instance, "status", resp.StatusCode)
		return
	}
	lines := bufio.NewScanner(resp.Body)
	for lines.Scan() {
		switch line := strings.TrimSpace(lines.Text()); line {
		case "ready":
			if c.State() == nodeConnecting {
				c.state.Store(int32(nodeReady))
				n.notify()
				slog.Info("node: ready", "node", c.client.Name, "instance", c.instance, "remote", c.remote, "external", c.external, "nodes", n.Count(c.client.Name)[nodeReady])
			}
		case "draining":
			c.state.Store(int32(nodeDraining))
			n.dropKeys(c)
			slog.Info("node: draining", "node", c.client.Name, "instance", c.instance, "in_flight", c.inFlight.Load())
			if c.inFlight.Load() == 0 { // else the last end() closes it
				c.close()
			}
		case "bus":
			if c.State() != nodeClosed && n.bus != nil && c.busOpen.CompareAndSwap(false, true) {
				go n.openBus(c)
			}
		case "":
		default:
			if key, ok := strings.CutPrefix(line, "key "); ok {
				n.announceKey(c, key)
			} else if key, ok := strings.CutPrefix(line, "unkey "); ok {
				n.withdrawKey(c, key)
			} else {
				slog.Warn("node: unknown control line", "node", c.client.Name, "line", line)
			}
		}
	}
}

// openBus opens the node's bus stream and serves it as a client of the bus until it ends (the
// node then says "bus" again while the connection stays). It is not an in-flight request: a
// draining node is closed without waiting for it.
func (n *NodeRegistry) openBus(c *nodeConn) {
	defer c.busOpen.Store(false)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	body, send := io.Pipe()
	req, _ := http.NewRequestWithContext(ctx, http.MethodPost, "http://"+c.client.Name+".node"+nodeBusPath, body)
	resp, err := c.cc.RoundTrip(req)
	if err != nil {
		send.Close()
		if c.State() != nodeClosed {
			slog.Warn("node: bus stream", "node", c.client.Name, "instance", c.instance, "error", err)
		}
		return
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		send.Close()
		slog.Warn("node: bus stream refused", "node", c.client.Name, "instance", c.instance, "status", resp.StatusCode)
		return
	}
	n.bus.serve(c.client, newStreamWire(send, resp.Body, cancel), c.remote, "node "+c.instance)
}

func (n *NodeRegistry) add(c *nodeConn) {
	n.mu.Lock()
	defer n.mu.Unlock()
	n.nodes[c.client.Name] = append(n.nodes[c.client.Name], c)
}

func (n *NodeRegistry) remove(c *nodeConn) {
	n.dropKeys(c)
	n.mu.Lock()
	list := n.nodes[c.client.Name]
	for i, other := range list {
		if other == c {
			list = append(list[:i:i], list[i+1:]...)
			break
		}
	}
	if len(list) == 0 {
		delete(n.nodes, c.client.Name)
	} else {
		n.nodes[c.client.Name] = list
	}
	n.mu.Unlock()
	slog.Info("node: gone", "node", c.client.Name, "instance", c.instance, "nodes", n.Count(c.client.Name)[nodeReady])
}

func (n *NodeRegistry) notify() {
	n.mu.Lock()
	close(n.changed)
	n.changed = make(chan struct{})
	n.mu.Unlock()
}

// pick returns a ready node of the name (round robin), waiting up to the hold time for one.
func (n *NodeRegistry) pick(ctx context.Context, name string) (*nodeConn, error) {
	deadline := time.NewTimer(n.hold)
	defer deadline.Stop()
	for {
		n.mu.Lock()
		list := n.nodes[name]
		var found *nodeConn
		for range len(list) {
			c := list[n.next.Add(1)%uint64(len(list))]
			if c.State() == nodeReady {
				found = c
				break
			}
		}
		changed := n.changed
		n.mu.Unlock()
		if found != nil {
			return found, nil
		}
		select {
		case <-changed:
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-deadline.C:
			return nil, errNoNode
		}
	}
}

// nodeTransport: the RoundTripper of a node route. The timeout covers waiting for the response
// headers (like an upstream route's), the hold for a node comes before it.
type nodeTransport struct {
	registry *NodeRegistry
	name     string
	timeout  time.Duration
}

type nodeTimeoutError struct{}

func (nodeTimeoutError) Error() string   { return "node: timeout awaiting response headers" }
func (nodeTimeoutError) Timeout() bool   { return true }
func (nodeTimeoutError) Temporary() bool { return true }

func (t *nodeTransport) RoundTrip(r *http.Request) (*http.Response, error) {
	for attempt := 0; ; attempt++ {
		c, err := t.registry.pick(r.Context(), t.name)
		if err != nil {
			return nil, err
		}
		ctx, cancel := context.WithCancel(r.Context())
		timer := time.AfterFunc(t.timeout, cancel)
		c.begin()
		resp, err := c.cc.RoundTrip(r.WithContext(ctx))
		inTime := timer.Stop()
		if err != nil {
			cancel()
			c.end()
			if !inTime && r.Context().Err() == nil {
				return nil, nodeTimeoutError{}
			}
			// The node went away between pick and send: once more on another node, when the
			// request can be repeated (no body, a safe method).
			if attempt == 0 && c.State() == nodeClosed && r.Context().Err() == nil && canRetry(r) {
				continue
			}
			return nil, err
		}
		resp.Body = &cancelOnClose{ReadCloser: resp.Body, cancel: cancel, done: c.end}
		return resp, nil
	}
}

func canRetry(r *http.Request) bool {
	return (r.Method == http.MethodGet || r.Method == http.MethodHead || r.Method == http.MethodOptions) &&
		(r.Body == nil || r.Body == http.NoBody)
}

type cancelOnClose struct {
	io.ReadCloser
	cancel context.CancelFunc
	done   func()
	once   sync.Once
}

func (b *cancelOnClose) Close() error {
	err := b.ReadCloser.Close()
	b.once.Do(func() {
		b.cancel()
		b.done()
	})
	return err
}

// tunnel carries an upgrade request (WebSocket) to a node: the client's connection, byte for
// byte, through a CONNECT stream; the node serves it as HTTP/1.1.
func (n *NodeRegistry) tunnel(w http.ResponseWriter, r *http.Request, name string) {
	c, err := n.pick(r.Context(), name)
	if err != nil {
		proxyError(w, r, err)
		return
	}
	bodyReader, bodyWriter := io.Pipe()
	req, _ := http.NewRequestWithContext(r.Context(), http.MethodConnect, "http://"+name+".node", bodyReader)
	req.Header.Set(nodeTunnelHeader, "1")
	c.begin()
	defer c.end()
	resp, err := c.cc.RoundTrip(req)
	if err != nil {
		proxyError(w, r, err)
		return
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		proxyError(w, r, fmt.Errorf("node refused the tunnel: %s", resp.Status))
		return
	}
	client, buffered, err := http.NewResponseController(w).Hijack()
	if err != nil {
		bodyWriter.Close()
		return
	}
	defer client.Close()
	out := r.Clone(context.Background())
	out.RequestURI = ""
	out.Body = http.NoBody
	setForwarded(out.Header, r)
	go func() {
		if err := out.Write(bodyWriter); err != nil {
			bodyWriter.CloseWithError(err)
			return
		}
		io.Copy(bodyWriter, buffered) //nolint:errcheck // the client's frames, buffered ones first
		bodyWriter.Close()
	}()
	io.Copy(client, resp.Body) //nolint:errcheck // the node's 101 and frames
}

func isUpgrade(r *http.Request) bool {
	return r.Header.Get("Upgrade") != "" && strings.Contains(strings.ToLower(r.Header.Get("Connection")), "upgrade")
}

// newNodeProxy: the handler of a `node:` route.
func newNodeProxy(route Route, registry *NodeRegistry) http.Handler {
	proxy := newReverseProxy(route, &nodeTransport{registry: registry, name: route.Node, timeout: route.Timeout})
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if isUpgrade(r) {
			registry.tunnel(w, r, route.Node)
			return
		}
		// HTTP/2 to the node is full duplex (a handler may answer while the body still arrives):
		// so is the client's HTTP/1.1 side, or the server stops reading the body at the first
		// written byte of the answer. Not available on every writer (tests): ignored then.
		_ = http.NewResponseController(w).EnableFullDuplex()
		proxy.ServeHTTP(w, r)
	})
}
