package main

import (
	"errors"
	"fmt"
	"slices"
)

// PortConfig: a TCP port of the proxy whose connections go to the nodes of a bus client of the
// same file (ports.go): raw, with TLS terminated by the proxy, or as SMTP with STARTTLS
// terminated by the proxy (smtp.go). The proxy container must publish the port.
type PortConfig struct {
	Port int `yaml:"port"`
	// Node: the bus client whose nodes serve the port (they listen with go_utils nodex.Listen).
	Node string `yaml:"node"`
	// Target: the port the node listens on (nodex.Listen); default Port.
	Target int `yaml:"target"`
	// Protocol: "tcp" (default; the bytes as they come, after TLS with tls) or "smtp" (the proxy
	// greets, offers STARTTLS and terminates it; requires tls).
	Protocol string `yaml:"protocol"`
	// TLS: the certificate of Domain, a site domain of this file (its acme or files). With tcp
	// the proxy terminates TLS from the first byte (IMAPS 993, submissions 465).
	TLS *PortTLSConfig `yaml:"tls"`
}

type PortTLSConfig struct {
	Domain string `yaml:"domain"`
}

// Port is a validated PortConfig.
type Port struct {
	Port     int
	Node     string
	Target   int
	Protocol string
	// TLSDomain: the site whose certificate the port serves; empty: no TLS by the proxy.
	TLSDomain string
}

const (
	portTCP  = "tcp"
	portSMTP = "smtp"
)

// reservedPorts: the proxy's own listeners (http, https, the bus, the metrics).
var reservedPorts = []int{80, 443, 7070, 9090}

func validatePort(config PortConfig, domains map[string]bool) (Port, error) {
	port := Port{Port: config.Port, Node: config.Node, Target: config.Target, Protocol: config.Protocol}
	if port.Port < 1 || port.Port > 65535 {
		return port, fmt.Errorf("port %d: 1–65535 expected", config.Port)
	}
	if slices.Contains(reservedPorts, port.Port) {
		return port, fmt.Errorf("port %d belongs to the proxy itself", port.Port)
	}
	if port.Target == 0 {
		port.Target = port.Port
	}
	if port.Target < 1 || port.Target > 65535 {
		return port, fmt.Errorf("target %d: 1–65535 expected", config.Target)
	}
	if !busNameRE.MatchString(port.Node) {
		return port, fmt.Errorf("node %q: the name of a bus client of this file", config.Node)
	}
	if port.Protocol == "" {
		port.Protocol = portTCP
	}
	if port.Protocol != portTCP && port.Protocol != portSMTP {
		return port, fmt.Errorf("protocol %q: tcp or smtp", config.Protocol)
	}
	if config.TLS != nil {
		port.TLSDomain = normalizeHost(config.TLS.Domain)
		if !domains[port.TLSDomain] {
			return port, fmt.Errorf("tls.domain %q: a site domain of this file (its certificate is served)", config.TLS.Domain)
		}
	}
	if port.Protocol == portSMTP && port.TLSDomain == "" {
		return port, errors.New("protocol smtp needs tls.domain: the proxy offers STARTTLS with its certificate")
	}
	return port, nil
}
