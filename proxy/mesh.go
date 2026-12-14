package main

import (
	"context"
	"crypto/sha256"
	"crypto/subtle"
	"crypto/tls"
	"errors"
	"fmt"
	"log/slog"
	"net"
	"net/http"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/coder/websocket"
)

// The mesh: several proxies (one per server) share the message bus. Each pair of proxies keeps
// one WebSocket connection, opened by the one whose name sorts first to the other's mesh domain
// (https://<domain>/mesh, the shared token, X-Mesh-Name: its name). Every message published at a
// proxy — by a service of its own, over HTTP — goes to its local subscribers and to every peer;
// a message from a peer goes to the local subscribers only and is never sent on. In a full mesh
// each proxy so gets each message exactly once: no loops, no duplicates. While a link is down its
// messages are lost (the bus delivers at most once; clients resync after a reconnect).
//
// One file of the directory (written by hand on each server, like the tunnel):
//
//	mesh:
//	  name: ams1                      # this proxy
//	  domain: ams1.mesh.example.com   # where the peers reach it (DNS to this server)
//	  tls: {acme: true}
//	  token: <shared by the proxies of the mesh, at least 32 characters>
//	  peers:
//	    - {name: ams2, server: ams2.mesh.example.com}   # host[:port], 443 by default
const (
	MeshPath            = "/mesh"
	meshNameHeader      = "X-Mesh-Name"
	meshMaxRetryBackoff = time.Minute
)

type MeshConfig struct {
	Name   string           `yaml:"name"`
	Domain string           `yaml:"domain"`
	TLS    TLSConfig        `yaml:"tls"`
	Token  string           `yaml:"token"`
	Peers  []MeshPeerConfig `yaml:"peers"`
}

type MeshPeerConfig struct {
	Name   string `yaml:"name"`
	Server string `yaml:"server"`
}

// Mesh is a validated MeshConfig.
type Mesh struct {
	Name      string
	Domain    string
	TLS       TLSConfig
	Token     string
	tokenHash [32]byte
	Peers     []MeshPeer
}

type MeshPeer struct {
	Name   string
	Server string // host:port
}

func validateMesh(config MeshConfig) (*Mesh, error) {
	if !busNameRE.MatchString(config.Name) {
		return nil, fmt.Errorf("name %q: lowercase letters, digits, _ and - expected", config.Name)
	}
	domain, err := validateDomain(config.Domain)
	if err != nil {
		return nil, fmt.Errorf("domain: %w", err)
	}
	if config.TLS.ACME == (config.TLS.Cert != "" || config.TLS.Key != "") {
		return nil, errors.New("tls: set either acme: true or cert and key")
	}
	if !config.TLS.ACME && (config.TLS.Cert == "" || config.TLS.Key == "") {
		return nil, errors.New("tls: both cert and key are required")
	}
	if len(config.Token) < minTunnelTokenLength {
		return nil, fmt.Errorf("token: at least %d characters are required", minTunnelTokenLength)
	}
	mesh := &Mesh{Name: config.Name, Domain: domain, TLS: config.TLS, Token: config.Token, tokenHash: sha256.Sum256([]byte(config.Token))}
	names := map[string]bool{config.Name: true}
	for i, peerConfig := range config.Peers {
		if !busNameRE.MatchString(peerConfig.Name) {
			return nil, fmt.Errorf("peers[%d]: name %q: lowercase letters, digits, _ and - expected", i, peerConfig.Name)
		}
		if names[peerConfig.Name] {
			return nil, fmt.Errorf("peers[%d]: name %s is this proxy's or listed twice", i, peerConfig.Name)
		}
		names[peerConfig.Name] = true
		server, err := hostPort(peerConfig.Server)
		if err != nil {
			return nil, fmt.Errorf("peers[%d]: server: %w", i, err)
		}
		mesh.Peers = append(mesh.Peers, MeshPeer{Name: peerConfig.Name, Server: server})
	}
	return mesh, nil
}

