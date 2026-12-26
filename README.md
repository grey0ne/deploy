# deploy

Dev and production tooling — docker compose, images, the shared reverse proxy (`proxy/`, Go), Docker Swarm
deploy — for projects built from independent components: a **Django**, **FastAPI** or **Go**
backend and a **Next.js** frontend or a client-side **spa** (Vite, …) built into the Go backend, in
any combination.

This repo is used as a git submodule at `deploy/` in each project. Everything here is
project-agnostic; a project describes itself in `deploy.json` and `environment/`.

## Setup

Prerequisites on the host: Docker, `python3.15` (`dc` and the scripts use only the standard library).

```bash
git submodule add git@github.com:grey0ne/deploy.git deploy
sudo cp deploy/pc /usr/local/bin/pc     # `pc <command>` = `./deploy/dc <command>` from the project root
```

Then add `deploy.json` and `environment/` (below) and run `pc up`. A complete walkthrough for a new
project, including production infrastructure and Sentry, is in [NEW_PROJECT.md](NEW_PROJECT.md).

**Renamed from `django-deploy`.** GitHub redirects the old URL, but update existing projects:

```bash
git config -f .gitmodules submodule.deploy.url git@github.com:grey0ne/deploy.git
git submodule sync deploy
```

## Project layout

```
<project>/
  deploy/            this repo (submodule)
  deploy.json        enabled components and services (required; schema: deploy/deploy.schema.json)
  environment/       env.base + version (committed), env.dev, env.prod (secrets, not committed)
  django_backend/    Django project: pyproject.toml, install-dependencies.sh       (if "django")
  fastapi_backend/   FastAPI app with a pyproject.toml (default fastapi.packages)  (if "fastapi")
  go_backend/        Go module (go.mod), main package ./cmd/server by default      (if "go")
  nextjs_frontend/   Next.js app                                                   (if "nextjs")
  web_frontend/      client-side app, package.json (default spa.dir)               (if "spa")
  backend_data/      Django runtime data in dev (name kept for existing deployments)
  infrascripts/      optional *.sh run as root on the production server (initinfra, pc infrascripts)
  custom_scripts/    optional project commands, run as `pc <name>` (below)
```

