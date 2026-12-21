# proxy

Reverse proxy in front of the projects, dev and production: TLS termination, routing by domain
and path prefix to upstream containers, WebSocket upgrades, streamed responses (server-sent
events), gzip of uncompressed text responses, request body limits, one access log line per
request (`msg=request`; a response the upstream broke off mid-body is a warning with
`aborted=true`, next to httputil's "ReverseProxy read error during body copy"). Go, two dependencies (`golang.org/x/crypto/acme/autocert`, `go.yaml.in/yaml/v3`).

## Sites

Every `*.yaml` / `*.yml` file of the config directory (hidden files are skipped, so a file can
be written as `.name.tmp` and renamed into place) lists sites; deploy writes one file per
project (`scripts/proxy/configuration.py`):

```yaml
sites:
  - domains: [example.com, www.example.com]
    tls:
      acme: true                  # Let's Encrypt; or cert: /path.crt and key: /path.key
    max_body_size: 50000k         # nginx syntax, k/m/g = 1024^n; default 1m
    compress: true                # default
    routes:
      - paths: [/api, /admin]     # whole segments: /api, /api/x — not /apix
        upstream: http://project-django:8000
        timeout: 120s             # wait for the response headers; default 60s
      - paths: [/]                # catch-all
        upstream: http://project-nextjs:3000
```

- A route has either `upstream: http://host:port` or `node: <name>`: the latter is served by the
  services that connected themselves as nodes with the token of the bus client `<name>` of the
  same file (*Nodes* below).
- The longest matching path wins; a path outside every route is 404. Paths are matched after
  cleaning (`//`, `..`) like nginx locations; the upstream gets the original request.
- The upstream gets the original `Host` and `X-Forwarded-For` / `X-Real-IP` (the client address),
  `X-Forwarded-Proto` / `X-Scheme` (`https`), `X-Forwarded-Host`. Such headers sent by the client
  are dropped.
- Port 80 answers ACME http-01 challenges and redirects the known domains to https (301, 308 for
  methods with a body). An unknown domain fails the TLS handshake (no certificate) or gets 421/404.
- Unknown fields are errors.

## Tunnel: local sites on public domains

A dev proxy can serve chosen local sites on public domains of the production proxy. The dev
proxy keeps one TLS connection to the production proxy (`https://<tunnel domain>/connect`,
HTTP Upgrade `proxy-tunnel/1`), authenticates with a token and lists its public domains. If the
token allows them and none is a site of the production config or a domain of another dev
proxy, the production proxy gets Let's Encrypt certificates for them and sends their requests
through the connection (a yamux session: one stream per upstream connection, so keep-alive,
WebSockets and streamed responses work). The dev proxy routes them with the routes of the
local site, with the public `Host` and the visitor's address in `X-Forwarded-For` / `X-Real-IP`.

Production, one file of the directory (for example `/app/balancer/sites/tunnel.yaml`, written by
hand; DNS of the tunnel domain and of the public domains must point to the server):

```yaml
tunnel_server:
  domain: tunnel.example.com      # the endpoint the dev proxies connect to
  tls: {acme: true}
  clients:
    - name: laptop
      token: <at least 32 random characters: openssl rand -hex 32>
      domains: ["*.dev.example.com"]   # public domains this client may serve (exact or *.suffix)
```

Dev, one file of the directory (for example `~/proxy_configs/tunnel.yaml`); only the listed sites
are exposed:

```yaml
tunnel_client:
  server: tunnel.example.com      # host[:port], port 443 by default
  token: <the token of the client>
  expose:
    - domain: hcmanager.dev.example.com   # public domain
      site: dev.hcmanager.example.com     # local site whose routes serve it
```

- The sites of the production config always win: a site added later for a tunnel domain takes
  it over. A reconnect of the same client replaces its previous session.
- The dev proxy reconnects with a growing pause (up to a minute) and logs why it is not
  connected (for example a rejected domain). While it is disconnected its domains answer 502.
- Backends see the public host: allow it (Django `ALLOWED_HOSTS`, `CSRF_TRUSTED_ORIGINS`).

## Message bus

Services of the projects keep one WebSocket connection each to the proxy (browsers subscribe too: *Browsers* below) (`ws://proxy:7070/bus`,
the `-bus` listener: never published, only the containers of the proxy's networks reach it),
publish messages to channels and subscribe to channels. It replaces using the database as a
message channel (Postgres LISTEN/NOTIFY). The Go client is `busx` of go_utils.

A project's file declares its clients (deploy writes it for deploy.json `bus.enabled`,
`scripts/bus.py`):

```yaml
bus:
  clients:
    - name: greymail                  # also the client's channel namespace
      token_sha256: <sha256 of the token, hex>   # the token stays in the service's env (BUS_TOKEN)
      publish: ["greymail.*"]         # exact names or "prefix.*"
      subscribe: ["greymail.*"]
      remote_nodes: false             # true: its nodes may connect from another machine (Nodes below)
```

- Authentication: `Authorization: Bearer <token>`, looked up by its SHA-256, so the config
  directory holds no secret. An unknown token is refused before the upgrade (401).
- Authorization: every channel of a client is inside its namespace (`<name>` or `<name>.…`, checked
  when the file loads), and every publish and subscribe is checked against its grants. A file
  cannot take the name or the token of a client of another file (like domains). So a project can
  never read or write another project's channels.
- Frames are JSON text messages. Client: `{"type":"subscribe"|"unsubscribe","channel":…,"id":1}`,
  `{"type":"publish","channel":…,"data":<JSON>,"id":2}` (`id` optional: an `ack` comes back when
  set). Proxy: `{"type":"message","channel":…,"data":…}`, `{"type":"ack","id":1}`,
  `{"type":"error","id":2,"error":"…"}`.
- Delivery is at most once to the connections subscribed at that moment, never back to the
  publishing connection; nothing is stored. Data up to 64 KB. A subscriber that does not keep up
  (256 messages queued) is disconnected (close code 4000), never silently skipped: after every
  (re)connect a client resyncs what it may have missed.
- A reload that removes a client or changes its token or grants closes its connections (4001);
  unchanged clients keep theirs. The proxy pings every 30 s.
- Logs: every connection with its client and the first 8 hex digits of its token's SHA-256; every
  rejection with the reason (no header, not Bearer, too short, unknown token with its hash prefix
  and the known clients as `name:prefix`); every change of the set of clients on a reload. Never
  the token itself.

## Browsers

Browsers subscribe to a project's channels on a route of its site served by the proxy itself
(deploy writes it for deploy.json `bus.browser`; same origin as the pages, so the project's
cookies go along):

```yaml
      - paths: [/_bus]
        bus:
          client: drawr                       # a bus client of this file: its namespace
          public: [drawr.main_page, drawr.game.*]   # anybody may subscribe
          auth: /api/bus/auth                 # optional: checks the other channels
```

- The upgrade is refused (403) unless `Origin` is the requested host (`https://a.com` for
  `a.com`; another subdomain is another origin): another site cannot use the visitor's cookies.
- Frames: `{"type":"subscribe"|"unsubscribe","channel":…,"id":1}` (id optional); the proxy sends
  `{"type":"ack","id":1}`, `{"type":"error","id":1,"channel":…,"code":…,"error":…}` and
  `{"type":"message","channel":…,"data":…}`. Codes: `forbidden` (do not retry), `unavailable`
  (the check failed: later), `invalid`, `limit` (100 subscriptions per connection). Every frame
  with an id is answered. Browsers never publish.
- A channel matching `public` is allowed at once. Otherwise, with `auth`, the proxy sends
  `GET <auth>?channel=<name>` through the same site's routes (to the project's backend) with the
  browser's `Cookie`, `Authorization`, `User-Agent`, `Accept-Language`, its address in
  `X-Forwarded-For` and `X-Bus-Auth: 1`: 2xx allows, 401/403/404 refuse, anything else (or no
  answer in 5 s) is `unavailable`. Every subscribe is checked (no cache); the check must have no
  side effects. Without `auth` only the public channels.
