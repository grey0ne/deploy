package main

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"net/url"
	"path"
	"slices"
	"strings"
	"time"

	"github.com/coder/websocket"
)

// Browsers subscribe to the channels of the message bus (bus.go) on a route of a project's site
// (`bus:` instead of an upstream): a WebSocket served by the proxy itself, same origin as the
// pages. They only subscribe; the services publish. A subscription is allowed when the channel
// matches the route's public patterns, or else when the project's backend answers 2xx to
// GET <auth>?channel=<name>, sent through the same site's routing with the browser's cookies.
//
//	client: {"type":"subscribe"|"unsubscribe","channel":"…","id":1}       (id optional)
//	proxy:  {"type":"message","channel":"…","data":<JSON>}
//	        {"type":"ack","id":1}
//	        {"type":"error","id":1,"channel":"…","code":"forbidden|unavailable|invalid|limit","error":"…"}
//
// Close codes: 4000 slow consumer, 4001 the route changed (reload), 4002 protocol violation.
const (
	maxBrowserFrame         = 4 << 10
	maxBrowserSubscriptions = 100
	browserAuthTimeout      = 5 * time.Second
	statusProtocolViolation = websocket.StatusCode(4002)
)

// BrowserRouteConfig: a `bus:` route.
type BrowserRouteConfig struct {
	// Client: the bus client of this file whose channels the browsers subscribe to.
	Client string `yaml:"client"`
	// Public: channels anybody may subscribe to (exact names or "prefix.*", in the client's
	// namespace).
	Public []string `yaml:"public"`
	// Auth: a path of the same site the other subscriptions are checked with; none: only the
	// public channels.
	Auth string `yaml:"auth"`
}

// BrowserRoute is a validated BrowserRouteConfig; resolve completes it with its file.
type BrowserRoute struct {
	Client    string
	publicRaw []string
	Public    ChannelPatterns
	Auth      string
}

func validateBrowserRoute(config BrowserRouteConfig) (*BrowserRoute, error) {
	if !busNameRE.MatchString(config.Client) {
		return nil, fmt.Errorf("client %q: the name of a bus client of this file", config.Client)
	}
	if config.Auth != "" && (!strings.HasPrefix(config.Auth, "/") || path.Clean(config.Auth) != config.Auth) {
		return nil, fmt.Errorf("auth: %q must be a clean absolute path like /api/bus/auth", config.Auth)
	}
	if len(config.Public) == 0 && config.Auth == "" {
		return nil, errors.New("neither public channels nor auth: nothing could be subscribed")
	}
	return &BrowserRoute{Client: config.Client, publicRaw: config.Public, Auth: config.Auth}, nil
}

// resolve checks the route against its file: the client is a bus client of the file, the public
// channels are in its namespace, the auth path goes to a proxied route of the same site.
func (b *BrowserRoute) resolve(clients []*BusClient, routes []Route) error {
	if !slices.ContainsFunc(clients, func(c *BusClient) bool { return c.Name == b.Client }) {
		return fmt.Errorf("client %s is not a bus client of this file", b.Client)
	}
	public, err := channelPatterns(b.Client, b.publicRaw)
	if err != nil {
		return fmt.Errorf("public: %w", err)
	}
	b.Public = public
	if b.Auth != "" {
		route := matchRoute(routes, b.Auth)
		if route == nil || route.Browser != nil {
			return fmt.Errorf("auth: %s is not served by an upstream or node route of the site", b.Auth)
		}
	}
	return nil
}

// signature: what a connection of the route depends on; a reload that changes it closes them.
func (b *BrowserRoute) signature(domains []string, routePath string) string {
	return strings.Join(domains, ",") + "|" + routePath + "|" + b.Client + "|" +
		strings.Join(b.publicRaw, ",") + "|" + b.Auth
}

// matchRoute: the route of a path (routes longest first), nil when none.
func matchRoute(routes []Route, requestPath string) *Route {
	cleaned := path.Clean("/" + requestPath)
	for i := range routes {
		route := &routes[i]
		if route.Path == "/" || cleaned == route.Path || strings.HasPrefix(cleaned, route.Path+"/") {
			return route
		}
	}
	return nil
}

