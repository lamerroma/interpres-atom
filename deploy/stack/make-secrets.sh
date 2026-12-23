#!/bin/sh
# Create the gateway tokens for the lab stack in ./secrets (never in Git).
# Prints no token.  Refuses to overwrite existing secrets: delete ./secrets
# first to rotate, then `docker compose up -d --force-recreate`.
set -eu
cd "$(dirname "$0")"
if [ -e secrets ]; then
  echo "secrets/ already exists; remove it to create new tokens" >&2
  exit 1
fi
umask 077
mkdir secrets
python3 - <<'PY'
import json, secrets
ia = secrets.token_urlsafe(32)
dt = secrets.token_urlsafe(32)
pg = secrets.token_urlsafe(32)
with open("secrets/interpres_gateway_token", "w") as f:
    f.write(ia + "\n")
with open("secrets/docutranslate_gateway_token", "w") as f:
    f.write(dt + "\n")
with open("secrets/polyglot_gateway_token", "w") as f:
    f.write(pg + "\n")
# Interpres-Atom: text + its v1 document engines (PDF, TXT...); DocuTranslate:
# documents only; Polyglot (experimental, compose.polyglot.yaml): text only
with open("secrets/gateway_clients.json", "w") as f:
    json.dump([{"name": "interpres", "token": ia, "kinds": ["text", "file"]},
               {"name": "docutranslate", "token": dt, "kinds": ["file"]},
               {"name": "polyglot", "token": pg, "kinds": ["text"]}], f)
with open("secrets/gateway_monitor_token", "w") as f:
    f.write(secrets.token_urlsafe(32) + "\n")
PY
# Compose bind-mounts file secrets with their host mode and owner, and the
# services run as non-root users: the files must be readable inside the
# containers.  The directory stays 0700, so other host users cannot read them.
chmod 0444 secrets/*
chmod 0700 secrets
echo "Secrets created in $(pwd)/secrets"
