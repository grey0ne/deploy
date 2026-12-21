package main

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/pem"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/VictoriaMetrics/metrics"
	"golang.org/x/crypto/acme/autocert"
)

// The proxy's own metrics, served in the Prometheus text format on the -metrics listener (never
// published: the metrics service scrapes it over the proxy's network). Labels are bounded: a host
// is a domain of the config (or of a connected tunnel), any other Host header is "unknown".
//
//	proxy_requests_total{listener, host, status}       every request that reached a handler
//	proxy_request_duration_seconds{listener, host}     its time (not upgrades: WebSockets live long)
//	proxy_upstream_errors_total{host, status}          the backend failed: 502, 503 (no node), 504, 413, 499 (client gone)
//	proxy_connections_closed_total{listener, result}   served (≥1 request), tls_failed, bad_request (bytes but no
//	                                                   valid request: answered 400/431 by net/http), empty (no data)
//	proxy_open_connections{listener}                   open now (upgraded ones leave the count)
//	proxy_tls_handshake_errors_total{reason}           unknown_sni, no_sni, not_tls, protocol, certificate, eof, timeout, other
//	proxy_certificate_expiry_timestamp_seconds{domain, source}   NotAfter; 0: no certificate yet
//	proxy_config_rejected_files, proxy_config_domains, proxy_version_info{version}
var proxyMetrics = metrics.NewSet()

const (
	listenerHTTP  = "http"
	listenerHTTPS = "https"
	// listenerTunnel: the dev side of the tunnel, requests of the public domains served locally.
	listenerTunnel = "tunnel"
)

func init() { resetMetrics() }

// resetMetrics starts the metrics afresh (a test counts from zero).
func resetMetrics() {
	proxyMetrics = metrics.NewSet()
	proxyMetrics.GetOrCreateCounter(fmt.Sprintf(`proxy_version_info{version=%q}`, version)).Set(1)
}

// hostLabel: the host of a request as a label value.
func (p *Proxy) hostLabel(host string) string {
	if p.knownHost(host) {
		return host
	}
	return "unknown"
}

func observeRequest(listener, host string, status int, duration time.Duration) {
	proxyMetrics.GetOrCreateCounter(fmt.Sprintf(`proxy_requests_total{listener=%q,host=%q,status="%d"}`, listener, host, status)).Inc()
	if status != http.StatusSwitchingProtocols {
		proxyMetrics.GetOrCreateHistogram(fmt.Sprintf(`proxy_request_duration_seconds{listener=%q,host=%q}`, listener, host)).Update(duration.Seconds())
	}
}

// observeForward: a request forwarded to the holder of a key (node_keys.go), by its status
// (503 also when no node held the key, 499 when the caller went away).
func observeForward(node string, status int) {
	proxyMetrics.GetOrCreateCounter(fmt.Sprintf(`proxy_node_forwards_total{node=%q,status="%d"}`, node, status)).Inc()
}

func observeUpstreamError(host string, status int) {
	proxyMetrics.GetOrCreateCounter(fmt.Sprintf(`proxy_upstream_errors_total{host=%q,status="%d"}`, host, status)).Inc()
}

// connTracker counts the connections of a listener and how each ended: ConnContext and ConnState
// of its http.Server; the handlers mark the requests of a connection (countRequest).
type connTracker struct {
	listener string
	open     atomic.Int64
	conns    sync.Map // net.Conn -> *connInfo
}

type connInfo struct {
	requests atomic.Int64
	// active: net/http read bytes of a request (StateActive), valid or not.
	active atomic.Bool
}

type connInfoKey struct{}

func newConnTracker(listener string) *connTracker {
	t := &connTracker{listener: listener}
	proxyMetrics.NewGauge(fmt.Sprintf(`proxy_open_connections{listener=%q}`, listener), func() float64 { return float64(t.open.Load()) })
	return t
}

// Track sets the tracker's hooks on the server.
func (t *connTracker) Track(srv *http.Server) {
	srv.ConnContext = t.connContext
	srv.ConnState = t.connState
}

func (t *connTracker) connContext(ctx context.Context, c net.Conn) context.Context {
	info := &connInfo{}
	t.conns.Store(c, info)
	return context.WithValue(ctx, connInfoKey{}, info)
}

// countRequest marks a request of the connection (HTTP/2 streams share it).
func countRequest(r *http.Request) {
	if info, ok := r.Context().Value(connInfoKey{}).(*connInfo); ok {
		info.requests.Add(1)
	}
}

func (t *connTracker) connState(c net.Conn, state http.ConnState) {
	switch state {
	case http.StateNew:
		t.open.Add(1)
	case http.StateActive:
		if v, ok := t.conns.Load(c); ok {
			v.(*connInfo).active.Store(true)
		}
	case http.StateHijacked, http.StateClosed:
		t.open.Add(-1)
		v, ok := t.conns.LoadAndDelete(c)
		if !ok {
			return
		}
		info := v.(*connInfo)
		result := "served"
		switch {
		case info.requests.Load() > 0 || state == http.StateHijacked:
		case tlsFailed(c):
			result = "tls_failed"
		case info.active.Load():
			result = "bad_request"
		default:
			result = "empty"
		}
		proxyMetrics.GetOrCreateCounter(fmt.Sprintf(`proxy_connections_closed_total{listener=%q,result=%q}`, t.listener, result)).Inc()
	}
}

func tlsFailed(c net.Conn) bool {
	tc, ok := c.(*tls.Conn)
	return ok && !tc.ConnectionState().HandshakeComplete
}