| File | Purpose |
|---|---|
| `environment/env.base` | Shared project settings: `PROJECT_NAME`, `PROJECT_DOMAIN`; `REGISTRY_HOSTNAME` (`ghcr.io`) and `REGISTRY_NAMESPACE` (`grey0ne`) only to override the defaults |
| `environment/env.dev` | Development secrets and overrides; created by the first dev command when missing (a copy of `env.dev.example`, else defaults from `env.base` and `deploy.json`) |
| `environment/env.prod` | Production secrets of the project — copied to the server as the containers' environment |
| `environment/env.remote` | Only with deploy.json `remote`: the environment of the program `pc deployremote` installs on a machine outside the server (below); env.prod never reaches it |
| `environment/version` | Release version, bumped and committed by `deployprod`; `deployprod --no-bump` deploys it as it is and commits nothing (greyci: the change's author bumps it) |
| `~/environment/env.deploy` | Deploy credentials of this machine, shared by all projects (below); not part of the project |

### Deploy credentials

Credentials that only the deploy machine needs live outside the project, in
`~/environment/env.deploy` (another path: `DEPLOY_ENV_FILE` in the shell). Production commands
load it first, before `env.base` / `env.prod`, and it is never copied to the server, so the
containers do not get these tokens. Development commands do not load it.

```
REGISTRY_USERNAME=<GitHub user>
REGISTRY_PASSWORD=<GitHub token with write:packages>
SENTRY_RELEASE_TOKEN=<Sentry organization token>
DO_TOKEN=<DigitalOcean API token (custom scopes: also spaces_key create/read/delete for `pc spaces`)>
GREYID_ADMIN_TOKEN=<token of the Grey ID admin API: an administrator's personal token from https://id.grey.one/tokens>
DO_KEY_FINGERPRINT=<SSH key of new droplets>   # optional, not a secret
```

The file is optional (`deployprod` stops at the registry check without it). A value in
`env.prod` overrides it; `REGISTRY_*`, `SENTRY_RELEASE_TOKEN`, `DO_TOKEN` or `GREYID_ADMIN_TOKEN` left in `env.prod` are
reported on every production command, because env.prod reaches the containers. Moving them:
`mkdir -p ~/environment && chmod 700 ~/environment`, move the lines from `environment/env.prod`
into `~/environment/env.deploy`, `chmod 600 ~/environment/env.deploy`.

## deploy.json

A component is enabled when its section is present (`"enabled": false` switches it off without
deleting it). Every step — dev compose, image builds, migrations, tests, proxy routing,
production deploy — runs for each enabled component on its own.

Django + Next.js:

```json
{
  "django": { "worker_count": 2 },
  "nextjs": {},
  "services": { "celery": { "enabled": false }, "centrifugo": { "enabled": false } },
  "dev": { "postgres": { "enabled": true }, "minio": { "enabled": true } }
}
```

FastAPI + Next.js:

```json
{
  "fastapi": {
    "app": "main:app",
    "paths": ["api", "health"],
    "migrate_command": "alembic -c alembic.ini upgrade head"
  },
  "nextjs": {},
  "dev": { "postgres": { "enabled": true } }
}
```

FastAPI only (all traffic goes to FastAPI), with a shared package installed first:

```json
{
  "fastapi": { "packages": ["shared", "fastapi_backend"], "app": "main:create_app", "factory": true }
}
```

Go with a client-side app (Vite dev server in dev, the build embedded into the Go binary in
production):

```json
{
  "go": { "paths": ["api", "health", "login", "complete", "logout"], "migrate_command": "app migrate" },
  "spa": { "build_output": "internal/web/dist" },
  "dev": { "postgres": { "enabled": true } }
}
```

Go + Next.js, with TCP ports served by the Go binary itself (here a mail server):

```json
{
  "go": {
    "paths": ["api", "health"],
    "ports": [25, 993],
    "tls_certs": true,
    "migrate_command": "app migrate"
  },
  "nextjs": {},
  "dev": { "postgres": { "enabled": true } }
}
```

Django + FastAPI + Next.js:

```json
{
  "django": { "paths": ["admin", "api", "static"] },
  "fastapi": { "app": "main:app", "paths": ["v1", "ws"] },
  "nextjs": { "backend": "django" },
  "default_backend": "django"
}
```

### Components

`django`:

| Field | Meaning |
|---|---|
| `worker_count` | gunicorn workers in production (falls back to `DJANGO_WORKER_COUNT`, then 2). |
| `python` | Exact Python version of the dev and production images, e.g. `"3.13.12"` for dependencies that do not support the default (`DEFAULT_DJANGO_PYTHON` in `scripts/deploy_config.py`) yet. |
| `paths` | First path segments the proxy routes to Django; default `admin`, `api`, `idp`, `login`, `complete`, `static`, `s`. |

`fastapi`:

| Field | Meaning |
|---|---|
| `app` (required) | uvicorn import string, e.g. `main:app`. |
| `packages` | Directories with a `pyproject.toml`, installed in this order; default `["fastapi_backend"]`. Their third-party `[project] dependencies` (plus the `dev` extra in dev) are written to `compose/generated/fastapi-requirements.{dev,prod}.txt` and installed in a layer before the sources are copied, so a code change reuses it and only a dependency change reinstalls; the packages then go in with `--no-deps` (dev: editable, mounted into the container, so `pc test` finds tools from the `dev` extra). The pip cache is a BuildKit cache mount, not part of the image. A package with dynamic dependencies falls back to `pip install <pkg>` with dependencies after copying it. |
| `app_dir` | Package used as the working directory / import root; defaults to the last package. |
| `factory` | `app` is an application factory (`uvicorn --factory`). |
| `paths` | First path segments the proxy routes to FastAPI (streamed responses, WebSocket upgrade); default `api`, `ws`, `health`, `docs`, `openapi.json`. |
| `worker_count` | uvicorn workers in production (falls back to `FASTAPI_WORKER_COUNT`, then 2). |
| `docker_socket` | Mount `/var/run/docker.sock` into the FastAPI container (dev and prod). |
| `apt_packages` | Debian packages installed into the FastAPI image. |
| `migrate_command` | Run by `pc migrate` and on `deployprod`. |

The FastAPI Dockerfiles are generated from these settings into
`deploy/compose/generated/Dockerfile.fastapi{dev,prod}`, with a matching `.dockerignore` that
sends only `packages` to the build.

`go`:

| Field | Meaning |
|---|---|
| `paths` | First path segments the proxy routes to the Go HTTP server, which listens on port 8080; default `api`, `health`. |
| `main` | Main package built into the binary, relative to `go_backend/`; default `./cmd/server`. |
| `ports` | Raw TCP ports served by the binary itself instead of HTTP through the proxy (SMTP, IMAP, …): `25` or `"2525:25"` (`published:target`). With `transport` `"http"` dev publishes them on the host, production on the node in host mode (the server sees the real client addresses). With `"node"` the balancer serves them (`proxy/README.md`, *Ports*): it publishes them (the union of every project's, registered in `<sites dir>/<project>.ports`; a change restarts the balancer once) and carries each connection to a node, which accepts it with go_utils `nodex.ListenTCP` (client address and TLS parameters included). The object form `{"port": 993, "target": 993, "tls": true}` makes the balancer terminate TLS from the first byte, `{"port": 25, "protocol": "smtp"}` makes it greet and terminate STARTTLS (both with the certificate of `PROJECT_DOMAIN`; the node then needs no certificate). `80` and `443` belong to the balancer. |
| `migrate_command` | Run by `pc migrate` and on `deployprod`. `app` is the binary: in production `/usr/local/bin/app`, in dev `go run <main>` on the mounted source, e.g. `"app migrate"`. With go_utils `db.Service` it is the only place migrations run in production (`serve` refuses pending ones); the dev container gets `DATABASE_MIGRATE_ON_START=true`, so dev `serve` applies them itself. |
| `tls_certs` | Mount the certificate of `PROJECT_DOMAIN` read-only at `/certs` for TLS on the `ports`. Dev: the dev balancer certificate (`TLS_CERT_FILE`, `TLS_KEY_FILE`). Production: the Let's Encrypt cache of the proxy (`TLS_ACME_CACHE_DIR`, `TLS_DOMAIN`): the file named after the domain holds the private key and the certificate chain, renewed by the proxy; the binary should reread it (e.g. on every handshake or periodically). |
| `transport` | How the balancer reaches the HTTP server: `"http"` (default: an upstream on the container's port) or `"node"`: the service connects to the balancer itself (go_utils `nodex`, used by `httpx.Serve`; `proxy/NODES.md`) and needs no port. The container gets `NODE_URL` (`http://proxy:7070/node`, the token is `BUS_TOKEN`, generated like the bus's) and `NODE_READY_FILE`, the routes become `node: PROJECT_NAME`, the project's proxy file gets its client even without `bus.enabled`; in production a healthcheck on the ready file, a 30 s stop grace period and `start-first` updates (`stop-first` with `ports`): the new node serves before the old one drains. The first deploy with `"node"` uploads the proxy file before the stack update. A busx client then uses the node connection too. Not with `nextjs.backend` `go` (Next.js calls the port). |

`deployprod` refuses unformatted Go code before it bumps the version: `gofmt -l` (of the build
image's Go) over the tracked `.go` files of `go_backend/`, except `vendor/` and `testdata/`. Fix with
`cd go_backend && gofmt -w .` and commit.

`deployprod` deletes the old versions of the project's images in ghcr.io, keeping the newest 10
(`pc cleanregistry [--dry-run] [--keep N]` does it alone); `REGISTRY_PASSWORD` needs the
`delete:packages` scope for it.

The Go Dockerfiles are generated into `deploy/compose/generated/Dockerfile.go{dev,prod}` (build
context `go_backend/`). Dev: the source is mounted at `/app/src` and rebuilt by `air` on every
change, the module and build caches live in the `<name>-go-mod` / `<name>-go-cache` volumes.
Production: a static binary (`CGO_ENABLED=0`) on Alpine with CA certificates and time zones.
`pc test` runs `go test ./...` (see *Tests*), `pc go <args>` runs the binary in dev and `pc execprod <args>` in the
production image.

`nextjs`:

| Field | Meaning |
|---|---|
| `backend` | Backend for server-side requests (`BACKEND_INTERNAL_URL`) and `pc generatetypes`; required when several backends are enabled, otherwise the only backend. |

`spa` — a client-side web app (Vite, …) served by a backend. In dev it runs `npm run dev` in its
own container `<name>-spa`; production has **no spa service**: the backend image builds it.

| Field | Meaning |
|---|---|
| `backend` | Backend whose production image embeds the build; only `go` for now. Default: the only such backend. |
| `dir` | Directory of the client, relative to the project root; default `web_frontend`. |
| `build_output` | Required. Directory inside the backend (`go_backend/<build_output>`) replaced by the build before `go build`, e.g. `internal/web/dist` for `//go:embed`. |
| `port` | Port of the dev server in its container; default `5173`. |

Contract of the client:

- `npm run dev` listens on `$HOST:$PORT` (the container sets `HOST=0.0.0.0`, `PORT`) and accepts
  the host `$PUBLIC_DOMAIN`; its HMR WebSocket goes through the balancer: `wss://$PUBLIC_DOMAIN:443`.
  The container gets no env files (no server secrets in the client).
- `npm run build` writes into `$SPA_OUT_DIR` when it is set (`/out` in the image build).
- `package-lock.json` is committed (`npm ci`), `.dockerignore` lists `node_modules` (the host's
  packages must not reach the build). `deployprod` checks both before bumping the version.
- `node_modules` of the dev container is a volume (`<name>-spa-node-modules`, Linux binaries);
  `npm install` runs on every start. The host may keep its own `node_modules` for the editor.

The Go production Dockerfile then has a Node stage (`--platform=$BUILDPLATFORM`, the output is
platform independent) fed by the build context `spa_src`; `pc test` and migrations are unchanged.
`spa` and `nextjs` cannot both be enabled.

Top level:

| Field | Meaning |
|---|---|
| `default_backend` | Serves extra domains and, without `nextjs`, all paths not routed to the other backends. Required when several backends are enabled. |
| `bus.enabled` | The message bus of the balancer (`proxy/README.md`, *Message bus*): the backends get `BUS_URL` (`ws://proxy:7070/bus`) and `BUS_TOKEN` (generated once into `env.dev` / `env.prod` by `pc up` / `deployprod`), the project's proxy file gets the client `PROJECT_NAME` (the token's SHA-256 only) with the channels `PROJECT_NAME.*`; other projects' channels are refused. Go: `busx` of go_utils. Default `false`. Use it for notifications between instances, never the database (LISTEN/NOTIFY). |
| `database.connection_limit` | Connections the project's database role may hold in the shared production cluster (`CONNECTION LIMIT`, applied by `pc dbuser`); default `10`, `-1` for no limit. Keep the apps' pools well below it (deploys briefly run old and new containers and the migration together). |
| `greyid` | The project's OAuth client at Grey ID, created by `pc greyidclient` (and `initinfra`): `enabled` (default: when `env.prod` has a `GREYID_CLIENT_ID` line), `redirect_paths` (default `["/complete/greyid/"]`: Django social-auth, money, odaq; e.g. `["/auth/greyid/callback"]`) on `PROJECT_DOMAIN`. |
| `max_body_size` | The largest request body of the application sites in the proxy (dev and prod), e.g. `"100m"`; default `"50000k"`. A larger request is answered 413 before it reaches the backend. |
| `services` | Optional production (and dev) services: `celery` (requires `django`), `centrifugo`; `redis` is added when either is enabled. |
| `containers` | Extra ready-made containers of the project, by name (see *Extra containers*). |
| `s3` | The project's S3 buckets: `{"buckets": ["media", {"name": "private", "prod_bucket": "<older name>"}]}` — `<name>-media` etc., handed to the backends as `S3_MEDIA_BUCKET` (dev: with `S3_ENDPOINT_URL`, `S3_ACCESS_KEY_ID`, `S3_SECRET_KEY` of the shared MinIO; production: the backends' default endpoint, the keys from env.prod), created by `pc up` (dev MinIO) and `pc spaces` (Spaces). env.prod keeps only the keys. |
| `dev` | Local-only services: `postgres`, `minio`. Both default to enabled when `django` is enabled (`minio` also with `s3`), disabled otherwise. They are shared by every project (see *Shared dev Postgres and MinIO*). |

Invalid values, overlapping `paths` of two backends, a missing `nextjs.backend` /
`default_backend` or celery without Django stop every `dc` command with a readable message.

### A component in one environment (`environments`)

Every component section takes `"environments": ["dev"]` or `["prod"]` (default: both). It is for a
rewrite of a project: the new component runs in dev while production keeps the old ones, and both
live in `main`:

```json
{
  "django": { "worker_count": 4, "environments": ["prod"] },
  "nextjs": { "environments": ["prod"] },
  "go":     { "migrate_command": "app migrate", "environments": ["dev"] }
}
```

`pc up` and the other dev commands see only `go` (it serves every path, as the only backend
without Next.js); `pc deployprod` builds and deploys only `django` and `nextjs`. The switch is
one change: drop the old sections and the `environments` of the new one (a service of the old
components takes `environments` too: `"services": {"celery": {"enabled": true, "environments": ["prod"]}}`); `pc deployprod` removes
the services of the dropped components from the stack (`docker stack deploy --prune`). The command's environment
comes from `DEPLOY_ENV`, set when its env files are loaded (commands that load none are dev).

### Extra containers

`containers.<name>` runs a ready-made image in dev and production, configured entirely here: deploy
knows nothing about what it runs (a database of the project, an exporter, a worker of another
language). Example (the metrics project):

```json
"containers": {
  "victoriametrics": {
    "image": "victoriametrics/victoria-metrics:v1.157.0",
    "command": ["-storageDataPath=/storage", "-retentionPeriod=12", "-promscrape.config=/config/scrape.yml",
                "-promscrape.configCheckInterval=1m"],
    "volumes": { "data": "/storage" },
    "files": { "victoriametrics": "/config" },
    "port": 8428,
    "url_env": "VICTORIAMETRICS_URL",
    "stop_grace_period": "30s"
  }
}
```

| Field | Meaning |
|---|---|
| `image` | Required, with a pinned tag or digest (`:latest` and no tag are refused). |
| `command` | Arguments of the image's entrypoint, a list. Values are literal (`$` is escaped for compose). |
| `environment` | Variables, an object of strings. |
| `env_files` | `true`: the project's env files (`env.base` + `env.dev` / `env.prod`) too — secrets included; default `false`. |
| `volumes` | Persistent data: name → path in the container. Dev: the docker volume `<project>-<name>-<volume>`; production: the host directory `/app/<project>/<name>/<volume>` (made by `deployprod`, never emptied; back it up yourself). |
| `files` | Project directories mounted read-only: `"dir"` → path in the container. Dev mounts them directly; `deployprod` copies them to `/app/<project>/<name>/files/<dir>` and renames each file into that directory (atomic per file, stale ones removed); the directory itself is never replaced, since the running container's bind mount holds it. The container is not restarted: it must re-read them itself. |
| `port` | Its internal HTTP port. Never published or routed by the proxy. |
| `url_env` | With `port`: the backends (and celery) get `http://<project>-<name>:<port>` in this variable. |
| `stop_grace_period` | Time between SIGTERM and SIGKILL, e.g. `"30s"`. |

The container's host is `<project>-<name>` on the project's network (dev: `app` and `devnet`;
production: `prodnet`); `pc logs <name>` / `pc logsprod <name>` show its logs. Names of the
generated services (`django`, `go`, `redis`, …) cannot be used.

### Routing

- Each enabled backend gets a proxy route for its `paths` (whole path segments: `api` matches `/api` and `/api/…`, not `/apix`).
- `/` goes to Next.js when it is enabled; in dev to the spa dev server when `spa` is enabled (the
  backend gets only its `paths` there, so list every backend prefix: `api`, `login`, …); otherwise
  (and for spa in production) to `default_backend` (a single backend gets all traffic).
- Extra domains (`EXTRA_DOMAINS`) send all traffic to `default_backend`.
- With Django, `media.<domain>` serves MinIO in dev.

### Fixtures

Dev data lives in `<project>/fixtures/*.json`, backend-independent: rows of Postgres tables.

```json
{"tables": [
  {"table": "banks", "rows": [{"id": "0b6b…0001", "name": "Kaspi Bank"}]},
  {"table": "accounts", "rows": [{"id": "…", "bank_id": "0b6b…0001", "currency": "KZT"}]}
]}
```

`pc load_fixtures [file.json ...]` (all files in name order by default) runs the loader of every
backend in its dev container, with `fixtures/` mounted at `/fixtures` and `FIXTURES_DEV=1` (the
loaders refuse to write without it). Each row is upserted by its table's primary key, which it must
contain, so loading again updates instead of duplicating; only the columns it names are written
(the rest keep defaults or values); values are JSON as Postgres reads them into the column type
(`json_populate_recordset`). Tables go in the order listed (referenced ones first); unknown tables
or columns fail; everything loads in one transaction, then serial/identity sequences move past the
explicit ids. Rows go straight into the tables (no Django `save()` or signals).

A backend implements the loader once, from the shared libraries; the command says which backend
does not:

- Go: `"load_fixtures": fixtures.Command(openPool)` in `app.Main` (`github.com/grey0ne/go_utils/fixtures`);
  an unknown command exits with 2 (`app.ExitUnknownCommand`), which `pc load_fixtures` reports as not implemented.
- Django: `'django_utils'` in `INSTALLED_APPS` (its `manage.py load_fixtures`).
- FastAPI: no loader yet.

The schema must be migrated first (`pc migrate`, or the backend migrates at start).

### Shared dev Postgres and MinIO

Like the balancer, dev Postgres and MinIO run once for all projects: the containers `dev-postgres`
and `dev-minio` on `devnet` (compose project `devshared`, `pc shared <compose args>`, volumes
`dev-postgres-data` / `dev-minio-data`). `pc up` starts the ones `deploy.json` `dev` enables and
creates the project's accounts when missing, as the superuser (`scripts/dev_shared.py`):

- Postgres: the role `<name>` with the password `<name>` and the databases it owns: `<name>` (the
  dev data) and `<name>_test` (the tests', see *Tests*); the container's port is published on
  `127.0.0.1:55432` only, for tests run on the host;
- MinIO: the user `<name>_minio` (secret `<name>_minio`) allowed only on the buckets `<name>-*`, and
  the buckets of `deploy.json` `s3` (and those env.dev still names, `S3_*_BUCKET=<name>-…`), like
  `pc spaces` does in production.

env.dev: `DATABASE_HOST=dev-postgres` (+ `DATABASE_USER`/`DATABASE_PASSWORD`/`DATABASE_NAME=<name>`),
`S3_ENDPOINT_URL=http://dev-minio:9000`. Projects from before still pointing at `<name>-postgres` /
`http://<name>-minio:9000` get those two lines rewritten by `pc up`; their former containers are
removed (`--remove-orphans`), their volumes `<name>-postgres-data` / `<name>-minio-data` stay
(`docker volume rm` them once unneeded): the shared accounts start empty.

### Tests

The same in every project: tests that need Postgres use the project's own test database
`<name>_test` in the shared dev Postgres (owner: the role `<name>`, made with its dev database by
`pc up`, `pc test` and `pc testdb`), never the dev data and never a container of their own.
The test code reads it from `TEST_DATABASE_URL` (Go: go_utils `dbtest`, a schema per test, dropped
when it ends; without the variable the database tests are skipped).

```bash
pc test                                   # every backend in its dev container
pc test ./internal/web -run TestImport    # Go: packages and flags instead of ./...
TEST_DATABASE_URL=$(pc testdb) go -C go_backend test ./...   # on the host, from the project root
```

`pc test` passes `TEST_DATABASE_URL=postgres://<name>:<name>@dev-postgres:5432/<name>_test` and,
for Go, `GOWORK=off` (a local `go.work` names sibling checkouts the container does not mount).
`pc testdb` starts the shared Postgres when needed and prints
`postgres://<name>:<name>@localhost:55432/<name>_test?sslmode=disable` (only the URL on stdout).
A project's README and CLAUDE.md point here instead of describing a database of their own.

### Frontend ↔ backend

The Next.js service gets `BACKEND_INTERNAL_URL` (`http://${PROJECT_NAME}-django:8000`,
`http://${PROJECT_NAME}-fastapi:8080` or `http://${PROJECT_NAME}-go:8080`, per `nextjs.backend`) for server-side API requests. The
frontend (and `next_utils`) does not know which backend framework is used; compatibility is
defined by the HTTP API only (`/api/openapi.json`, auth cookies and endpoints).

## Commands

Run from the project root as `pc <command>` (or `./deploy/dc <command>`; `pc help` lists them).
Development commands create a missing `env.dev` (a copy of `environment/env.dev.example` when the project has one, else defaults: `PROJECT_DOMAIN=dev.<domain>`, the shared dev Postgres/MinIO accounts `pc up` creates when deploy.json enables them, a random `DJANGO_SECRET_KEY` for Django; mode 0600), load `env.base` + `env.dev` and regenerate the dev compose files first;
production commands load `~/environment/env.deploy` + `env.base` + `env.prod` and never touch the
dev files (`.env` is applied last in both). Anything that is not a command below goes to `docker compose` with the dev compose
file (`pc logs -f fastapi`, `pc run --rm -T nextjs npm ci`, …).

The frontend production build is checked with `pc run --rm -T nextjs npm run build`. Do not set
`NODE_ENV` in `env.dev`: Next.js sets it itself (`next dev` → `development`, `next build` →
`production`), and an external `NODE_ENV=development` makes `next build` fail while prerendering
`/_global-error` (`Cannot read properties of null (reading 'useContext')`).

Development:

| Command | What it does |
|---|---|
| `up` | Start the dev balancer and the project. First fixes only what is missing or outdated: dev certificates (generated and trusted; regenerated when they expire within 14 days or do not cover the domain), `/etc/hosts` entries, the `devnet` network, the proxy image and the project's proxy config `$PROXY_CONFIG_DIR/<project>.yaml` (default `~/proxy_configs`; validated with `proxy -check` together with all other projects' configs, then applied by the running proxy without a restart). `sudo` is asked only when a certificate or hosts entry must be added. `pc up --skip-certs` leaves certificates and `/etc/hosts` alone, so it never needs `sudo` (non-interactive runs, agents); existing certificates keep working, missing ones are reported. The project's images are built on every start (`--build`: from the cache when nothing changed), so a new `GO_IMAGE` or changed dependencies reach the containers without `pc rebuild`. |
| `logs`, `ps`, `run`, `exec`, `build`, `restart`, `stop`, `down`, `pull` | docker compose with the generated dev compose file (`cli.COMPOSE_SUBCOMMANDS`). Only these: an unknown command is an error, never passed to docker compose. |
| `rebuild` | Rebuild images of all enabled components and restart. For Next.js it **deletes `package-lock.json`** and `node_modules` and runs `npm install`; to keep the lock file use `pc build <component>` and `pc run --rm -T nextjs npm ci`. |
| `migrate` | Django `migrate` and/or `fastapi.migrate_command`. |
| `test [args]` | The tests of each enabled backend in its dev container (`pytest`, `go test ./...`; arguments replace Go's `./...` or follow `pytest`) against `<name>_test` (see *Tests*). |
| `testdb` | Creates `<name>_test` when missing and prints its URL for tests on the host: `TEST_DATABASE_URL=$(pc testdb) go -C go_backend test ./...`. |
| `generatetypes` | OpenAPI types from `nextjs.backend` into `nextjs_frontend/api/apiTypes.ts`. |
| `sh <service>` | bash in a running container. |
| `tmux` | tmux session with the logs of the balancer and every component. |
| `proxy …` | `docker compose` for the shared balancer (`pc proxy logs -f proxy`). |
| `gencerts`, `updateproxy` | Regenerate all dev certificates (+ `/etc/hosts`); validate and write the balancer config. Usually not needed: `up` does both when required. The proxy picks up changed certificates and configs by itself. |
| `django …`, `format`, `devsuperuser <name>` | Django only: `manage.py`, isort + black, a superuser with password `devpass`. |
| `updatesubmodules` | `git submodule update --init --recursive --remote`. |

Data:

| Command | What it does |
|---|---|
| `dumpdev`, `restoredev` | The project's database in the shared dev Postgres to / from `backup/<project>dev.sql`. |
| `greyiddevclient` | The dev OAuth client at Grey ID: when the project uses Grey ID (deploy.json `greyid.enabled`, else a `GREYID_CLIENT_ID` line in `env.dev` or `env.prod`) and `env.dev` has no `GREYID_CLIENT_SECRET`, creates `PROJECT_NAME_dev` (named "PROJECT_NAME (dev)") with the redirect URIs on the dev `PROJECT_DOMAIN` + `greyid.redirect_paths` and writes `GREYID_CLIENT_ID` / `GREYID_CLIENT_SECRET` into `env.dev`; the token `GREYID_ADMIN_TOKEN` is read from `~/environment/env.deploy`. The secret is never printed; recreate the dev containers (`pc up`) to use it. `--rotate`: a new secret of the existing client (a leaked one, or an env.dev that lost it), written the same way. |
| `e2e` | The browser tests of `e2e/` (see *Browser tests*): `pc e2e [playwright test args]`. |
| `load_fixtures` | Dev data from `fixtures/*.json` (or the named files) through every backend that implements loading (see *Fixtures*); says which ones do not. |
| `shared` | docker compose of the shared dev Postgres and MinIO: `pc shared logs -f postgres`. |
| `dumpprod`, `restoreprod <db> <file>` | Production Postgres to `backup/<project>.sql` / from a file. |
| `sqlprod [--db <database>] [--csv] ["<SQL>"]` | Read-only SQL in the production cluster as its admin (`doadmin`, credentials from the DigitalOcean API, never stored), so every role, database and session is visible: `pg_stat_activity`, locks, sizes, `pg_stat_statements`, any project's tables (`--db`; default `DATABASE_NAME`). The SQL is the argument or stdin (`pc sqlprod < query.sql`); psql runs on the server with `ON_ERROR_STOP` (an error exits 3), `--csv` for machine-readable output. Every session is read only with a 30 s statement timeout — a guard against mistakes, not a boundary: change data through migrations or `pc dbuser`, never here. |
| `dbconnections [--csv]` | Who holds the production cluster's connection slots: `max_connections` and the reserved ones, each login role's connections (and applications) against its `CONNECTION LIMIT`, sessions in a transaction or a query for over a minute, the DigitalOcean connection pools (PgBouncer). Start here when a project cannot connect (`too many connections`, `remaining connection slots are reserved`). |
| `s3backupdev`, `s3restoredev`, `s3backupprod`, `s3restoreprod`, `s3createdevbucket` | S3 files to / from a local directory; create the dev bucket. |

Production:

| Command | What it does |
|---|---|
| `deployprod` | Bump the version, build and push images of enabled components and, when its sources changed, of the proxy (`linux/amd64`), render the Swarm compose, migrate each backend, update the stack, upload the proxy config (validated on the server) and wait until every domain serves a valid certificate. A new `PROXY_VERSION` is rolled out first. After the stack converged, its stopped containers (Swarm task history) and the image versions only they used are removed — never another project's, never a running version (`scripts/cleanup.py`). Every production service logs with rotation (json-file, 50 MB × 3). |
| `logrotation` | Log size limits of the production server, idempotent: journald `SystemMaxUse=500M`; logrotate installed when missing, `maxsize 100M` for btmp/wtmp; Docker's default json-file rotation merged into `/etc/docker/daemon.json` (checked with `dockerd --validate`, applied at the next Docker restart: Docker is never restarted, the server is shared). Also run by `initinfra`. |
| `removeprod [--yes]` | Remove the project runtime from the server: the proxy sites (the domains stop being served), the Swarm stack, `prod.yml` and the env files of `/app/<project>`, the project images. The database, S3, `/app/<project>/backend_data`, the shared balancer and the images in the registry are kept, so `deployprod` brings the project back. Asks for the project name unless `--yes`. |
| `infrascripts` | Run the project's `infrascripts/*.sh` as root on the production server, in name order, over ssh (`bash -s`, `PROJECT_NAME` and `PROJECT_DOMAIN` exported); the first failure stops. For server preparation only this project needs (e.g. the host MTA off port 25 for a mail server). The server is shared: scripts touch only what the project needs and must be idempotent. Also run by `initinfra` on the chosen droplet. |
| `spaces` | The project's DigitalOcean Spaces: creates the missing buckets of `deploy.json` `s3` (and of the `S3_*_BUCKET` variables an older `env.prod` still has; named `PROJECT_NAME-…`, private, region of `S3_ENDPOINT_URL`, default `ams3`) with a temporary full-access key (deleted afterwards), and, when `env.prod` has no `S3_ACCESS_KEY_ID`, the key `PROJECT_NAME` with `readwrite` on these buckets only, written into `env.prod` as `S3_ACCESS_KEY_ID` / `S3_SECRET_KEY`. An existing key is only checked (grants cannot be changed). Needs `DO_TOKEN` with the `spaces_key` scopes. Also run by `initinfra`. |
| `greyidclient` | The project's OAuth client at Grey ID: when the project uses Grey ID and `env.prod` has no `GREYID_CLIENT_SECRET`, creates the confidential client `PROJECT_NAME` with the redirect URIs `https://PROJECT_DOMAIN` + `greyid.redirect_paths` through the Grey ID admin API (`GREYID_ADMIN_TOKEN`; `GREYID_API_URL`, default `https://id.grey.one`) and writes `GREYID_CLIENT_ID` / `GREYID_CLIENT_SECRET` into `env.prod` (then `deployprod`). An existing client is not changed unless asked: `--rotate` issues a new secret (`POST /api/clients/<id>/secret`; the old one stops working at once, so `deployprod` right after) and writes it into `env.prod`. The secret is never printed. Also run by `initinfra`. |
| `dbuser` | The project's own database user in the cluster: creates `DATABASE_USER` (default the project name) with a new password, makes it the owner of `DATABASE_NAME` and of its objects, revokes the other roles' access, sets the role's connection limit (`database.connection_limit`), writes `DATABASE_*` into `env.prod` (then `deployprod`). SQL runs on the server as the cluster admin read from the DigitalOcean API. Moves a project off `doadmin`; idempotent. Also run by `initinfra`. |
| `certprod` | Check that every production domain serves a valid certificate (the proxy issues and renews them). |
| `initprod`, `deploybalancer` | Set up Docker and the balancer on the server; build and push the proxy image unless the registry already has it from the same sources, (re)start the production proxy. |
| `execprod [<backend>] …` | One-off command in the production image of the project's backend: `manage.py …` (Django), the binary (Go), the given command (FastAPI); with several backends the first argument names one. |
| `listprodcommands` | The commands `execprod` runs in each backend (`manage.py help --commands`, go_utils `app help`; FastAPI has no list). |
| `logsprod <service>` | `docker service logs` of a production service. |

### Browser tests (`pc e2e`)

`pc e2e [playwright test args]` runs the project's Playwright tests of `<project>/e2e/` the same way
in every project (`scripts/e2e.py`): in a container of Playwright's image, the version pinned
exactly in `e2e/package.json` (nothing installed on the host), with NSS's certutil added
(`docker/Dockerfile.playwright`, built once per version as `deploy-playwright:v<version>`). The
dependencies live in the volume `<PROJECT_NAME>-e2e-node-modules`, installed again when
`package.json` or `package-lock.json` changes.

- `E2E_BASE_URL` chooses the site (default `https://PROJECT_DOMAIN` of env.dev). On the dev site every
  dev domain of the project is the host's balancer (`--add-host …:host-gateway`), and its dev
  certificates are trusted inside the container (`scripts/e2e/container.sh`): Chromium (the user's
  NSS database) and WebKit (the system store) check the certificate as the host's browsers do, Node
  — the tests' own requests — through `NODE_EXTRA_CA_CERTS`. Playwright's Firefox reads no store but
  its own profile: keep `ignoreHTTPSErrors: dev` for the firefox project only. A production URL
  (`E2E_BASE_URL=https://example.com pc e2e --grep @smoke`) runs without the dev hosts and certificates.
- The project's own preparation is `e2e/prepare.sh` (optional): bash from the project root before the
  tests, with `E2E_BASE_URL` and `E2E_DEV` (`1` on the dev site) exported — dev sessions
  (`pc go dev-session …`), fixtures, a reset of the tests' data. Each line it prints to stdout is a
  variable for the tests, `E2E_<NAME>=<value>`; anything else goes to stderr.
- The tests get `E2E_BASE_URL`, `E2E_DEV`, `CI` and every `E2E_*` variable of the environment
  (env.dev, the shell) and of `prepare.sh`.

### Project commands (`custom_scripts/`)

Each file of `<project>/custom_scripts/` is a command of `dc`, named after the file without its
extension, and `pc help` lists it under "Project". Files starting with `.` or `_` are skipped
(helpers). The first lines may declare, as comments (`#`, `//` or `--`):

```python
# dc-description: Compare the upstream protocol with the pinned version
# dc-env: dev            # dev | prod | none (default): env files loaded before the run
```

`.py` runs with the interpreter of `dc` (python3.15, standard library), `.sh` with bash, anything
else must be executable with a shebang. The script runs from the project root with the remaining
arguments (`pc protocol status --verbose`); its exit code is the exit code of `dc`. `dc-env: prod`
also loads the deploy credentials, like every production command. A script cannot replace a
command of this module: `pc help` marks such a name as not runnable.

### A new domain that does not resolve yet

Right after `initinfra` creates the A record, the deploy machine's resolver may still answer "no
such host" for a while (a negative answer cached before the record existed; macOS keeps it for the
zone's minimum TTL). Production commands then take the address from public DNS over HTTPS
(Cloudflare, Google) and connect by IP with `HostKeyAlias=<domain>`, so ssh still checks the
server's key against the domain's `known_hosts` entry; the certificate check connects there with
the domain's name (SNI). A warning says so. Nothing is stored. To clear the local cache instead:
`sudo dscacheutil -flushcache; sudo killall -HUP mDNSResponder`.

## Reverse proxy

`proxy/` is the balancer of dev and production (see `proxy/README.md`): TLS termination, routing
by domain and path prefix, WebSocket and streamed responses, gzip, request body limits. Every
project writes one YAML file with its sites into the shared config directory; the proxy
applies config and certificate changes without a restart, and a broken file of one project
never affects the others. In production it gets and renews Let's Encrypt certificates itself
(http-01 / tls-alpn-01), so there is no certbot and no reload.

In dev the image `deploy-proxy:<PROXY_VERSION>` is built by `pc up` when the tag is missing. For
production it is built locally (`linux/amd64`) and pushed with the project images as
`<REGISTRY_HOSTNAME>/<REGISTRY_NAMESPACE>/deploy-proxy:<PROXY_VERSION>`: no project name, so the
projects of one namespace share the balancer image. It is built and pushed **only when its sources
changed**: the build inputs (`Dockerfile`, `go.mod`, `go.sum`, `*.go`) are fingerprinted into the
label `deploy.source-fingerprint`, and `deployprod` / `deploybalancer` first read the label of the
published tag from the registry (after the login, before the version bump). The same fingerprint:
nothing is built or pushed; a missing tag, an image published before the label or an unreachable
registry: build (a local image with the fingerprint is reused) and push; another fingerprint under
the same version stops the deploy — `proxy/` changed without a `PROXY_VERSION` bump. Bump `PROXY_VERSION` with every change of
`proxy/`; `deployprod` then rolls the new version out when the balancer runs an older one. The
balancer is shared, so it is never downgraded: a project with an older deploy submodule keeps a
newer running balancer (and validates its config with it), `deploybalancer` refuses, and `pc up`
keeps a newer dev balancer.

The proxy can also expose chosen local dev sites on public domains of the production proxy
through a tunnel the dev proxy keeps open (`tunnel_server` / `tunnel_client` sections, see
`proxy/README.md`).

### Switching a server from nginx

The balancer is shared by every project on the server, so `deployprod` does not switch it:
it pushes the proxy image, uploads the project's config to `/app/balancer/sites/` and nginx
keeps serving. Once every project on the server has deployed with this deploy version, run
`pc deploybalancer` once: it removes the nginx service (`--prune`), starts the proxy with
host-mode ports (the real client addresses reach the backends) and drops the certbot cron.
The proxy requests new certificates on its first start; the old certbot files are not used.
In dev, `pc up` replaces the `nginx` container; projects with an older deploy submodule are
not served by the proxy until they update it.

## Server metrics (`hostmetrics/`)

`hostmetrics` exports the metrics of the server and of its containers in the Prometheus text
format: CPU, memory, load, filesystems, disks and network of the host (`node_*`, the names of
node_exporter) and CPU, memory, IO, network and processes of every running container with its
stack and service (`container_*`, the names of cAdvisor). It reads the host's `/proc`, `/sys`
(cgroups v2), its filesystems and `/var/lib/docker/containers/*/config.v2.json`, all read-only —
no Docker socket. One per node (stack `hostmetrics`, global mode) on `prodnet`, port 9100, never
routed by the proxy; the metrics project scrapes `hostmetrics:9100`.

It also serves the containers' logs: `POST /logs` returns what Docker's json-file driver wrote
since a cursor the reader sends (the inode and offset per container; the rotated `-json.log.1`, `.2`
are followed, the parts of a split line joined), each message with its container, service and
stack. hostmetrics keeps no state and knows no destination: the metrics project reads it every few
seconds, keeps the cursor and stores the messages, as it scrapes the metrics.

Like the balancer it is shared by every project of the server: `deployprod` builds and pushes
`<registry>/<namespace>/deploy-hostmetrics:<HOSTMETRICS_VERSION>` once per version and starts or
upgrades the stack when the server runs none or an older one (never a downgrade). Production only:
`pc up` does not start it. Bump `HOSTMETRICS_VERSION` (`scripts/hostmetrics.py`) with every change of
`hostmetrics/`.

## Compose generation

Compose files are generated under `deploy/compose/generated/` (gitignored, never edited) from
`deploy.json`; development commands do it before they run. By hand:

```bash
./deploy/dc generate_compose
```

The production `prod.yml` is generated during `deployprod` and copied to the server.

## Upgrading from the `stack` layout

Older projects had `"stack": "django_nextjs"` / `"fastapi"` and `backend/` / `spa/`
directories; such a deploy.json is rejected with a pointer here. Update the `deploy` and
`next_utils` submodules together: `next_utils` requires `BACKEND_INTERNAL_URL`, which only the
component-based deploy provides.

Django + Next.js (`"stack": "django_nextjs"`):

1. `git mv backend django_backend`, `git mv spa nextjs_frontend`. Submodules inside them move
   too (`django_backend/django_utils`, `nextjs_frontend/next_utils`); check `.gitmodules` and
   run `git submodule sync`.
2. deploy.json: remove `"stack"`, keep `"django"` and add `"nextjs": {}`. Custom Django URL
   prefixes outside the defaults go to `django.paths`.
3. Update paths in CI workflows, `.gitignore`, `.dockerignore`, editor settings and scripts.
4. Next.js: `next_utils` reads the backend URL from `BACKEND_INTERNAL_URL` only;
   `NavigationHeader` has no `showDjangoAdmin` — add `{ url: '/admin/', external: true, needAdmin: true }` to `links`.
5. `pc rebuild`, `pc up`; check the site, then deploy as usual.

FastAPI (`"stack": "fastapi"`):

1. Move the package to `fastapi_backend/`, or list the existing directories in `fastapi.packages`.
   A frontend moves to `nextjs_frontend/`.
2. deploy.json: remove `"stack"`; rename `backend_paths` → `paths`; replace `"frontend": true`
   with a top-level `"nextjs": {}` (FastAPI-only projects need no `nextjs` section).
3. `pc rebuild`, `pc up`.

## Development of this repo

`dc` is a Python script (`scripts/cli.py`): each command is a `Command` entry with its handler,
environment (`dev` / `prod` / `remote`), whether it needs the dev compose files and a required component.
Tests: `python3.15 -m unittest discover deploy/tests` from a project root.

## Remote programs

A project may have a program that runs outside the server — the worker of a CI on a build machine —
declared in deploy.json:

```json
"remote": {"main": "./cmd/worker", "title": "Grey CI Worker", "icon": "go_backend/cmd/worker/icon.svg"}
```

`main` is its package inside `go_backend/`; `title` (default the project's name) and `icon` (a
project-relative SVG or PNG, optional) are what people see of it on macOS: launchd starts it through
an app bundle `<title>.app` in `REMOTE_DIR` whose executable is named `title` too, because macOS
names a background item after its executable (the "can run in the background" notification) and
its bundle (System Settings → Login Items) — a plain `/bin/sh -c …` shows up as "sh". On Linux
`title` is the systemd unit's Description. The program has its own env file,
`environment/env.remote` (not committed; `env.remote.example` next to it): `pc deployremote` loads
env.base + env.remote and never env.prod, so the server's secrets (`DATABASE_*`, `SECRET_KEY`, …)
never reach the machine. Every variable of env.remote but `REMOTE_MACHINE` and `REMOTE_DIR` becomes
the program's environment, with `PROJECT_NAME`, `PROJECT_DOMAIN` of env.base and `PROJECT_VERSION`;
a value both parts need (e.g. `SENTRY_DSN`) is written in both files. The program reaches the project by itself over its public HTTPS (e.g. a duplex HTTP/2
request through the balancer, which passes long streams); the project itself is deployed as usual
by `pc deployprod`.

`pc deployremote` installs it and touches nothing on the server (no stack, proxy file or DNS):

1. gofmt; the machine: `REMOTE_MACHINE` in env.remote — `local` or `user@host` (ssh) —, its directory
   `REMOTE_DIR` (default `~/grey/<project>`) and its platform (`uname -sm`: macOS or Linux, arm64 or
   x86_64);
2. the binary built here for the machine (`CGO_ENABLED=0`), copied as `app` with `env.sh` (the
   variables above as `export NAME='value'`, mode 0600; the version of environment/version, not
   bumped);
3. on macOS the app bundle `<title>.app`: its `Info.plist` (a background app, `LSUIElement`), the
   program `Contents/MacOS/<title>` (a copy of `app`: the process is named after the title and
   Activity Monitor shows the bundle's name and icon), the launcher `Contents/Resources/<title>`
   (`cd REMOTE_DIR && . ./env.sh && exec ./<title>.app/Contents/MacOS/<title>`), the icon made there
   (`sips`, `iconutil`), an ad hoc signature, registered with LaunchServices; the bundle of another
   title is removed;
4. the restart under the machine's supervisor — a launchd agent `one.grey.<project>` on macOS
   (`~/Library/LaunchAgents`, `ProgramArguments`: the bundle's launcher, `AssociatedBundleIdentifiers`), a systemd user unit on Linux (`loginctl enable-linger` so it runs
   without a login) — `/bin/sh -c '. ./env.sh && exec ./app'`, output in `logs/app.log`;
5. the service must still run 5 s later (else the end of its log is shown).

The machine needs no port open: the program only dials out.

Several installations on one machine (e.g. two nodes of different owners): `pc deployremote <name>`
installs the one of `environment/env.remote.<name>` (same format; a name of lower-case letters,
digits and hyphens) — the service `one.grey.<project>.<name>`, `REMOTE_DIR` by default
`~/grey/<project>-<name>`, the title "<title> (<name>)". `pc deployremote` alone is the unnamed one
of env.remote, as before; each is updated by its own command.
