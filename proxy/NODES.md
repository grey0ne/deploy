# Nodes: services connected to the balancer (plan and protocol)

Goal: the balancer talks to the services (nodes) over one persistent connection the node opens,
with binary multiplexed requests (HTTP/2), instead of proxying HTTP/1.1 to a port of every
container. The services keep `http.Handler` as their programming model (handlers, middleware,
htmx); what goes away is HTTP as a transport: listeners, ports, `http.Server` in the services.

Why (measured in stage 0, see below): not speed — latency and throughput are the same within the
noise — but operations:

- no ports and listeners in the nodes; a node registers itself, the balancer needs no Swarm DNS;
- deploys without errors: a new node registers and gets traffic, a stopping one is drained
  (no new requests, the in-flight ones complete) — today a rollout can drop requests;
- one authenticated connection per node for requests, the bus, metrics and health; a project can
  register only for its own sites (like the bus's channel namespaces);
- metrics without a hand-kept `scrape.yml`: the balancer knows every node.

Scope: the Go services. The Python ones (Django, FastAPI) stay on HTTP upstreams (stage 6 decides).
Raw TCP ports of a service (greymail SMTP/IMAP) are not affected.

## Stages

| # | Stage | Status |
|---|---|---|
| 0 | Prototype and measurements: HTTP/2 over the node's connection, SSE, 50 MB uploads, cancellation, WebSocket, load, rollout, balancer restart | done (2026-12-14) |
| 1 | Balancer: node registry, route type `node:` next to `upstream:`, authentication by the project's token, drain protocol, request holding, WebSocket tunnel, logs | done: proxy 0.4.0 (`nodes.go`, `nodes_test.go`) |
| 2 | go_utils `nodex`: connect and register, serve an `http.Handler`, drain on SIGTERM; `httpx.Serve` serves through it when `NODE_URL` is set | done: go_utils `nodex` (standard library only) |
| 2b | The bus on the node's connection (busx API unchanged): the node says `bus` on the control stream, the proxy opens a full-duplex bus stream | done: proxy 0.5.0, go_utils `nodex.HandleBus`, busx over it with NODE_URL |
| 3 | deploy: `go.transport: "node"`, one token per project, rollout waits for registration, no ports; pilots money → odaq (WebSocket) → cloud (large files) → greymail (bus, own TCP ports) | deploy done (`go.transport`, ready-file healthcheck, start-first); pilots pending |
| 3b | TCP ports of the nodes (SMTP, IMAP): the proxy listens and carries connections over port streams; TLS from the first byte terminated by the proxy; deploy publishes the ports on the balancer | done: proxy 0.6.0 (`ports.go`), go_utils `nodex.Listen`/`ListenTCP`, `go.ports` with transport node |
| 3c | SMTP STARTTLS terminated by the proxy (`protocol: smtp`) | done: proxy 0.6.0 (`smtp.go`); greymail drops its own TLS with the pilot |
| 3d | Pilot greymail (HTTP, bus, SMTP 25 with STARTTLS, IMAPS 993 through the proxy) | in production since 2026-12-14 (proxy 0.6.0, go_utils v0.24.1); the switch cost ~30 s of mail (ports republished on the proxy after the old container stopped) |
| 3e | Remote nodes: a node on another machine connects over the public HTTPS listener (`https://<its site's domain>/_grey/node`, TLS), the client allowing it with `remote_nodes: true` | done: proxy 0.9.0 (`AcceptRemote`, `TestRemoteNode`), go_utils `nodex` with an https `NODE_URL`; first user greyci (ci.grey.one) |
| 3f | Keys and forwarding: a node names what it holds (`key <k>` / `unkey <k>` on the control stream); another node of the same client sends a request to the holder through the internal listener (`/_node/forward/…`, `X-Node-Key`); every instance connects to every proxy (several `NODE_URLS`), so each proxy knows every key | proxy 0.10.0 (`node_keys.go`, `node_keys_test.go`); go_utils v0.54.0 (`nodex.Announce`/`Withdraw`, `Forwarder`, `NODE_URL` listing several balancers; checked end to end with the real proxy: a forwarded SSE stream to the holder, `ErrNoHolder` after the hold); deploy still sets one `NODE_URL` (one server); first user the agent platform (its machines connected to one of its instances) |
| 4 | Metrics and `/health`: metrics over the connection, `http_sd_configs` from the balancer for VictoriaMetrics, `/health` answered from the registry; no METRICS_ADDR listener | planned |
| 5 | Every Go project; remove `httpx.Serve`, `metricsx.Serve` and the Go `upstream:` routes | planned |
| 6 | Python projects: stay on HTTP upstreams, or an ASGI adapter | to decide |

## Stage 0 results (prototype, loopback, one machine)

Everything works over the node's connection: requests (handlers see `HTTP/2.0`), SSE streamed as
written, 50 MB uploads streamed (the handler reads the first bytes at once), client cancellation
reaches the handler, WebSocket through the tunnel with an unmodified library (echo p50 137 µs vs
126 µs today).

Load, 50 000 `GET`s through the balancer (today's HTTP/1.1 upstream → node connection):

| concurrency | req/s | p99 |
|---|---|---|
| 1 | 12 581 → 11 506 | 173 µs → 186 µs |
| 16 | 31 825 → 33 603 | 1.03 ms → 0.90 ms |
| 64 | 45 133 → 44 828 | 3.5 ms → 2.9 ms |
| 256 | 59 187 → 63 922 | 11.6 ms → 6.7 ms |

Rollout under load (16 streams of short requests, 4 of 400 ms SSE; node A gets SIGTERM, node C
starts 0.5 s later): 0 failed of 139 148 requests, every SSE complete, A exits by itself in ~1 s.
Balancer restart (kill -9): ~100 ms of refused connections, then ~200 ms of 502 until the node
reconnected — to be removed by holding requests (stage 1).

Findings that shape the design:

1. The HTTP/2 graceful shutdown (GOAWAY via `http.Server.Shutdown` + `http2.ConfigureServer`) is
   not reliable with Go 1.27 / x/net 0.65 (HTTP/2 now inside the standard library): streams of the
   draining node hung. The drain is our own protocol over a control stream (below).
2. The balancer never calls into an HTTP/2 client connection under its own lock (`cc.State()`
   under the registry's mutex blocked all traffic in the prototype): it keeps the node's state
   (ready, draining, closed) itself.
3. `http2.Server.ServeConn` does not return when its context is cancelled: the node closes the
   socket.
4. WebSocket over HTTP/2 the standard way (extended CONNECT, RFC 8441) is off by default in Go
   (`GODEBUG=http2xconnect=1`): upgrades go through a tunnel (below), any WebSocket library works.

## Stage 2 findings (go_utils nodex)

1. The node needs no x/net: the standard library's `http.Server` with
   `Protocols.SetUnencryptedHTTP2(true)` serves HTTP/2 with prior knowledge on the upgraded
   connection (handed to it through a one-connection listener).
2. The standard library's HTTP/2 **client** does not return the response of a `CONNECT` with a
   streamed body; the proxy uses x/net's client, which does (checked end to end with a WebSocket
   library through the real proxy).
3. A tunnel's stream must support read deadlines: when a handler hijacks (a WebSocket upgrade),
   the HTTP/1.1 server interrupts its background read with a past deadline and waits for that read
   to return; a no-op `SetReadDeadline` hangs the upgrade (timing dependent).
4. The node detects a vanished proxy by a read deadline of 75 s renewed by every read (the proxy
   pings an idle connection every 30 s).
5. Measured end to end with the real proxy 0.4.0: 400 of 400 requests while one of two nodes
   drained and a third joined; WebSocket echo through the tunnel; the drained node exits as soon as
   the proxy closes its connection.
6. The bus needs no node-initiated stream: the proxy opens one full-duplex stream (its request
   body carries the proxy's frames, the response body the node's) when the node asks for it.
   End to end with proxy 0.5.0: two busx nodes exchanged messages; after a `kill -9` of the proxy
   both reconnected, resubscribed (OnConnect ran) and 200 of 200 messages arrived.

## Stage 3 (deploy)

- `go.transport: "node"`: `NODE_URL` = `http://proxy:7070/node`, the token is the project's
  `BUS_TOKEN` (its bus client, written into its proxy file also without `bus.enabled`), routes
  `node: <project>`; no port is routed (the container still listens on METRICS_ADDR until stage 4).
- Rollout: nodex creates `NODE_READY_FILE` when it first says `ready` (never removed: a proxy
  restart must not make the container unhealthy); the healthcheck `test -f` (every 1 s during its
  60 s start period, then hourly: each check is a process in the container) makes Swarm's
  `start-first` update wait for the new node before it stops the old one, which drains (stop grace
  30 s > nodex's 25 s drain). `stop-first` when the service publishes host ports (greymail).
- The switch: while the server's proxy file has no `node:` route of the project, `deployprod`
  uploads the new file before the stack update, so the new containers are accepted; requests wait
  for the first node (the hold) rather than going to the old port.

## Stage 3b/3c findings

1. Ports need no second connection: a port connection is one more CONNECT stream of the node
   connection (`X-Node-Port`), authenticated and drained like the rest.
2. The node's HTTP/2 server panics when a handler's ResponseWriter is written after the handler
   returned; a service writing to a closed port connection (go-smtp answering QUIT as the stream
   ends) did that. Port, tunnel and bus streams refuse writes once their handler returns.
3. SMTP STARTTLS needs no in-band signal: the proxy holds the dialog until the handshake and only
   then opens the stream with the TLS parameters in its headers; RFC 3207 makes the client start
   again with EHLO, so the node sees an ordinary session (checked with go-smtp behind
   `nodex.ListenTCP` and `net/smtp` as the client: 200 of 200 parallel sessions, half with TLS;
   300 of 300 while the node was replaced).

4. Production (greymail): the proxy sees the clients' real addresses on the node ports (host
   mode); a read of a port connection after its Close must fail like a closed socket's
   (net.ErrClosed), or servers log the stream's error ("body closed by handler") as a failure.

## Protocol (version 1)

1. Connect. The node dials the balancer's internal listener (`-bus`, `ws://proxy:7070` in
   production; never published) and sends
   `GET /node HTTP/1.1`, `Connection: Upgrade`, `Upgrade: grey-node/1`,
   `Authorization: Bearer <the project's token>`, `X-Node-Instance: <hostname or id, for logs>`.
   The token is the project's bus token (the `bus.clients` entry of its file, by SHA-256): the
   node serves the routes `node: <client name>` of that file only. Unknown token: 401.
   Success: `101 Switching Protocols`, then the connection carries HTTP/2 (prior knowledge) with
   the **balancer as the client** and the node as the server.
2. Control. The balancer's first stream is `GET /_node/control`. The node answers 200 and writes
   lines: `ready` (it serves requests from now), `bus` (it wants a bus stream, 7.), later
   `draining` (it stops: no new requests).
   The balancer routes to a node only after `ready`; the end of this stream means the node is gone.
   After `draining` the **balancer** closes the connection once every answer it sent the node
   has been read to its end (it counts them; the node cannot know when its last frames left).
3. Requests. Ordinary HTTP/2 streams with the client's method, path, headers and body, the
   balancer's `X-Forwarded-For`, `X-Forwarded-Host`, `X-Forwarded-Proto`, `X-Real-IP`, `X-Scheme`
   and the original `Host` (`:authority`).
4. Upgrades (WebSocket). A `CONNECT` stream with `X-Node-Tunnel: 1`: its request body and response
   body are the raw bytes of the client's HTTP/1.1 connection, starting with the client's request.
   The node serves them with an in-process HTTP/1.1 server (no listener), so handlers that hijack
   work unchanged.
5. Drain. On SIGTERM the node writes `draining` and keeps serving what it has until the balancer
   closes the connection (its own timeout as a safety net, e.g. the container's stop grace period).
   Stage 1 found that a node closing the socket when its handlers return loses answers still
   queued for writing.
6. Balancer side: requests for a node name without a ready node wait up to a hold time (a node
   restarting, the balancer just started) before 503; a config change that removes a client or
   changes its token closes its nodes' connections.
7. Bus. After `bus` the balancer opens `POST /_node/bus` (one at a time per connection; a repeated
   `bus` while it is open is ignored): its request body carries the balancer's bus frames, the
   response body the node's, one JSON frame per line, the same frames as the WebSocket bus. The
   node is then a client of the bus under its token, with the same rules. The stream is not an
   in-flight request (a draining node is closed without waiting for it). When it ends while the
   connection stays, the node says `bus` again (after 1 s).
8. Ports. A `CONNECT` stream with `X-Node-Port: <port>` carries one TCP connection the proxy
   accepted on a port of the node's file: `X-Node-Remote` (client `ip:port`), and when the proxy
   terminated TLS `X-Node-TLS-Version`, `X-Node-TLS-Cipher`, `X-Node-TLS-Server-Name`; the bodies
   are the connection's bytes. A node without a listener of the port answers 404. The stream is
   an in-flight request.
9. Remote nodes. A node outside the server's network sends the same upgrade over TLS to the public
   HTTPS listener: `GET /_grey/node` on a domain of its site (SNI and `Host`), HTTP/1.1 (ALPN
   `http/1.1`). The proxy accepts it only for a bus client with `remote_nodes: true` whose file
   routes that domain to `node: <client>` (403 otherwise, 401 for an unknown token); the rest is 1–8.
10. Keys. A node names on its control stream what it holds — `key <k>` and `unkey <k>`, `k` by the
   rule of the bus's channel names (dot-separated `[a-z0-9_-]` segments, at most 200 bytes; others
   are logged and ignored), at most 100 000 per connection. Keys belong to the bus client: a node
   never reaches another client's keys. The last announcement wins (the thing held moved to another
   instance before the old one noticed); `unkey` and the end of a connection remove only the keys
   that connection still holds; `draining` removes the node's keys at once. A proxy without keys
   (before 0.10.0) logs the lines as unknown and ignores them. The node announces its keys again
   after every reconnect.