- Frames over 4 KB end the connection (1009), a frame that is not JSON too (4002); 4000: the
  browser does not keep up (256 queued messages); 4001: a reload changed or removed the route.
- Messages are those of the bus: a service publishes (WebSocket, or `POST /publish` below), every
  subscribed browser and service gets it, at most once, nothing stored: after a reconnect a page
  re-subscribes and re-fetches its state. Clients: go_utils `busx` (`bus.js`), next_utils.

### Publishing over HTTP

`POST http://proxy:7070/publish` (the bus listener; `BUS_URL` with the path `/publish`),
`Authorization: Bearer <BUS_TOKEN>`, body `{"channel":…,"data":<JSON>}` → 204; 400 a bad body or
channel, 401 an unknown token, 403 a channel not granted, 413 data over 64 KB. For backends
without a bus connection (Django: django_utils `bus.publish`).

## Mesh

Several proxies (one per server) share the bus: each pair keeps one WebSocket, opened by the
proxy whose name sorts first to `https://<the other's domain>/mesh` (the shared token,
`X-Mesh-Name`; the other refuses a connection it should open itself, 409). A message published at
a proxy goes to its subscribers and to every peer; a peer's message goes to the local subscribers
only and is never sent on, so in a full mesh every proxy gets each message exactly once — no
loops, no duplicates; a new connection of a peer replaces its old one. While a link is down its
messages are lost (at most once, like the rest of the bus); it is dialed again with a growing
pause (up to a minute). One file per server, written by hand:

