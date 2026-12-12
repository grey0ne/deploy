# deploy

Shared deploy/dev tooling (`github.com/grey0ne/deploy`, formerly `django-deploy`) for projects built from independent components — Django backend, FastAPI backend, Go backend, Next.js frontend, client-side spa built into the Go backend — in any combination. Used as a git submodule at `<project>/deploy` by several projects — keep everything project-agnostic; project specifics come from `deploy.json` and env vars.

## Expected host project layout

```
<project>/
  django_backend/   Django project (pyproject.toml, install-dependencies.sh for apt deps)   if "django" in deploy.json
  fastapi_backend/  FastAPI app with pyproject.toml (default fastapi.packages)              if "fastapi"
  go_backend/       Go module, main package ./cmd/server by default                         if "go"
  nextjs_frontend/  Next.js app                                                             if "nextjs"
  web_frontend/     client-side app (spa.dir): npm run dev in dev, built into the backend image  if "spa"
  deploy/           this repo
  deploy.json       required: enabled components, routing paths, optional services (see README.md, schema in deploy.schema.json)
  environment/      env.base (committed), env.dev, env.prod (secrets), version
  infrascripts/     optional *.sh run as root on the production server by initinfra / `dc infrascripts`
  custom_scripts/   optional project commands: `dc <file name without extension>` (scripts/custom_scripts.py)
```

Deploy credentials shared by all projects (`REGISTRY_USERNAME`/`REGISTRY_PASSWORD`, `SENTRY_RELEASE_TOKEN`, `DO_TOKEN`, `GREYID_ADMIN_TOKEN`, `env_files.DEPLOY_KEYS`) live in `~/environment/env.deploy` (`paths.DEPLOY_ENV_FILE`, overridable by `DEPLOY_ENV_FILE`), loaded by production commands only and never copied to the server. `env.prod` is the runtime environment of the production containers: never tell users to put deploy credentials there.

Never branch on "the stack": every step checks each component on its own (`config.django.enabled`, `config.fastapi.enabled`, `config.go.enabled`, `config.nextjs.enabled`, `config.spa.enabled`, `config.components`, `config.backends`, `config.backend_paths(backend)`). `components` are the services with a production image; `dev_components` adds `spa`, which exists only in dev (in production its build is a stage of the backend image: `go_image.spa_stage`, build context `spa_src` from `commands.spa_build_args`). Paths come from `scripts/constants.py` (`DJANGO_DIR`, `NEXTJS_DIR`, `FASTAPI_BUILD_CONTEXT`, `GO_DIR`). Only `go.ports` publishes TCP ports besides the balancer's 80/443.

Scripts resolve paths relative to this layout and must be run from the project root.

Creating a new project (skeleton, dev, production infrastructure, Sentry, first deploy): follow `NEW_PROJECT.md`.

## Conventions of the host projects