// browserEndpoint serves a `bus:` route of a site.
type browserEndpoint struct {
	route     *BrowserRoute
	signature string
	bus       *Bus
	site      *siteHandler // routes the auth checks
}

func (e *browserEndpoint) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodGet || !strings.EqualFold(r.Header.Get("Upgrade"), "websocket") {
		http.Error(w, "a WebSocket upgrade expected", http.StatusUpgradeRequired)
		return
	}
	client := e.bus.client(e.route.Client)
	if client == nil {
		// The client of the route was rejected (e.g. its file's bus section): nothing to serve.
		http.Error(w, http.StatusText(http.StatusServiceUnavailable), http.StatusServiceUnavailable)
		return
	}
	// The default check of the library: Origin must be the requested host (the site's own
	// pages; also a tunnel's public domain), so other sites cannot use the visitor's cookies.
	ws, err := websocket.Accept(w, r, nil)
	if err != nil {
		slog.Info("bus: browser refused", "host", r.Host, "origin", r.Header.Get("Origin"), "error", err)
		return
	}
	ws.SetReadLimit(maxBrowserFrame)
	browser := &browserConn{endpoint: e, host: r.Host, remote: r.RemoteAddr, header: authHeaders(r)}
	e.bus.serveConn(client, wsWire{ws}, r.RemoteAddr, "browser", browser, nil)
}

// browserConn: what a browser connection keeps of its upgrade request, for the auth checks.
type browserConn struct {
	endpoint *browserEndpoint
	host     string
	remote   string
	header   http.Header
}

// authHeaders: the request headers an auth check carries.
func authHeaders(r *http.Request) http.Header {
	header := http.Header{}
	for _, name := range []string{"Cookie", "Authorization", "User-Agent", "Accept-Language"} {
		if values := r.Header.Values(name); len(values) > 0 {
			header[name] = slices.Clone(values)
		}
	}
	return header
}

// Error codes of a refused subscription.
const (
	codeForbidden   = "forbidden"
	codeUnavailable = "unavailable"
	codeInvalid     = "invalid"
	codeLimit       = "limit"
)

// authorize: "" when the browser may subscribe to the channel, else the error code.
func (c *browserConn) authorize(channel string) (code, reason string) {
	route := c.endpoint.route
	if route.Public.Allows(channel) {
		return "", ""
	}
	if route.Auth == "" {
		return codeForbidden, "not a public channel"
	}
	ctx, cancel := context.WithTimeout(context.Background(), browserAuthTimeout)
	defer cancel()
	target := &url.URL{Scheme: "https", Host: c.host, Path: route.Auth, RawQuery: url.Values{"channel": {channel}}.Encode()}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, target.String(), nil)
	if err != nil {
		return codeUnavailable, err.Error()
	}
	req.Host = c.host
	req.RemoteAddr = c.remote
	req.RequestURI = target.RequestURI()
	req.Header = c.header.Clone()
	req.Header.Set("X-Bus-Auth", "1")
	handler := c.endpoint.site.match(route.Auth)
	if handler == nil || handler.Browser != nil {
		return codeUnavailable, "no route for the auth check"
	}
	recorder := &statusOnlyWriter{header: http.Header{}}
	handler.proxy.ServeHTTP(recorder, req)
	status := recorder.status
	if status == 0 {
		status = http.StatusOK
	}
	switch {
	case status >= 200 && status < 300:
		return "", ""
	case status == http.StatusUnauthorized || status == http.StatusForbidden || status == http.StatusNotFound:
		return codeForbidden, "refused by the site"
	default:
		slog.Warn("bus: auth check failed", "host", c.host, "path", route.Auth, "channel", channel, "status", status)
		return codeUnavailable, "the check failed, try again later"
	}
}

// statusOnlyWriter keeps the status of an auth check's answer and drops its body.
type statusOnlyWriter struct {
	header http.Header
	status int
}

func (w *statusOnlyWriter) Header() http.Header { return w.header }

func (w *statusOnlyWriter) WriteHeader(status int) {
	if w.status == 0 && status >= 200 {
		w.status = status
	}
}

func (w *statusOnlyWriter) Write(data []byte) (int, error) {
	if w.status == 0 {
		w.status = http.StatusOK
	}
	return len(data), nil
}
