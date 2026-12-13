package main

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"log/slog"
	"net/http"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/coder/websocket"
)

// The message bus: services of the projects connect to the proxy over WebSocket on an internal
// listener (-bus, never published: only the containers of the proxy's networks reach it),
// publish messages to channels and subscribe to channels. A client authenticates with its token
// (Authorization: Bearer); the config (bus.clients) says which channels it may publish to and
// subscribe to, always inside its own namespace (bus_config.go).
//
// Delivery is at most once, to the connections subscribed at that moment, never back to the
// publishing connection; nothing is stored. A subscriber that does not keep up is disconnected
// rather than silently losing messages, so a client knows that after every (re)connect it may
// have missed some and resyncs. A reload that changes or removes a client's access closes its
// connections; they reconnect with the new access.
//
// Frames are JSON text messages:
//
//	client: {"type":"subscribe"|"unsubscribe","channel":"…","id":1}
//	        {"type":"publish","channel":"…","data":<JSON>,"id":2}     (id optional: an ack is sent when set)
//	server: {"type":"message","channel":"…","data":<JSON>}
//	        {"type":"ack","id":1}
//	        {"type":"error","id":2,"error":"…"}                       (id 0: a frame without id)
const (
	BusPath = "/bus"
	// Largest data of a message, and of a frame from a client.
	maxBusData  = 64 << 10
	maxBusFrame = maxBusData + 1<<10
	// Messages waiting for a slow subscriber before it is disconnected.
	busSendBuffer        = 256
	maxBusSubscriptions  = 1000
	busWriteTimeout      = 10 * time.Second
	busPingInterval      = 30 * time.Second
	statusSlowConsumer   = websocket.StatusCode(4000)
	statusAccessChanged  = websocket.StatusCode(4001)
	busClientTokenMinLen = 32
)

type Bus struct {
	// Nodes: the services connected on /node with the tokens of the bus clients (nodes.go).
	Nodes *NodeRegistry

	mu      sync.Mutex
	clients map[[32]byte]*BusClient // by token hash
	conns   map[*busConn]struct{}
	subs    map[string]map[*busConn]struct{}
}

type busConn struct {
	client *BusClient
	ws     *websocket.Conn
	send   chan []byte
	subs   map[string]bool // guarded by Bus.mu
	cancel context.CancelFunc
	once   sync.Once
}

type busFrame struct {
	Type    string          `json:"type"`
	ID      int64           `json:"id,omitempty"`
	Channel string          `json:"channel,omitempty"`
	Data    json.RawMessage `json:"data,omitempty"`
	Error   string          `json:"error,omitempty"`
}

func NewBus() *Bus {
	return &Bus{
		Nodes:   NewNodeRegistry(),
		clients: map[[32]byte]*BusClient{},
		conns:   map[*busConn]struct{}{},
		subs:    map[string]map[*busConn]struct{}{},
	}
}

// Update replaces the clients of the config. Connections of a client that is gone or whose
// token or grants changed are closed.
func (b *Bus) Update(clients []*BusClient) {
	byHash := make(map[[32]byte]*BusClient, len(clients))
	for _, client := range clients {
		byHash[client.TokenHash] = client
	}
	b.mu.Lock()
	if listed, before := clientList(byHash), clientList(b.clients); listed != before {
		slog.Info("bus: clients", "count", len(byHash), "clients", listed, "before", before)
	}
	b.clients = byHash
	var stale []*busConn
	for conn := range b.conns {
		if current, ok := byHash[conn.client.TokenHash]; !ok || !current.Same(conn.client) {
			stale = append(stale, conn)
		}
	}
	b.mu.Unlock()
	for _, conn := range stale {
		slog.Info("bus: access changed, closing", "client", conn.client.Name)
		conn.close(statusAccessChanged, "access changed")
	}
	b.Nodes.Update(byHash)
}

// Close disconnects every client (the proxy stops).
func (b *Bus) Close() {
	b.mu.Lock()
	conns := make([]*busConn, 0, len(b.conns))
	for conn := range b.conns {
		conns = append(conns, conn)
	}
	b.mu.Unlock()
	for _, conn := range conns {
		conn.close(websocket.StatusGoingAway, "proxy stopping")
	}
	b.Nodes.Close()
}