// hostPort: "host" or "host:port" → "host:port" (443 by default).
func hostPort(value string) (string, error) {
	host, port, err := net.SplitHostPort(value)
	if err != nil {
		host, port = value, "443"
	}
	if _, derr := validateDomain(host); derr != nil && net.ParseIP(host) == nil {
		return "", fmt.Errorf("invalid host %q", value)
	}
	if n, perr := strconv.Atoi(port); perr != nil || n < 1 || n > 65535 {
		return "", fmt.Errorf("invalid port in %q", value)
	}
	return net.JoinHostPort(host, port), nil
}

// signature: what the mesh's connections depend on.
func (m *Mesh) signature() string {
	if m == nil {
		return ""
	}
	parts := []string{m.Name, m.Domain, string(m.tokenHash[:])}
	for _, peer := range m.Peers {
		parts = append(parts, peer.Name+"@"+peer.Server)
	}
	return strings.Join(parts, "|")
}

// dials: whether this proxy opens the connection to the peer (the name that sorts first does).
func (m *Mesh) dials(peer string) bool { return m.Name < peer }

// meshPeer: the other proxy of a bus connection.
type meshPeer struct{ name string }

// MeshRunner keeps the connections of the current mesh config.
type MeshRunner struct {
	bus *Bus
	// tlsConfig: of the dialed connections (tests replace it).
	tlsConfig *tls.Config

	mu        sync.Mutex
	mesh      *Mesh
	signature string
	cancel    context.CancelFunc
	wg        sync.WaitGroup
}

func newMeshRunner(bus *Bus) *MeshRunner {
	return &MeshRunner{bus: bus, tlsConfig: &tls.Config{MinVersion: tls.VersionTLS12}}
}

// Update applies the mesh config of a reload (nil: none). A changed config closes the
// connections of the old one and connects again.
func (m *MeshRunner) Update(mesh *Mesh) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if mesh.signature() == m.signature {
		return
	}
	m.stopLocked()
	m.mesh, m.signature = mesh, mesh.signature()
	if mesh == nil {
		return
	}
	slog.Info("mesh", "name", mesh.Name, "domain", mesh.Domain, "peers", len(mesh.Peers))
	ctx, cancel := context.WithCancel(context.Background())
	m.cancel = cancel
	for _, peer := range mesh.Peers {
		if mesh.dials(peer.Name) {
			m.wg.Go(func() { m.dialLoop(ctx, mesh, peer) })
		}
	}
}

// Close stops the dialers and closes the peers' connections (the proxy stops).
func (m *MeshRunner) Close() {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.stopLocked()
	m.mesh, m.signature = nil, ""
}

// stopLocked: m.mu held.
func (m *MeshRunner) stopLocked() {
	if m.cancel != nil {
		m.cancel()
		m.cancel = nil
	}
	m.bus.closePeers()
	m.wg.Wait()
}

// current: the mesh config, nil when there is none.
func (m *MeshRunner) current() *Mesh {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.mesh
}

// dialLoop keeps the connection to a peer this proxy dials, reconnecting with a growing pause.
func (m *MeshRunner) dialLoop(ctx context.Context, mesh *Mesh, peer MeshPeer) {
	backoff := time.Second
	for ctx.Err() == nil {
		started := time.Now()
		err := m.dial(ctx, mesh, peer)
		if ctx.Err() != nil {
			return
		}
		if time.Since(started) > time.Minute {
			backoff = time.Second // it was up for a while: a fresh failure
		}
		slog.Warn("mesh: peer not connected", "peer", peer.Name, "server", peer.Server, "error", err, "retry_in", backoff)
		select {
		case <-ctx.Done():
			return
		case <-time.After(backoff):
		}
		backoff = min(backoff*2, meshMaxRetryBackoff)
	}
}

