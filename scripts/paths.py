"""Paths of the host project layout (no environment needed, safe to import first)."""
import os

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DEPLOY_DIR = os.path.join(PROJECT_DIR, 'deploy')
ENV_DIR = os.path.join(PROJECT_DIR, 'environment')
# Component directories (see deploy_config.py); FastAPI images are built from the project
# root with fastapi.packages as the only paths sent to the build.
DJANGO_DIR = os.path.join(PROJECT_DIR, 'django_backend')
FASTAPI_BUILD_CONTEXT = PROJECT_DIR
# Go backend: a Go module (go.mod) built into a single binary.
GO_DIR = os.path.join(PROJECT_DIR, 'go_backend')
NEXTJS_DIR = os.path.join(PROJECT_DIR, 'nextjs_frontend')
# Django runtime data (media etc.) on the host; kept as backend_data for existing deployments.
DJANGO_DATA_DIR = os.path.join(PROJECT_DIR, 'backend_data')
COMPOSE_DIR = os.path.join(DEPLOY_DIR, 'compose')
GENERATED_COMPOSE_DIR = os.path.join(COMPOSE_DIR, 'generated')
BACKUP_DIR = os.path.join(PROJECT_DIR, 'backup')
VERSION_FILE = os.path.join(ENV_DIR, 'version')
# Optional shell scripts that prepare the production server for the project (infra_scripts.py).
INFRA_SCRIPTS_DIR = os.path.join(PROJECT_DIR, 'infrascripts')
BASE_ENV_FILE = os.path.join(ENV_DIR, 'env.base')
PROD_ENV_FILE = os.path.join(ENV_DIR, 'env.prod')
DEV_ENV_FILE = os.path.join(ENV_DIR, 'env.dev')
# The environment of the program of deploy.json "remote" (pc deployremote): all of it goes to its
# machine, nothing of env.prod does.
REMOTE_ENV_FILE = os.path.join(ENV_DIR, 'env.remote')
# Optional local overrides, applied last in both environments.
LOCAL_ENV_FILE = os.path.join(PROJECT_DIR, '.env')
# Credentials of the deploy machine, shared by every project (registry, Sentry release token,
# DigitalOcean token). Loaded by production commands only, before the project files, and never
# copied to the server. DEPLOY_ENV_FILE in the shell points to another file.
DEPLOY_ENV_FILE = os.path.expanduser(os.environ.get('DEPLOY_ENV_FILE') or '~/environment/env.deploy')