```yaml
mesh:
  name: ams1                       # this proxy
  domain: ams1.mesh.example.com    # where the peers reach it (DNS to this server)
  tls: {acme: true}
  token: <shared by the proxies of the mesh: openssl rand -hex 32>
  peers:
    - {name: ams2, server: ams2.mesh.example.com}   # host[:port], 443 by default
```

Logs: `bus: peer connected|disconnected`, `mesh: peer not connected` (with the retry pause),
`mesh: rejected peer` (wrong token, not a peer, the wrong side dialing).

## Nodes

A service can connect to the proxy itself instead of listening on a port: it upgrades
`GET /node` on the bus listener (`Upgrade: grey-node/1`, the token of a bus client), then the
connection carries HTTP/2 with the proxy as the client. Routes `node: <client name>` of the same
file go to its ready nodes, round robin; WebSockets through a tunnel stream; a request waits up
to 10 s for a ready node (a restart) before 503; a node that says `draining` gets no new requests
and is closed by the proxy once its answers are read, so a rollout loses none. Protocol, plan and
measurements: [NODES.md](NODES.md). Logs: `node: ready|draining|gone` with the node and instance.
A node that says `bus` on its control stream gets a bus stream on the same connection: it is a
client of the message bus like a WebSocket one (same token, namespace and rules; logged
`via="node <instance>"`).

A node on another machine (a service outside the server's network: greyci on a build machine)
connects the same way over the public HTTPS listener: `https://<a domain of its site>/_grey/node`
(HTTP/1.1 `Upgrade: grey-node/1` in TLS, go_utils nodex with `NODE_URL=https://ci.grey.one/_grey/node`).
Only a client with `remote_nodes: true`, only on a domain whose site routes to `node: <its name>`
(else 403; an unknown token 401). A request of that path without the upgrade is the site's like any
other. Turning `remote_nodes` off closes its external nodes. Logged `node: ready … external=true`.

Keys and forwarding: a node says `key <k>` / `unkey <k>` on its control stream for what it holds
(the agent platform: the instance one of its machines is connected to); another node of the same
client reaches the holder with any request to the bus listener at `/_node/forward/<path>`, its
token and `X-Node-Key: <k>` — the proxy sends it over the holder's connection as `/<path>`. The last
announcement wins, a draining or gone node's keys are removed, a request waits up to the hold time
for a holder, then 503 with `X-Node-Forward-Error: no-key`. Keys are per client and never passed
through the mesh: every instance connects to every proxy. Protocol: [NODES.md](NODES.md) 10–12.

## Ports

A file may claim TCP ports for the nodes of its bus clients (`ports`, `ports_config.go`,
`ports.go`); the proxy listens on them (its container must publish them; one that cannot be
opened is retried) and carries every connection to a ready node over a CONNECT stream with
`X-Node-Port: <target>` and the client's address in `X-Node-Remote` (go_utils `nodex.Listen`
turns them into ordinary connections):

```yaml
ports:
  - {port: 2525, node: greymail, target: 25}                            # raw bytes
  - {port: 993, node: greymail, tls: {domain: mail.example.com}}        # TLS terminated here
  - {port: 25, node: greymail, protocol: smtp, tls: {domain: mail.example.com}}
```