Rules for the code of every project built on this module (copy them into the project's own `CLAUDE.md`, which is what an agent working in the project reads):

- JavaScript is always enabled in the browser. Pages may depend on it (htmx, form auto-submit, client-side widgets); never add `<noscript>` fallbacks or keep extra controls (submit buttons, links) only for visitors without JS.

## Contents

- `dc` — main CLI: a `python3.15` script (macOS system `python3` is too old) that calls `scripts/cli.py`. Every command is one `Command` in `cli.COMMANDS` with its handler (`module:function`), the environment it loads (`dev`: env.base + env.dev, `prod`: optional `~/environment/env.deploy` + env.base + env.prod, each + optional `.env`; `None`), whether it uses the dev compose files (regenerated first — production commands never do) and a required component. docker compose is reached only through the subcommands listed in `cli.COMPOSE_SUBCOMMANDS` (logs, ps, run, exec, build, restart, stop, down, pull; with the generated dev compose file); an unknown command is an error, never passed on. Add a command there, never in shell scripts.
- `pc` — wrapper meant to be copied to `/usr/local/bin/pc` (runs `./deploy/dc`).
- `docker/` — `Dockerfile.django{dev,prod}`, `Dockerfile.nextjs{dev,prod}`, `Dockerfile.spadev`, `Dockerfile.devcontainer`. FastAPI and Go Dockerfiles are generated from `deploy.json` by `scripts/compose/fastapi_image.py` / `scripts/compose/go_image.py` into `compose/generated/`.
- `compose/generated/` — dev and balancer compose files, generated from `deploy.json` (gitignored, never edit). `COMPOSE_PROFILES` is deprecated in favour of `deploy.json` `services.*.enabled`.
- `scripts/` — Python deploy tooling (stdlib only, run with host `python3.15`):
  - `cli.py` — command registry, dispatch and error reporting (no traceback for config/env errors, exit code of a failed subprocess)
  - `custom_scripts.py` — project commands: each file of `<project>/custom_scripts/` (not `.`/`_`-prefixed) is `dc <name>`, listed by `dc help` under "Project"; header comments `dc-description:` and `dc-env: dev|prod|none` (default none); `.py` runs with the interpreter of `dc`, `.sh` with bash, others must be executable; run from the project root with the remaining args, the exit code passes through. Commands of this module always win: a script with the same name is refused. Project scripts stay in the project, never here
  - `dev_env.py` — a missing env.dev is created before every dev command (`cli.execute`): a copy of `environment/env.dev.example`, else defaults from env.base and deploy.json read directly (it runs before the environment is loaded: never import `constants` / `deploy_config` there); keep its hosts and account names in sync with `dev_shared.py` / `compose/services.py`; mode 0600
  - `env_files.py` — parses and loads the env files once per run (quotes, `export`, `$VAR`; `~` is expanded in `constants.py`); warns about `DEPLOY_KEYS` left in env.prod
  - `paths.py` — project layout paths (importable before the environment is loaded); `errors.py` — `EnvConfigError`
  - `constants.py` — `Environment` dataclass built from env vars on import (`project_env`), so modules needing it are imported by `cli` after the env files are loaded
  - `dev_commands.py` — dev commands over `docker compose` (project and balancer), tmux, dev database dump/restore
  - `git_commands.py` — commands with `env=None` (`updatesubmodules`); must not import `constants`
  - `prod_tools.py` — one-off production commands over ssh (database dump/restore, logs, `execprod`: a command in the production image of the project's backend — `manage.py`, the Go binary or the command itself, the backend named first when there are several; `listprodcommands`: `manage.py help --commands`, go_utils `app help` or the names in an older binary's unknown-command error)
  - `commands.py` — production balancer setup (the proxy image is built locally and pushed like the project images), certificate check, image builds, S3 backup commands
  - `deploy_config.py` — loads and validates `deploy.json` into per-component configs (`get_deploy_config()`)
  - `dev_shared.py` — the dev Postgres and MinIO shared by all projects (`dev-postgres`, `dev-minio` on devnet, compose `devshared`, `services.build_dev_shared_compose`): `dc up` starts them and creates the project's role + database and MinIO user (`<name>`, `<name>_minio`, policy over `<name>-*`) when missing, as the superuser (`docker exec`: psql `\gexec`, `mc admin`); rewrites env.dev hosts still pointing at the former per-project containers. Their accounts are made by `dc up`, never by the containers' env
  - fixtures (`dev_commands.load_fixtures`, `dc load_fixtures`): `<project>/fixtures/*.json` (`{"tables": [{"table", "rows"}]}`, backend-independent) mounted at `/fixtures` with `FIXTURES_DEV=1` into each backend's loader — go: `go build` + `app load_fixtures` (go_utils `fixtures.Command`; exit 2 = unknown command = not implemented), django: `manage.py load_fixtures` from django_utils (probed with `manage.py help load_fixtures`); none implementing is an error naming how to add it, some missing a warning. Keep the format and the SQL of go_utils and django_utils identical
  - `dev_balancer.py` — dev certificates, `/etc/hosts`, project proxy config for the shared balancer; `ensure_dev_balancer` (run by `dc up`) repairs only what is missing or outdated (certificates expiring within `CERT_RENEW_BEFORE_DAYS` or not covering the domain are regenerated, stale keychain copies removed) and validates a changed config with `proxy -check` before writing it (atomically); the proxy applies it and reloads changed certificates by itself
  - `compose/` — compose generation: `services.py` (service definitions + image constants), `fastapi_image.py` (FastAPI Dockerfiles + uvicorn command), `go_image.py` (Go Dockerfiles: air in dev, static binary on Alpine in production), `renderer.py`, `generate.py`, `yaml_dump.py`
  - `deploy_production.py` — check registry config → registry login → plan the proxy image (`proxy_image.py`) → bump version → build images of enabled components and the proxy (only when the plan says so) (`--platform linux/amd64`; Next.js gets the Sentry source map settings as build args and `SENTRY_RELEASE_TOKEN` as a build secret, and is skipped when the local image's source fingerprint label matches — `nextjs_image.py`) → push to registry → git commit version + Sentry release → collectstatic to S3 (Django) → render prod compose → copy to server → roll out a new `PROXY_VERSION` (`commands.ensure_balancer`; a server still on nginx is never switched automatically) → migrate each backend → `docker stack` update, then (converged only) the stack's cleanup (`cleanup.py`) → proxy config validated on the server and moved into `/app/balancer/sites/` → wait for valid certificates (`certprod`)
  - `cleanup.py` — after a converged `update_swarm`: the stack's stopped containers (Swarm task history pins each old image version, so `docker image prune` frees nothing) and the images of the stack's repositories / used by those containers, `docker rmi` refusing the ones in use. Scoped to the stack label and its image prefix: the server is shared
  - `server_logs.py` — `logrotation` (also run by `initinfra`): a python3 script run on the server (stdlib; `DEPLOY_SERVER_ROOT` for the tests) for journald, logrotate (installed when missing; btmp/wtmp `maxsize`) and Docker's default log rotation in daemon.json (merged, `dockerd --validate`). Idempotent, never restarts Docker. The containers' rotation itself comes from the compose files (`services.PROD_LOGGING`, every prod service and the balancer)
  - `remove_production.py` — `removeprod`: one bash script over ssh removes the proxy site file, the stack (waits for its containers), `prod.yml`/env files and the project images (exact repositories `<prefix>-<component>`); keeps the database, S3, `backend_data` and the balancer
  - `proxy_version.py` — comparison of the running and the current balancer image (`x.y.z` tags): upgrade only, configs checked with the newer one
  - `swarm_progress.py` — progress of the swarm update: the stack is deployed detached and its changed services are polled over ssh (one line per state change, task errors once, converged after `STABLE_SECONDS`), because `docker stack deploy --detach=false` output is unreadable without a TTY
  - `proxy_image.py` — the balancer image of `PROXY_VERSION` is built and pushed only when its build inputs (Dockerfile, go.mod, go.sum, *.go) differ from the fingerprint label of the published tag (read with `docker buildx imagetools inspect`); a published tag with another fingerprint stops the deploy (missing `PROXY_VERSION` bump). Keep `build_files` in sync with what `proxy/Dockerfile` copies
  - `nextjs_image.py` — fingerprint of the production Next.js build (context files git sees incl. submodules and `.env.*`, the Dockerfile and its `.dockerignore`, build args, NEXT_PUBLIC_* except the version), stored as the `deploy.source-fingerprint` image label: unchanged sources reuse the local image, whose Sentry release stays the version it was built with (`deploy.version` label). A file that changes the build but is ignored by git must not be sent to the context either (`docker/Dockerfile.nextjsprod.dockerignore`)
  - `docker_compose.py` — writes the prod swarm compose file (via `compose/renderer.py`)
  - `proxy/configuration.py` — the project's proxy sites (dev: certificate files, prod: ACME) composed from the enabled components, one YAML file per project
  - `do_init.py` — DigitalOcean droplet / managed Postgres provisioning; `droplet_choice.py` — the interactive choice of the droplet (existing or new from the template) before anything is created; `dns_records.py` — the zone of a (sub)domain and the plan for its A records (keep / create / repoint after a confirmation)
  - `db_user.py` — `dbuser` (also run by `initinfra`): the project's own Postgres role, owner of its database, granted in SQL as the cluster admin (`doadmin`, credentials from the DigitalOcean API, never stored) in a postgres container on the server over ssh; secrets on stdin, the password only as a SCRAM verifier; the role gets `CONNECTION LIMIT` from deploy.json `database.connection_limit` (default 10: the cluster's slots are shared by every project). Projects must never use `doadmin` as `DATABASE_USER`.
  - `greyid_client.py` — `greyidclient` (also run by `initinfra`): the project's confidential OAuth client `PROJECT_NAME` at Grey ID through its admin API (`POST /api/clients`, bearer `GREYID_ADMIN_TOKEN`), only when the project uses Grey ID (deploy.json `greyid.enabled`, default: a `GREYID_CLIENT_ID` line in env.prod) and env.prod has no `GREYID_CLIENT_SECRET`; writes both into env.prod. Never changes an existing client (409: the secret is rotated by hand in id.grey.one/admin/). Its own urllib call, because `http_request.request` drops error bodies
  - `spaces.py` — `spaces` (also run by `initinfra`): the project's Spaces buckets (the `S3_*_BUCKET` values of env.prod, each `PROJECT_NAME-…`, private) created through the S3 API with a temporary full-access key `deploy-tmp-<project>` (DO API `/v2/spaces/keys`; deleted in `finally`, leftovers by the next run), and, when env.prod has no `S3_ACCESS_KEY_ID`, the project's key `PROJECT_NAME` with `readwrite` grants on those buckets, written into env.prod. Never changes an existing key (the API changes names only). Stdlib SigV4 (`sign_v4`, pinned to the AWS documentation's examples in the tests); never touch buckets not named after the project
  - `server.py` — the production server for ssh/scp and the https checks: `PROJECT_DOMAIN`, or, while the local resolver does not know it yet (a negative answer cached before the record existed), the address from public DNS over HTTPS with `HostKeyAlias=PROJECT_DOMAIN` (the host key is still the domain's). Use `ssh_command()` / `scp_command()` / `https_error()`, never `root@{project_domain}` directly; nothing is stored (a saved IP could go stale). `initinfra` asks public DNS too, so it does not poison the local cache itself
  - `infra_scripts.py` — `infrascripts` (also run by `initinfra` on the chosen droplet): the project's `infrascripts/*.sh` in name order, each over ssh to `bash -s` with `PROJECT_NAME`/`PROJECT_DOMAIN` exported; the first failure stops. Project-specific server preparation stays in the project, never in this repo; scripts must be idempotent and touch only what their project needs (the server is shared)
  - `s3_*.py` — S3 backup/restore/dev bucket helpers (boto3)
- `proxy/` — the reverse proxy (Go, see `proxy/README.md`): TLS (Let's Encrypt via autocert or certificate files), routing by domain and path prefix, YAML site files of a directory, config and certificate changes applied without a restart, a tunnel that exposes chosen local dev sites on public domains of the production proxy (`tunnel_server` / `tunnel_client`, yamux over one TLS connection). `go test ./...` in `proxy/` (also run by its Dockerfile). Bump `PROXY_VERSION` in `scripts/compose/services.py` with every change (deployprod refuses to republish a version from other sources): dev rebuilds only a missing tag, production pushes `<registry>/<namespace>/deploy-proxy:<version>` once per version and `deployprod` restarts the balancer only when it runs an older version (`scripts/proxy_version.py`; the balancer is shared, so a project with an older submodule never downgrades it — `dc up` keeps a newer dev balancer the same way, `deploybalancer` refuses, and configs are checked with the running newer image).
- `tests/` — `python3.15 -m unittest discover deploy/tests` from the project root (stdlib only; the proxy config test runs `go run` when Go is installed).

## Image versions

Image tags are pinned in several places — when bumping, update all of them:
- `docker/Dockerfile.*` (`FROM`; the Django ones take `ARG PYTHON_IMAGE` whose default must equal `DEFAULT_DJANGO_PYTHON` in `scripts/deploy_config.py`, overridden by `deploy.json` `django.python`)
- `scripts/compose/fastapi_image.py` — `PYTHON_IMAGE` for the generated FastAPI Dockerfiles
- `scripts/compose/go_image.py` — `GO_IMAGE`, `GO_RUNTIME_IMAGE`, `AIR_VERSION` for the generated Go Dockerfiles, `SPA_NODE_IMAGE` (equal to `docker/Dockerfile.spadev`)
- `scripts/compose/services.py` — `*_IMAGE` constants (postgres, redis, centrifugo, minio) used for dev and prod
- `dc` (postgres image used for dump/restore)
- `proxy/Dockerfile` (Go and Alpine) and `proxy/go.mod` — bump `PROXY_VERSION` after changing them

The Python version in the django/fastapi Dockerfiles and `Dockerfile.devcontainer` must satisfy the host projects' `pyproject.toml`. Postgres major version must match the prod managed DB (`PG_VERSION` in `scripts/constants.py`). Changes here affect every project that uses this submodule.

## Dev environment notes

- Dev compose bind-mounts `<project>/nextjs_frontend` → `/app` (nextjs), `<project>/django_backend` → `/app/src` (django), each `fastapi.packages` dir → `/deps/<pkg>` (fastapi), `<project>/go_backend` → `/app/src` (go) and `spa.dir` → `/app` with `node_modules` as a volume (spa). `node_modules` therefore lives on the host but must be installed from inside the Linux container (`dc rebuild` does this).
- Containers are named `${PROJECT_NAME}-<service>` and join the `${PROJECT_NAME}` network plus the shared `devnet` used by the balancer. Shared by all projects on devnet: `proxy` (balancer), `dev-postgres`, `dev-minio`.