// dial connects to the peer and serves the connection until it ends.
func (m *MeshRunner) dial(ctx context.Context, mesh *Mesh, peer MeshPeer) error {
	dialCtx, cancel := context.WithTimeout(ctx, 15*time.Second)
	defer cancel()
	header := http.Header{}
	header.Set("Authorization", "Bearer "+mesh.Token)
	header.Set(meshNameHeader, mesh.Name)
	host, _, _ := net.SplitHostPort(peer.Server)
	tlsConfig := m.tlsConfig.Clone()
	if tlsConfig.ServerName == "" {
		tlsConfig.ServerName = host
	}
	client := &http.Client{Transport: &http.Transport{TLSClientConfig: tlsConfig, ForceAttemptHTTP2: false}}
	ws, resp, err := websocket.Dial(dialCtx, "wss://"+peer.Server+MeshPath, &websocket.DialOptions{HTTPHeader: header, HTTPClient: client})
	if err != nil {
		if resp != nil {
			return fmt.Errorf("%w (status %d)", err, resp.StatusCode)
		}
		return err
	}
	ws.SetReadLimit(maxBusFrame)
	m.bus.serveConn(nil, wsWire{ws}, peer.Server, "mesh", nil, &meshPeer{name: peer.Name})
	return errors.New("connection closed")
}

// ServeMesh accepts a peer's connection on the mesh domain.
func (m *MeshRunner) ServeMesh(w http.ResponseWriter, r *http.Request) {
	mesh := m.current()
	if mesh == nil || r.URL.Path != MeshPath {
		http.NotFound(w, r)
		return
	}
	token, _ := strings.CutPrefix(r.Header.Get("Authorization"), "Bearer ")
	hash := sha256.Sum256([]byte(token))
	name := r.Header.Get(meshNameHeader)
	known := false
	for _, peer := range mesh.Peers {
		known = known || peer.Name == name
	}
	switch {
	case subtle.ConstantTimeCompare(hash[:], mesh.tokenHash[:]) != 1:
		slog.Warn("mesh: rejected peer", "remote", r.RemoteAddr, "reason", "wrong token", "name", name)
		http.Error(w, "unknown token", http.StatusUnauthorized)
		return
	case !known:
		slog.Warn("mesh: rejected peer", "remote", r.RemoteAddr, "reason", "not a peer", "name", name)
		http.Error(w, "not a peer of this proxy", http.StatusForbidden)
		return
	case mesh.dials(name):
		// This proxy dials that peer: a second connection of the pair would duplicate messages.
		slog.Warn("mesh: rejected peer", "remote", r.RemoteAddr, "reason", "this proxy dials it", "name", name)
		http.Error(w, "this proxy connects to you", http.StatusConflict)
		return
	}
	ws, err := websocket.Accept(w, r, &websocket.AcceptOptions{InsecureSkipVerify: true})
	if err != nil {
		slog.Warn("mesh: websocket", "peer", name, "error", err)
		return
	}
	ws.SetReadLimit(maxBusFrame)
	m.bus.serveConn(nil, wsWire{ws}, r.RemoteAddr, "mesh", nil, &meshPeer{name: name})
}

// addPeer registers the connection of a peer, closing an earlier one: one connection per peer,
// so a message is forwarded once. b.mu held.
func (b *Bus) addPeer(conn *busConn) {
	if old := b.peers[conn.peer.name]; old != nil {
		old.close(statusAccessChanged, "replaced by a new connection")
	}
	b.peers[conn.peer.name] = conn
}

// closePeers closes every peer connection (the mesh config changed or the proxy stops).
func (b *Bus) closePeers() {
	b.mu.Lock()
	var peers []*busConn
	for conn := range b.conns {
		if conn.peer != nil {
			peers = append(peers, conn)
		}
	}
	b.peers = map[string]*busConn{}
	b.mu.Unlock()
	for _, conn := range peers {
		conn.close(websocket.StatusGoingAway, "mesh changed")
	}
}

// handlePeer applies a frame of a peer: a publish made there, delivered here only.
func (b *Bus) handlePeer(conn *busConn, frame busFrame) string {
	switch {
	case frame.Type != "publish":
		return "unknown type " + frame.Type
	case !validChannel(frame.Channel):
		return "invalid channel name"
	case len(frame.Data) == 0 || len(frame.Data) > maxBusData:
		return "data missing or too large"
	}
	b.publish(conn, frame.Channel, frame.Data)
	return ""
}