`tls.domain` is a site domain of the same file: its certificate is served whatever the client
asks for; the stream carries `X-Node-TLS-Version`, `X-Node-TLS-Cipher`, `X-Node-TLS-Server-Name`.
`protocol: smtp` (`smtp.go`): the proxy greets as the domain and handles EHLO/HELO, NOOP, RSET,
QUIT and STARTTLS itself; after the handshake the node gets the decrypted session (its greeting
is dropped, the client starts again with EHLO); a client without TLS is handed over at its first
other command (the node's greeting and its reply to the replayed EHLO are dropped). Bytes sent
together with STARTTLS close the connection (command injection, CVE-2011-0411); at most 20
commands and lines of 1000 bytes before that. Ports 80, 443, 7070 and 9090 are the proxy's own; a
port belongs to one file. Port streams count as in-flight requests of their node: a draining
node with long sessions (IMAP IDLE) is closed by its own drain timeout. Logs: `port: listening`,
`port: connection` (port, node, remote, duration, error).

## Reloads

The config directory and the certificate files are checked every `-poll` (2s) and on `SIGHUP`;
changes are applied without a restart, requests in flight keep the routing table they started
with. Files are loaded independently: a file that does not parse, references a certificate that
does not load or claims a domain of an earlier file (name order) keeps its previously accepted
version (or is not served) and is logged; the other files are not affected. A certificate file
pair that fails to load (rewritten halfway) keeps the previous certificate and is retried.

Let's Encrypt certificates are requested as soon as a domain appears in the config (the result
is logged) and renewed by autocert 30 days before they expire, in the running process. Accounts
and certificates live in `-acme-cache`.

## Metrics

`-metrics :9090` (deploy's compose files) serves `GET /metrics` in the Prometheus text format on the
proxy's networks, never published: the metrics project scrapes `proxy:9090` over prodnet (job `balancer`).
A host label is a domain of the config (or of a connected tunnel); any other `Host` is `unknown`, so
scanners do not multiply the series (`metrics.go`).

| Metric | |
|---|---|
| `proxy_requests_total{listener, host, status}` | every request that reached a handler (`listener` http, https, tunnel); 421/404 of unknown hosts, 413, 404 of no route included |
| `proxy_request_duration_seconds{listener, host}` | its time (VictoriaMetrics histogram, `vmrange`); upgrades (101) left out |
| `proxy_upstream_errors_total{host, status}` | the backend failed: 502, 503 (no node), 504, 413 (body over the limit while streaming), 499 (the client went away) |
| `proxy_node_forwards_total{node, status}` | requests forwarded to the holder of a key (`/_node/forward/`): the holder's status, 503 when no node held the key, 499 when the caller went away |
| `proxy_connections_closed_total{listener, result}` | `served` (≥ 1 request or an upgrade), `tls_failed` (no handshake: scanners, unknown names, plain HTTP on 443, an empty connection), `bad_request` (bytes but no valid request: net/http answered 400/431 itself, never logged), `empty` (plain HTTP listener: nothing sent) |
| `proxy_open_connections{listener}` | open now; an upgraded (WebSocket) connection leaves the count |
| `proxy_tls_handshake_errors_total{reason}` | from net/http's error log (debug level, not printed): `unknown_sni`, `no_sni` (by IP), `not_tls`, `protocol` (old versions, no common cipher), `certificate` (ACME, the client refused ours), `eof`, `timeout`, `other` |
| `proxy_certificate_expiry_timestamp_seconds{domain, source}` | NotAfter of each domain's certificate: `acme` read from the cache (never starts an issuance), `file` the loaded pair; 0 = none yet |
| `proxy_config_rejected_files`, `proxy_config_domains` | the last reload |
| `proxy_version_info{version}`, `process_*`, `go_*` | |

## Flags

| Flag | Default | |
|---|---|---|
| `-config` | `/config` | directory with the site files |
| `-http`, `-https` | `:80`, `:443` | listeners |
| `-poll` | `2s` | check interval of the config and certificate files |
| `-bus` | empty | address of the message bus listener (`:7070` in deploy's compose files); empty disables it. Never publish it |
| `-metrics` | empty | address of the metrics listener (`:9090` in deploy's compose files); empty disables it. Never publish it |
| `-acme-cache` | empty | ACME cache directory; empty disables ACME |
| `-acme-email` | empty | Let's Encrypt account contact |
| `-acme-directory` | Let's Encrypt production | e.g. the staging directory for tests |
| `-check` | | validate the config directory strictly (any rejected file is an error) and exit |
| `-version` | | print the version |

## Development

```bash
cd deploy/proxy && go test -race ./...
```

The Dockerfile runs the tests before building. After a change bump `PROXY_VERSION` in
`scripts/compose/services.py` (and `version` in `main.go`): `pc up` builds a missing dev tag;
`deployprod` builds the production image locally (cross-compiled for `linux/amd64`), pushes it
with the project images and restarts the balancer when it runs another version.
