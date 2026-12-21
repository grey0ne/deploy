package main

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"net/http/httputil"
	"strings"
	"time"
)

// Keys: a node names on its control stream what it holds ("key <k>", "unkey <k>"), e.g. the
// connection of a client of its own (agentplatform.node.42 for the instance one of the agent
// platform's machines is connected to). Another node of the same bus client reaches the holder
// through the internal listener (-bus): any method on NodeForwardPrefix + <path>, its bus token,
// X-Node-Key: <k> — the proxy sends the request over the connection that announced the key, with
// the path after the prefix (NODES.md, "Keys and forwarding").
//
// Keys belong to a bus client: a node never sees another client's keys. The last announcement
// wins (a holder that moved to another instance before the old one noticed); "unkey" and the end
// of a connection remove only the keys the connection still holds; a draining node's keys are
// removed at once, so requests wait for the next holder instead of going to a node that leaves.
// Every instance connects to every proxy (go_utils nodex with several NODE_URLS), so each proxy
// knows every key itself: keys are never passed between the proxies of the mesh.
const (
	NodeForwardPrefix = "/_node/forward/"
	nodeKeyHeader     = "X-Node-Key"
	// nodeForwardErrorHeader: "no-key" on the proxy's 503 when no node holds the key within the
	// hold time, so the caller tells it from a 503 of the holder itself.
	nodeForwardErrorHeader = "X-Node-Forward-Error"
	// maxNodeKeys: the keys one connection may hold (a misbehaving node cannot fill the memory).
	maxNodeKeys = 100_000
)

var errNoKey = errors.New("no node holds the key")

// announceKey: the control line "key <k>" of c.
func (n *NodeRegistry) announceKey(c *nodeConn, key string) {
	if !validChannel(key) {
		slog.Warn("node: invalid key", "node", c.client.Name, "instance", c.instance, "key", key)
		return
	}
	n.mu.Lock()
	if s := c.State(); s == nodeDraining || s == nodeClosed {
		n.mu.Unlock()
		return
	}
	if _, held := c.keys[key]; !held && len(c.keys) >= maxNodeKeys {
		n.mu.Unlock()
		slog.Warn("node: too many keys", "node", c.client.Name, "instance", c.instance, "limit", maxNodeKeys)
		return
	}
	holders := n.keys[c.client.Name]
	if holders == nil {
		holders = map[string]*nodeConn{}
		n.keys[c.client.Name] = holders
	}
	if previous := holders[key]; previous != nil && previous != c {
		delete(previous.keys, key)
	}
	holders[key] = c
	c.keys[key] = struct{}{}
	n.mu.Unlock()
	n.notify()
}

// withdrawKey: the control line "unkey <k>" of c; another connection's announcement stays.
func (n *NodeRegistry) withdrawKey(c *nodeConn, key string) {
	n.mu.Lock()
	defer n.mu.Unlock()
	n.dropKeyLocked(c, key)
}

// dropKeys removes every key c holds (it drains or is gone).
func (n *NodeRegistry) dropKeys(c *nodeConn) {
	n.mu.Lock()
	defer n.mu.Unlock()
	for key := range c.keys {
		n.dropKeyLocked(c, key)
	}
}

func (n *NodeRegistry) dropKeyLocked(c *nodeConn, key string) {
	delete(c.keys, key)
	holders := n.keys[c.client.Name]
	if holders[key] == c {
		delete(holders, key)
		if len(holders) == 0 {
			delete(n.keys, c.client.Name)
		}
	}
}

// KeyHolder: the instance holding a key of a client, "" when none (for logs and tests).
func (n *NodeRegistry) KeyHolder(name, key string) string {
	n.mu.Lock()
	defer n.mu.Unlock()
	if c := n.keys[name][key]; c != nil {
		return c.instance
	}
	return ""
}

// pickKey returns the ready node holding the key, waiting up to the hold time for one.
func (n *NodeRegistry) pickKey(ctx context.Context, name, key string) (*nodeConn, error) {
	deadline := time.NewTimer(n.hold)
	defer deadline.Stop()
	for {
		n.mu.Lock()
		c := n.keys[name][key]
		changed := n.changed
		n.mu.Unlock()
		if c != nil && c.State() == nodeReady {
			return c, nil
		}
		select {
		case <-changed:
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-deadline.C:
			return nil, errNoKey
		}
	}
}

// keyTransport: the RoundTripper of a forwarded request, to the holder of its key.
type keyTransport struct {
	registry *NodeRegistry
	name     string
	key      string
}

func (t *keyTransport) RoundTrip(r *http.Request) (*http.Response, error) {
	for attempt := 0; ; attempt++ {
		c, err := t.registry.pickKey(r.Context(), t.name, t.key)
		if err != nil {
			return nil, err
		}
		ctx, cancel := context.WithCancel(r.Context())
		c.begin()
		resp, err := c.cc.RoundTrip(r.WithContext(ctx))
		if err != nil {
			cancel()
			c.end()
			// The holder went away between pick and send: once more (the key's next holder),
			// when the request can be repeated.
			if attempt == 0 && c.State() == nodeClosed && r.Context().Err() == nil && canRetry(r) {
				continue
			}
			return nil, err
		}
		resp.Body = &cancelOnClose{ReadCloser: resp.Body, cancel: cancel, done: c.end}
		return resp, nil
	}
}

// forward serves NodeForwardPrefix on the internal listener for an authenticated client. No
// timeout of its own: the caller is a service of the client and ends the request itself (a
// stream may last long); the hold for a holder comes first.
func (n *NodeRegistry) forward(w http.ResponseWriter, r *http.Request, client *BusClient) {
	key := r.Header.Get(nodeKeyHeader)
	switch {
	case !validChannel(key):
		http.Error(w, nodeKeyHeader+": a key (dot-separated [a-z0-9_-] segments) expected", http.StatusBadRequest)
		return
	case isUpgrade(r):
		http.Error(w, "upgrades are not forwarded", http.StatusBadRequest)
		return
	}
	path := "/" + strings.TrimPrefix(r.URL.Path, NodeForwardPrefix)
	proxy := &httputil.ReverseProxy{
		Rewrite: func(pr *httputil.ProxyRequest) {
			pr.Out.URL.Scheme = "http"
			pr.Out.URL.Host = client.Name + ".node"
			pr.Out.URL.Path = path
			pr.Out.URL.RawPath = ""
			pr.Out.Host = pr.Out.URL.Host
			pr.Out.Header.Del("Authorization") // the client's bus token stays with the proxy
		},
		Transport: &keyTransport{registry: n, name: client.Name, key: key},
		ModifyResponse: func(resp *http.Response) error {
			observeForward(client.Name, resp.StatusCode)
			return nil
		},
		ErrorHandler: func(w http.ResponseWriter, r *http.Request, err error) {
			status := http.StatusBadGateway
			switch {
			case errors.Is(err, errNoKey):
				status = http.StatusServiceUnavailable
				w.Header().Set(nodeForwardErrorHeader, "no-key")
			case errors.Is(err, context.Canceled):
				status = 499
			}
			observeForward(client.Name, status)
			if status == 499 {
				return
			}
			slog.Warn("node: forward", "node", client.Name, "key", key, "status", status, "error", err)
			http.Error(w, fmt.Sprintf("forward to %s: %v", key, err), status)
		},
		ErrorLog: slog.NewLogLogger(slog.Default().Handler(), slog.LevelWarn),
	}
	_ = http.NewResponseController(w).EnableFullDuplex() // as newNodeProxy: answer while the body arrives
	proxy.ServeHTTP(w, r)
}
