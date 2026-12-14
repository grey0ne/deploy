package main

import (
	"crypto/tls"
	"crypto/x509"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/coder/websocket"
)

const meshToken = "mesh-token-0123456789abcdef0123456789abcdef"

type meshNode struct {
	bus      *Bus
	services *httptest.Server // the services' listener
	mesh     *httptest.Server // the mesh endpoint (TLS)
}

// newMesh starts proxies named a, b, c… connected each to each.
func newMesh(t *testing.T, names ...string) map[string]*meshNode {
	nodes := map[string]*meshNode{}
	roots := x509.NewCertPool()
	for _, name := range names {
		bus := NewBus()
		bus.Update([]*BusClient{busClient(t, "drawr", tokenDrawr, []string{"drawr.*"}, []string{"drawr.*"})})
		node := &meshNode{bus: bus, services: httptest.NewServer(bus), mesh: httptest.NewTLSServer(http.HandlerFunc(bus.Mesh.ServeMesh))}
		roots.AddCert(node.mesh.Certificate())
		nodes[name] = node
	}
	for _, name := range names {
		node := nodes[name]
		config := MeshConfig{Name: name, Domain: name + ".mesh.test", TLS: TLSConfig{ACME: true}, Token: meshToken}
		for _, peer := range names {
			if peer != name {
				config.Peers = append(config.Peers, MeshPeerConfig{Name: peer, Server: nodes[peer].mesh.Listener.Addr().String()})
			}
		}
		mesh, err := validateMesh(config)
		if err != nil {
			t.Fatal(err)
		}
		node.bus.Mesh.tlsConfig = &tls.Config{RootCAs: roots}
		node.bus.Mesh.Update(mesh)
	}
	t.Cleanup(func() {
		for _, node := range nodes {
			node.bus.Close()
			node.services.Close()
			node.mesh.Close()
		}
	})
	// Every pair connected: each proxy has the others as peers.
	deadline := time.Now().Add(5 * time.Second)
	for _, node := range nodes {
		for {
			node.bus.mu.Lock()
			n := len(node.bus.peers)
			node.bus.mu.Unlock()
			if n == len(names)-1 {
				break
			}
			if time.Now().After(deadline) {
				t.Fatalf("mesh not connected: %d peers", n)
			}
			time.Sleep(10 * time.Millisecond)
		}
	}
	return nodes
}

// A message published at any proxy reaches the subscribers of every proxy exactly once.
func TestMeshDeliversOnce(t *testing.T) {
	nodes := newMesh(t, "a", "b", "c")
	subscribers := map[string]*testBusConn{}
	for name, node := range nodes {
		conn, _, err := dialBus(t, node.services, tokenDrawr)
		if err != nil {
			t.Fatal(err)
		}
		if e := conn.call(busFrame{Type: "subscribe", Channel: "drawr.game.x"}); e != "" {
			t.Fatal(e)
		}
		subscribers[name] = conn
	}
	for i, from := range []string{"a", "b", "c"} {
		publisher, _, err := dialBus(t, nodes[from].services, tokenDrawr)
		if err != nil {
			t.Fatal(err)
		}
		data := fmt.Sprint(i)
		if e := publisher.call(busFrame{Type: "publish", Channel: "drawr.game.x", Data: []byte(data)}); e != "" {
			t.Fatal(e)
		}
		for name, conn := range subscribers {
			frame, err := conn.read()
			if err != nil || frame.Channel != "drawr.game.x" || string(frame.Data) != data {
				t.Fatalf("published at %s, at %s: %+v %v", from, name, frame, err)
			}
		}
	}
	for _, conn := range subscribers {
		expectNothing(t, conn)
	}
}

// Only the proxy that sorts first dials; a wrong token or an unknown name is refused.
func TestMeshRefusals(t *testing.T) {
	nodes := newMesh(t, "a", "b")
	url := "wss://" + nodes["b"].mesh.Listener.Addr().String() + MeshPath
	client := nodes["b"].mesh.Client()
	for _, c := range []struct {
		token, name string
		want        int
	}{
		{meshToken + "x", "a", http.StatusUnauthorized},
		{meshToken, "z", http.StatusForbidden},
	} {
		header := http.Header{"Authorization": {"Bearer " + c.token}, meshNameHeader: {c.name}}
		_, resp, err := websocket.Dial(t.Context(), url, &websocket.DialOptions{HTTPClient: client, HTTPHeader: header})
		if err == nil || resp == nil || resp.StatusCode != c.want {
			t.Errorf("%s: %v", c.name, err)
		}
	}
	// a dials b, so b refuses a connection from... b's own dial target? a refuses b.
	urlA := "wss://" + nodes["a"].mesh.Listener.Addr().String() + MeshPath
	header := http.Header{"Authorization": {"Bearer " + meshToken}, meshNameHeader: {"b"}}
	_, resp, err := websocket.Dial(t.Context(), urlA, &websocket.DialOptions{HTTPClient: nodes["a"].mesh.Client(), HTTPHeader: header})
	if err == nil || resp == nil || resp.StatusCode != http.StatusConflict {
		t.Errorf("b dialing a: %v", err)
	}
}

// A link that drops is dialed again; the replaced connection never doubles messages.
func TestMeshReconnects(t *testing.T) {
	nodes := newMesh(t, "a", "b")
	nodes["b"].bus.closePeers() // the link drops (b's side)
	deadline := time.Now().Add(10 * time.Second)
	for {
		nodes["b"].bus.mu.Lock()
		n := len(nodes["b"].bus.peers)
		nodes["b"].bus.mu.Unlock()
		if n == 1 {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("not reconnected")
		}
		time.Sleep(20 * time.Millisecond)
	}
	sub, _, err := dialBus(t, nodes["b"].services, tokenDrawr)
	if err != nil {
		t.Fatal(err)
	}
	if e := sub.call(busFrame{Type: "subscribe", Channel: "drawr.x"}); e != "" {
		t.Fatal(e)
	}
	req, _ := http.NewRequest(http.MethodPost, nodes["a"].services.URL+PublishPath, strings.NewReader(`{"channel":"drawr.x","data":1}`))
	req.Header.Set("Authorization", "Bearer "+tokenDrawr)
	if resp, err := http.DefaultClient.Do(req); err != nil || resp.StatusCode != http.StatusNoContent {
		t.Fatalf("publish: %v %v", resp, err)
	}
	expectMessage(t, sub, "drawr.x", "1")
	expectNothing(t, sub)
}

func TestMeshConfig(t *testing.T) {
	base := "mesh:\n  name: a\n  domain: a.mesh.test\n  tls: {acme: true}\n  token: " + meshToken + "\n  peers:\n    - {name: b, server: b.mesh.test}\n"
	file, err := ParseFile([]byte(base))
	if err != nil || file.Mesh.Peers[0].Server != "b.mesh.test:443" {
		t.Fatalf("%+v %v", file, err)
	}
	for name, config := range map[string]string{
		"short token": strings.Replace(base, meshToken, "short", 1),
		"self peer":   strings.Replace(base, "{name: b,", "{name: a,", 1),
		"bad server":  strings.Replace(base, "server: b.mesh.test", "server: 'b mesh'", 1),
		"no tls":      strings.Replace(base, "  tls: {acme: true}\n", "", 1),
	} {
		if _, err := ParseFile([]byte(config)); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}
}