// clientList: "name:hash-prefix" of every client, sorted, for the logs (b.mu held or not shared).
func clientList(clients map[[32]byte]*BusClient) string {
	names := make([]string, 0, len(clients))
	for hash, client := range clients {
		names = append(names, client.Name+":"+hashPrefix(hash))
	}
	sort.Strings(names)
	return strings.Join(names, " ")
}

// hashPrefix: the first 8 hex digits of a token's SHA-256, enough to tell tokens apart in the
// logs, nothing about the token itself.
func hashPrefix(hash [32]byte) string { return hex.EncodeToString(hash[:4]) }

// authenticate: the client of the request's token, or nil and why (for the log; never the token).
func (b *Bus) authenticate(r *http.Request) (*BusClient, []any) {
	header := r.Header.Get("Authorization")
	token, ok := strings.CutPrefix(header, "Bearer ")
	switch {
	case header == "":
		return nil, []any{"reason", "no Authorization header"}
	case !ok:
		return nil, []any{"reason", "Authorization is not a Bearer token"}
	case len(token) < busClientTokenMinLen:
		return nil, []any{"reason", "token too short", "length", len(token)}
	}
	// Looked up by the hash of the token: comparing hashes leaks nothing about the token.
	hash := sha256.Sum256([]byte(token))
	b.mu.Lock()
	defer b.mu.Unlock()
	if client := b.clients[hash]; client != nil {
		return client, nil
	}
	return nil, []any{"reason", "unknown token", "token_sha256", hashPrefix(hash), "length", len(token),
		"known", clientList(b.clients)}
}

func (b *Bus) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if r.URL.Path != BusPath && r.URL.Path != NodePath {
		http.NotFound(w, r)
		return
	}
	client, why := b.authenticate(r)
	if client == nil {
		slog.Warn("bus: rejected connection", append([]any{"remote", r.RemoteAddr}, why...)...)
		http.Error(w, "unknown bus token", http.StatusUnauthorized)
		return
	}
	if r.URL.Path == NodePath {
		b.Nodes.Accept(w, r, client)
		return
	}
	// Services, not browsers: no Origin is sent, and one that is sent is not trusted for anything.
	ws, err := websocket.Accept(w, r, &websocket.AcceptOptions{InsecureSkipVerify: true})
	if err != nil {
		slog.Warn("bus: websocket", "client", client.Name, "error", err)
		return
	}
	ws.SetReadLimit(maxBusFrame)
	ctx, cancel := context.WithCancel(context.Background())
	conn := &busConn{client: client, ws: ws, send: make(chan []byte, busSendBuffer), subs: map[string]bool{}, cancel: cancel}
	b.mu.Lock()
	b.conns[conn] = struct{}{}
	b.mu.Unlock()
	slog.Info("bus: connected", "client", client.Name, "token_sha256", hashPrefix(client.TokenHash), "remote", r.RemoteAddr)

	go conn.writeLoop(ctx)
	go conn.pingLoop(ctx)
	err = b.readLoop(ctx, conn)
	b.remove(conn)
	conn.close(websocket.StatusNormalClosure, "")
	status := websocket.CloseStatus(err)
	if status == -1 && ctx.Err() == nil && !errors.Is(err, context.Canceled) {
		slog.Info("bus: disconnected", "client", client.Name, "error", err)
	} else {
		slog.Info("bus: disconnected", "client", client.Name, "status", status)
	}
}

func (b *Bus) readLoop(ctx context.Context, conn *busConn) error {
	for {
		kind, data, err := conn.ws.Read(ctx)
		if err != nil {
			return err
		}
		var frame busFrame
		if kind != websocket.MessageText || json.Unmarshal(data, &frame) != nil {
			conn.reply(busFrame{Type: "error", Error: "a JSON text frame expected"})
			continue
		}
		if errText := b.handle(conn, frame); errText != "" {
			slog.Warn("bus: refused", "client", conn.client.Name, "type", frame.Type, "channel", frame.Channel, "error", errText)
			conn.reply(busFrame{Type: "error", ID: frame.ID, Error: errText})
		} else if frame.ID != 0 {
			conn.reply(busFrame{Type: "ack", ID: frame.ID})
		}
	}
}

