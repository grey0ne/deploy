package main

import (
	"encoding/hex"
	"fmt"
	"regexp"
	"sort"
	"strings"
)

// BusConfig: the services of a project that may use the message bus (bus.go). Every client
// owns the channel namespace of its name: it publishes and subscribes only to "<name>" and
// "<name>.…", so a service can never reach the channels of another project.
type BusConfig struct {
	Clients []BusClientConfig `yaml:"clients"`
}

type BusClientConfig struct {
	// Name of the client, usually the project; also its channel namespace.
	Name string `yaml:"name"`
	// SHA-256 of the client's token, hex. The token itself stays with the service (env), so the
	// config directory never holds a secret of the bus.
	TokenSHA256 string `yaml:"token_sha256"`
	// Channels the client may publish to / subscribe to: exact names or "prefix.*" (every
	// channel under prefix), all inside the client's namespace.
	Publish   []string `yaml:"publish"`
	Subscribe []string `yaml:"subscribe"`
	// RemoteNodes: the client's nodes may also connect from outside the server's network, over
	// the public HTTPS listener at https://<a domain of a site routing to node: <name>>/_grey/node
	// (a service on another machine). Off by default: nodes dial the internal listener (-bus).
	RemoteNodes bool `yaml:"remote_nodes"`
}

// BusClient is a validated BusClientConfig.
type BusClient struct {
	Name        string
	TokenHash   [32]byte
	Publish     ChannelPatterns
	Subscribe   ChannelPatterns
	RemoteNodes bool
}

// ChannelPatterns: exact channel names and prefixes ("a.b.*" is the prefix "a.b.").
type ChannelPatterns struct {
	Exact    map[string]bool
	Prefixes []string
}

func (p ChannelPatterns) Allows(channel string) bool {
	if p.Exact[channel] {
		return true
	}
	for _, prefix := range p.Prefixes {
		if strings.HasPrefix(channel, prefix) {
			return true
		}
	}
	return false
}

func (p ChannelPatterns) equal(other ChannelPatterns) bool {
	if len(p.Exact) != len(other.Exact) || len(p.Prefixes) != len(other.Prefixes) {
		return false
	}
	for name := range p.Exact {
		if !other.Exact[name] {
			return false
		}
	}
	for i := range p.Prefixes {
		if p.Prefixes[i] != other.Prefixes[i] {
			return false
		}
	}
	return true
}

// Same: the same token and grants (a connection of the client may stay after a reload).
func (c *BusClient) Same(other *BusClient) bool {
	return c.Name == other.Name && c.TokenHash == other.TokenHash &&
		c.Publish.equal(other.Publish) && c.Subscribe.equal(other.Subscribe)
}

var (
	busNameRE     = regexp.MustCompile(`^[a-z0-9][a-z0-9_-]{0,62}$`)
	channelRE     = regexp.MustCompile(`^[a-z0-9_-]+(\.[a-z0-9_-]+)*$`)
	maxChannelLen = 200
)

// validChannel: dot-separated segments of lowercase letters, digits, "_" and "-".
func validChannel(channel string) bool {
	return len(channel) <= maxChannelLen && channelRE.MatchString(channel)
}

func validateBus(config BusConfig) ([]*BusClient, error) {
	if len(config.Clients) == 0 {
		return nil, fmt.Errorf("no clients")
	}
	names := map[string]bool{}
	hashes := map[[32]byte]string{}
	clients := make([]*BusClient, 0, len(config.Clients))
	for i, clientConfig := range config.Clients {
		client, err := validateBusClient(clientConfig)
		if err != nil {
			return nil, fmt.Errorf("clients[%d]: %w", i, err)
		}
		if names[client.Name] {
			return nil, fmt.Errorf("clients[%d]: client %s is listed twice", i, client.Name)
		}
		if other, ok := hashes[client.TokenHash]; ok {
			return nil, fmt.Errorf("clients[%d]: the token of %s is also the token of %s", i, client.Name, other)
		}
		names[client.Name] = true
		hashes[client.TokenHash] = client.Name
		clients = append(clients, client)
	}
	return clients, nil
}

func validateBusClient(config BusClientConfig) (*BusClient, error) {
	if !busNameRE.MatchString(config.Name) {
		return nil, fmt.Errorf("name %q: lowercase letters, digits, _ and - expected", config.Name)
	}
	client := &BusClient{Name: config.Name, RemoteNodes: config.RemoteNodes}
	raw, err := hex.DecodeString(config.TokenSHA256)
	if err != nil || len(raw) != len(client.TokenHash) {
		return nil, fmt.Errorf("%s: token_sha256 must be 64 hex characters", config.Name)
	}
	copy(client.TokenHash[:], raw)
	if client.Publish, err = channelPatterns(config.Name, config.Publish); err != nil {
		return nil, fmt.Errorf("%s: publish: %w", config.Name, err)
	}
	if client.Subscribe, err = channelPatterns(config.Name, config.Subscribe); err != nil {
		return nil, fmt.Errorf("%s: subscribe: %w", config.Name, err)
	}
	if len(config.Publish) == 0 && len(config.Subscribe) == 0 {
		return nil, fmt.Errorf("%s: no publish or subscribe channels", config.Name)
	}
	return client, nil
}

// channelPatterns validates the patterns of a client: each one inside its namespace (the name
// itself or "<name>.…").
func channelPatterns(namespace string, patterns []string) (ChannelPatterns, error) {
	result := ChannelPatterns{Exact: map[string]bool{}}
	for _, pattern := range patterns {
		channel, wildcard := strings.CutSuffix(pattern, ".*")
		if !validChannel(channel) {
			return result, fmt.Errorf("%q: channel names are dot-separated lowercase segments, optionally ending in .*", pattern)
		}
		if channel != namespace && !strings.HasPrefix(channel, namespace+".") {
			return result, fmt.Errorf("%q is outside the namespace %s (%s or %s.…)", pattern, namespace, namespace, namespace)
		}
		if wildcard {
			result.Prefixes = append(result.Prefixes, channel+".")
		} else {
			result.Exact[channel] = true
		}
	}
	sort.Strings(result.Prefixes)
	return result, nil
}