11. Forwarding. A node of the client sends any request to the internal listener at
   `/_node/forward/<path>` with its token (`Authorization: Bearer`) and `X-Node-Key: <k>`; the proxy
   sends it over the connection holding `k` with the path `/<path>` (query kept, `Authorization`
   removed, `Host` `<client>.node`), full duplex, streamed both ways, without a timeout of its own
   (the caller ends it). No ready holder within the hold time (10 s): 503 with
   `X-Node-Forward-Error: no-key` (a 503 of the holder itself has no such header); a bad or missing
   key 400; upgrades are not forwarded (400). The proxy vouches for nothing: the holder treats a
   forwarded request as any other and authenticates the caller itself (the service's own secret).
   Metric `proxy_node_forwards_total{node, status}`.
12. Several proxies. Every instance of a service connects to every proxy it may be reached through
   (the proxy of its server over the internal listener, the others as a remote node, 9.; nodex:
   `NODE_URL` lists them separated by spaces, its own proxy first), so each
   proxy knows every key of the client by itself and forwards with no help of the mesh; keys are
   never passed between proxies. The bus is carried on one connection only (the proxy of the
   instance's server): the mesh delivers the messages to the others, a second bus stream would
   deliver each twice.
   The listener's header timeout is cleared on the hijacked connection; the pings (30 s) detect a
   node gone without closing, the node reconnects after a lost connection (nodex: up to 5 s).
