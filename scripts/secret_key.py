"""SECRET_KEY: the one secret of a project's Go backend (go_utils ``secretkey``: keys are derived
from it per purpose — tokens sealed at rest, signatures). Generated once into the env file when it
has none: env.dev before a dev command, env.prod by ``deployprod`` before the env files are copied.
An existing value is never changed: whatever was sealed with it would no longer open.
"""
import os
import secrets

SECRET_VAR = 'SECRET_KEY'


def ensure_secret_key(env_file: str) -> str:
    """SECRET_KEY of the loaded environment, generated into the env file when it has none."""
    value = os.environ.get(SECRET_VAR, '').strip()
    if value:
        return value
    from scripts.helpers import save_env_option
    from scripts.printing import print_status
    # 48 random bytes as 64 characters: go_utils secretkey takes the value's bytes, at least 32
    value = secrets.token_urlsafe(48)
    save_env_option(SECRET_VAR, value, env_file=env_file, create=True)
    print_status(f'Generated {SECRET_VAR} into {os.path.basename(env_file)} (the secret of the Go backend)')
    return value