// serverErrorLog: the log of net/http's servers. Its TLS handshake errors (scanners, clients of
// unknown domains, old protocols) are counted by reason; every line goes to the log at debug
// level as before, not printed: they are too many to read, the counts tell.
type serverErrorLog struct{}

func (serverErrorLog) Write(b []byte) (int, error) {
	line := strings.TrimSpace(string(b))
	if rest, ok := strings.CutPrefix(line, "http: TLS handshake error from "); ok {
		reason := tlsErrorReason(rest)
		proxyMetrics.GetOrCreateCounter(fmt.Sprintf(`proxy_tls_handshake_errors_total{reason=%q}`, reason)).Inc()
	}
	slog.Debug(line)
	return len(b), nil
}

func tlsErrorReason(msg string) string {
	switch {
	case strings.Contains(msg, `unknown server name ""`):
		return "no_sni"
	case strings.Contains(msg, "unknown server name"):
		return "unknown_sni"
	case strings.Contains(msg, "does not look like a TLS handshake"), strings.Contains(msg, "HTTP request to an HTTPS server"):
		return "not_tls"
	case strings.Contains(msg, "unsupported versions"), strings.Contains(msg, "protocol version"),
		strings.Contains(msg, "no cipher suite"), strings.Contains(msg, "no mutually supported"),
		strings.Contains(msg, "no application protocol"), strings.Contains(msg, "unsupported"):
		return "protocol"
	case strings.Contains(msg, "acme"), strings.Contains(msg, "certificate"), strings.Contains(msg, "ACME"):
		return "certificate"
	case strings.Contains(msg, "timeout"):
		return "timeout"
	case strings.HasSuffix(msg, "EOF"), strings.Contains(msg, "connection reset"), strings.Contains(msg, "broken pipe"):
		return "eof"
	}
	return "other"
}

// MetricsHandler serves /metrics: the proxy's metrics, the certificates' expiry, the process'.
func (p *Proxy) MetricsHandler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /metrics", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
		proxyMetrics.WritePrometheus(w)
		p.writeConfigMetrics(w)
		ctx, cancel := context.WithTimeout(r.Context(), 5*time.Second)
		defer cancel()
		p.writeCertificateMetrics(ctx, w)
		metrics.WriteProcessMetrics(w)
	})
	return mux
}

func (p *Proxy) writeConfigMetrics(w io.Writer) {
	p.reloadMu.Lock()
	rejected := p.rejected
	p.reloadMu.Unlock()
	fmt.Fprintf(w, "proxy_config_rejected_files %d\n", rejected)
	fmt.Fprintf(w, "proxy_config_domains %d\n", len(p.table.Load().hosts))
}

// certDomain: a domain the proxy serves with its TLS settings.
type certDomain struct {
	domain string
	tls    TLSConfig
}

func (p *Proxy) certDomains() []certDomain {
	table := p.table.Load()
	var out []certDomain
	for domain, site := range table.hosts {
		out = append(out, certDomain{domain, site.TLS})
	}
	if s := table.tunnelServer; s != nil {
		out = append(out, certDomain{s.Domain, s.TLS})
	}
	if m := table.mesh; m != nil {
		out = append(out, certDomain{m.Domain, m.TLS})
	}
	sort.Slice(out, func(i, j int) bool { return out[i].domain < out[j].domain })
	return out
}

// writeCertificateMetrics: the NotAfter of each domain's certificate — for ACME the one in the
// cache (read only: no issuance is started), else the loaded file. 0: none (not issued yet,
// ACME disabled, the file not loaded).
func (p *Proxy) writeCertificateMetrics(ctx context.Context, w io.Writer) {
	for _, d := range p.certDomains() {
		source := "file"
		var notAfter time.Time
		if d.tls.ACME {
			source = "acme"
			if p.acme != nil {
				notAfter = acmeNotAfter(ctx, p.acme.Cache, d.domain)
			}
		} else if cert, err := p.certs.Get(d.tls.Cert, d.tls.Key); err == nil {
			notAfter = leafNotAfter(cert)
		}
		value := int64(0)
		if !notAfter.IsZero() {
			value = notAfter.Unix()
		}
		fmt.Fprintf(w, "proxy_certificate_expiry_timestamp_seconds{domain=%q,source=%q} %d\n", d.domain, source, value)
	}
}

// acmeNotAfter: the latest NotAfter of the domain's cached certificates (autocert keeps an ECDSA
// one under the domain, an RSA one under domain+rsa: key PEM, then the chain).
func acmeNotAfter(ctx context.Context, cache autocert.Cache, domain string) time.Time {
	var latest time.Time
	for _, name := range []string{domain, domain + "+rsa"} {
		data, err := cache.Get(ctx, name)
		if err != nil {
			continue
		}
		for {
			var block *pem.Block
			block, data = pem.Decode(data)
			if block == nil {
				break
			}
			if block.Type != "CERTIFICATE" {
				continue
			}
			if cert, err := x509.ParseCertificate(block.Bytes); err == nil && cert.NotAfter.After(latest) {
				latest = cert.NotAfter
			}
			break // the leaf: the rest is the chain
		}
	}
	return latest
}

func leafNotAfter(cert *tls.Certificate) time.Time {
	if cert.Leaf != nil {
		return cert.Leaf.NotAfter
	}
	if len(cert.Certificate) > 0 {
		if leaf, err := x509.ParseCertificate(cert.Certificate[0]); err == nil {
			return leaf.NotAfter
		}
	}
	return time.Time{}
}