// handle applies one frame of a client; the error text goes back to it.
func (b *Bus) handle(conn *busConn, frame busFrame) string {
	if !validChannel(frame.Channel) {
		return "invalid channel name"
	}
	client := conn.client
	switch frame.Type {
	case "subscribe":
		if !client.Subscribe.Allows(frame.Channel) {
			return "not allowed to subscribe to " + frame.Channel
		}
		b.mu.Lock()
		defer b.mu.Unlock()
		if !conn.subs[frame.Channel] && len(conn.subs) >= maxBusSubscriptions {
			return "too many subscriptions"
		}
		conn.subs[frame.Channel] = true
		if b.subs[frame.Channel] == nil {
			b.subs[frame.Channel] = map[*busConn]struct{}{}
		}
		b.subs[frame.Channel][conn] = struct{}{}
	case "unsubscribe":
		b.mu.Lock()
		defer b.mu.Unlock()
		b.unsubscribe(conn, frame.Channel)
	case "publish":
		if !client.Publish.Allows(frame.Channel) {
			return "not allowed to publish to " + frame.Channel
		}
		if len(frame.Data) == 0 {
			return "data missing"
		}
		if len(frame.Data) > maxBusData {
			return "data too large"
		}
		b.publish(conn, frame.Channel, frame.Data)
	default:
		return "unknown type " + frame.Type
	}
	return ""
}

// publish sends the message to every subscriber of the channel but the publisher. A subscriber
// whose buffer is full is disconnected.
func (b *Bus) publish(from *busConn, channel string, data json.RawMessage) {
	message, _ := json.Marshal(busFrame{Type: "message", Channel: channel, Data: data})
	var slow []*busConn
	b.mu.Lock()
	for conn := range b.subs[channel] {
		if conn == from {
			continue
		}
		select {
		case conn.send <- message:
		default:
			slow = append(slow, conn)
		}
	}
	b.mu.Unlock()
	for _, conn := range slow {
		slog.Warn("bus: slow subscriber, closing", "client", conn.client.Name, "channel", channel)
		conn.close(statusSlowConsumer, "slow consumer")
	}
}

// unsubscribe: b.mu held.
func (b *Bus) unsubscribe(conn *busConn, channel string) {
	delete(conn.subs, channel)
	if subscribers := b.subs[channel]; subscribers != nil {
		delete(subscribers, conn)
		if len(subscribers) == 0 {
			delete(b.subs, channel)
		}
	}
}

func (b *Bus) remove(conn *busConn) {
	b.mu.Lock()
	defer b.mu.Unlock()
	for channel := range conn.subs {
		b.unsubscribe(conn, channel)
	}
	delete(b.conns, conn)
}

// reply queues a frame for the client; a client that does not read its replies is slow too.
func (c *busConn) reply(frame busFrame) {
	data, _ := json.Marshal(frame)
	select {
	case c.send <- data:
	default:
		c.close(statusSlowConsumer, "slow consumer")
	}
}

func (c *busConn) writeLoop(ctx context.Context) {
	for {
		select {
		case <-ctx.Done():
			return
		case data := <-c.send:
			writeCtx, cancel := context.WithTimeout(ctx, busWriteTimeout)
			err := c.ws.Write(writeCtx, websocket.MessageText, data)
			cancel()
			if err != nil {
				c.close(websocket.StatusInternalError, "write failed")
				return
			}
		}
	}
}

func (c *busConn) pingLoop(ctx context.Context) {
	ticker := time.NewTicker(busPingInterval)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			pingCtx, cancel := context.WithTimeout(ctx, busWriteTimeout)
			err := c.ws.Ping(pingCtx)
			cancel()
			if err != nil {
				c.close(websocket.StatusPolicyViolation, "no pong")
				return
			}
		}
	}
}

// close ends the connection once, from any goroutine; the close handshake runs in the
// background so a caller holding no lock is never blocked by the peer.
func (c *busConn) close(status websocket.StatusCode, reason string) {
	c.once.Do(func() {
		go func() {
			c.ws.Close(status, reason) //nolint:errcheck
			c.cancel()
		}()
	})
}
