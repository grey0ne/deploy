package main

import (
	"bufio"
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/pem"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// TestMetrics: a real TLS listener with the hooks of main.go — requests by host, unknown hosts
// as "unknown", backend errors, how connections ended (served over HTTP/1 and HTTP/2, a failed
// handshake, a malformed request), handshake errors by reason, the certificates' expiry.
func TestMetrics(t *testing.T) {
	resetMetrics()
	upstream := echoUpstream(t)
	dir, certDir, acmeDir := t.TempDir(), t.TempDir(), t.TempDir()
	certPath, keyPath := writeCert(t, certDir, "m1", "m1.test", 1)
	writeFile(t, filepath.Join(dir, "m.yaml"), fmt.Sprintf(`
sites:
  - domains: [m1.test]
    tls: {cert: %s, key: %s}
    routes: [{paths: [/], upstream: '%s'}]
  - domains: [m2.test]
    tls: {acme: true}
    routes: [{paths: [/], upstream: '%s'}]
  - domains: [m3.test]
    tls: {cert: %s, key: %s}
    routes: [{paths: [/], upstream: 'http://127.0.0.1:1'}]
`, certPath, keyPath, upstream.URL, upstream.URL, certPath, keyPath))
	// m2.test's certificate in the ACME cache (autocert's layout: the key, then the chain).
	acmeCert, acmeKey := writeCert(t, t.TempDir(), "m2", "m2.test", 7)
	keyPEM, _ := os.ReadFile(acmeKey)
	certPEM, _ := os.ReadFile(acmeCert)
	writeFile(t, filepath.Join(acmeDir, "m2.test"), string(keyPEM)+string(certPEM))
	proxy := NewProxy(Options{ConfigDir: dir, PollInterval: time.Hour, ACMECache: acmeDir})
	proxy.Reload()

	server := &http.Server{Handler: proxy.HTTPSHandler(), TLSConfig: proxy.TLSConfig(), ErrorLog: log.New(serverErrorLog{}, "", 0)}
	newConnTracker("test").Track(server)
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	go func() { _ = server.ServeTLS(listener, "", "") }()
	t.Cleanup(func() { _ = server.Close() })
	addr := listener.Addr().String()

	get := func(host, path string, h2 bool) int {
		t.Helper()
		transport := &http.Transport{
			TLSClientConfig:   &tls.Config{ServerName: host, InsecureSkipVerify: true},
			ForceAttemptHTTP2: h2,
			DialContext: func(ctx context.Context, network, _ string) (net.Conn, error) {
				return (&net.Dialer{}).DialContext(ctx, network, addr)
			},
		}
		if !h2 {
			transport.TLSNextProto = map[string]func(string, *tls.Conn) http.RoundTripper{}
		}
		defer transport.CloseIdleConnections()
		resp, err := (&http.Client{Transport: transport}).Get("https://" + host + path)
		if err != nil {
			t.Fatal(err)
		}
		_, _ = io.Copy(io.Discard, resp.Body)
		resp.Body.Close()
		if h2 && resp.ProtoMajor != 2 {
			t.Fatalf("HTTP/2 expected: %s", resp.Proto)
		}
		return resp.StatusCode
	}
	if code := get("m1.test", "/a", false); code != 200 {
		t.Fatalf("m1: %d", code)
	}
	if code := get("m1.test", "/b", true); code != 200 {
		t.Fatalf("m1 over HTTP/2: %d", code)
	}
	if code := get("m3.test", "/", false); code != http.StatusBadGateway {
		t.Fatalf("m3: %d", code)
	}
	// A known name in SNI, another one in Host.
	transport := &http.Transport{TLSClientConfig: &tls.Config{ServerName: "m1.test", InsecureSkipVerify: true}}
	req, _ := http.NewRequest("GET", "https://"+addr+"/", nil)
	req.Host = "scanner.example"
	resp, err := (&http.Client{Transport: transport}).Do(req)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	transport.CloseIdleConnections()
	if resp.StatusCode != http.StatusMisdirectedRequest {
		t.Fatalf("unknown host: %d", resp.StatusCode)
	}

	// An unknown name in SNI: the handshake fails.
	if c, err := tls.Dial("tcp", addr, &tls.Config{ServerName: "evil.example", InsecureSkipVerify: true}); err == nil {
		c.Close()
		t.Fatal("handshake with an unknown name succeeded")
	}
	// Not TLS at all.
	if c, err := net.Dial("tcp", addr); err == nil {
		_, _ = c.Write([]byte("GET / HTTP/1.1\r\nHost: m1.test\r\n\r\n"))
		_, _ = io.Copy(io.Discard, c)
		c.Close()
	}
	// A valid handshake, then garbage: net/http answers 400 itself.
	c, err := tls.Dial("tcp", addr, &tls.Config{ServerName: "m1.test", InsecureSkipVerify: true, NextProtos: []string{"http/1.1"}})
	if err != nil {
		t.Fatal(err)
	}
	_, _ = c.Write([]byte("NOT A REQUEST\r\n\r\n"))
	line, _ := bufio.NewReader(c).ReadString('\n')
	c.Close()
	if !strings.Contains(line, "400") {
		t.Fatalf("garbage: %q", line)
	}
	// A connection that sends nothing: on a TLS listener a failed handshake too (EOF).
	if c, err := net.Dial("tcp", addr); err == nil {
		c.Close()
	}

	scrape := func() string {
		rec := httptest.NewRecorder()
		proxy.MetricsHandler().ServeHTTP(rec, httptest.NewRequest("GET", "/metrics", nil))
		return rec.Body.String()
	}
	want := []string{
		`proxy_requests_total{listener="https",host="m1.test",status="200"} 2`,
		`proxy_requests_total{listener="https",host="m3.test",status="502"} 1`,
		`proxy_requests_total{listener="https",host="unknown",status="421"} 1`,
		`proxy_request_duration_seconds_count{listener="https",host="m1.test"} 2`,
		`proxy_upstream_errors_total{host="m3.test",status="502"} 1`,
		`proxy_connections_closed_total{listener="test",result="served"} 4`,
		`proxy_connections_closed_total{listener="test",result="tls_failed"} 3`,
		`proxy_connections_closed_total{listener="test",result="bad_request"} 1`,
		`proxy_open_connections{listener="test"} 0`,
		`proxy_tls_handshake_errors_total{reason="unknown_sni"}`,
		`proxy_tls_handshake_errors_total{reason="not_tls"}`,
		`proxy_tls_handshake_errors_total{reason="eof"}`,
		`proxy_version_info{version="` + version + `"} 1`,
		`proxy_config_rejected_files 0`,
		`proxy_config_domains 3`,
		fmt.Sprintf(`proxy_certificate_expiry_timestamp_seconds{domain="m1.test",source="file"} %d`, notAfter(t, certPath).Unix()),
		fmt.Sprintf(`proxy_certificate_expiry_timestamp_seconds{domain="m2.test",source="acme"} %d`, notAfter(t, acmeCert).Unix()),
		`process_resident_memory_bytes`,
	}
	// The ends of the connections are recorded by the server's goroutines: wait for them.
	deadline := time.Now().Add(5 * time.Second)
	for {
		out, missing := scrape(), []string(nil)
		for _, w := range want {
			if !strings.Contains(out, w) {
				missing = append(missing, w)
			}
		}
		if len(missing) == 0 {
			break
		}
		if time.Now().After(deadline) {
			var ours []string
			for _, l := range strings.Split(out, "\n") {
				if strings.HasPrefix(l, "proxy_") && !strings.Contains(l, "_bucket") {
					ours = append(ours, l)
				}
			}
			t.Fatalf("missing %q\n%s", missing, strings.Join(ours, "\n"))
		}
		time.Sleep(20 * time.Millisecond)
	}
}

func notAfter(t *testing.T, certPath string) time.Time {
	t.Helper()
	data, _ := os.ReadFile(certPath)
	block, _ := pem.Decode(data)
	cert, err := x509.ParseCertificate(block.Bytes)
	if err != nil {
		t.Fatal(err)
	}
	return cert.NotAfter
}

func TestTLSErrorReason(t *testing.T) {
	for msg, want := range map[string]string{
		`1.2.3.4:5: unknown server name ""`:                                   "no_sni",
		`1.2.3.4:5: unknown server name "x.com"`:                              "unknown_sni",
		`1.2.3.4:5: client sent an HTTP request to an HTTPS server`:           "not_tls",
		`1.2.3.4:5: tls: first record does not look like a TLS handshake`:     "not_tls",
		`1.2.3.4:5: tls: client offered only unsupported versions: [302 301]`: "protocol",
		`1.2.3.4:5: tls: no cipher suite supported by both client and server`: "protocol",
		`1.2.3.4:5: acme/autocert: missing certificate`:                       "certificate",
		`1.2.3.4:5: read tcp 1.1.1.1:443->1.2.3.4:5: i/o timeout`:             "timeout",
		`1.2.3.4:5: EOF`: "eof",
		`1.2.3.4:5: read tcp 1.1.1.1:443->1.2.3.4:5: read: connection reset by peer`: "eof",
		`1.2.3.4:5: remote error: tls: bad certificate`:                              "certificate",
		`1.2.3.4:5: something new`:                                                   "other",
	} {
		if got := tlsErrorReason(msg); got != want {
			t.Errorf("%s: %s, want %s", msg, got, want)
		}
	}
}
