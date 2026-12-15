#!/usr/bin/env bash
# The tests inside the Playwright container of `pc e2e` (scripts/e2e.py): trust the dev certificates
# of /certs, install the dependencies when package.json or package-lock.json changed, run
# `playwright test` with the arguments.
#
# The certificates are the self-signed ones of the dev balancer: Chromium trusts each as a trusted
# peer ("P") in the user's NSS database, WebKit and Node (NODE_EXTRA_CA_CERTS) through the system
# store. Playwright's Firefox reads neither.
set -euo pipefail
shopt -s nullglob
certs=(/certs/*.crt)
if [ ${#certs[@]} -gt 0 ]; then
  db=sql:$HOME/.pki/nssdb
  mkdir -p "$HOME/.pki/nssdb"
  [ -f "$HOME/.pki/nssdb/cert9.db" ] || certutil -d "$db" -N --empty-password
  for cert in "${certs[@]}"; do
    name=$(basename "$cert" .crt)
    certutil -d "$db" -A -t "P,," -n "$name" -i "$cert"
    cp "$cert" "/usr/local/share/ca-certificates/dev-$name.crt"
  done
  update-ca-certificates >/dev/null 2>&1
fi
stamp=$(cat package.json package-lock.json 2>/dev/null | sha256sum)
if [ "$(cat node_modules/.stamp 2>/dev/null)" != "$stamp" ]; then
  npm install --no-audit --no-fund --loglevel=error
  echo "$stamp" > node_modules/.stamp
fi
exec npx playwright test "$@"
