#!/bin/sh
# Starts Korvena Edge in its container: keeps one access token in the state volume, checks the
# device file and the licence, then serves the playground and API (every call is still checked).
set -e
if [ -z "$KORVENA_EDGE_TOKEN" ]; then
  if [ ! -s /state/token ]; then
    python3 -c 'import secrets; print(secrets.token_urlsafe(24))' > /state/token
    chmod 600 /state/token
  fi
  KORVENA_EDGE_TOKEN="$(cat /state/token)"
  export KORVENA_EDGE_TOKEN
fi
if [ -z "$KORVENA_EDGE_MODEL" ]; then
  KORVENA_EDGE_MODEL="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("model") or "qwen3.5:2b")' "$KORVENA_EDGE_DEVICE")"
  export KORVENA_EDGE_MODEL
fi
python3 -m korvena_edge check --device "$KORVENA_EDGE_DEVICE"
echo "Korvena Edge is starting with model $KORVENA_EDGE_MODEL."
echo "  Playground:  http://127.0.0.1:${KORVENA_EDGE_PUBLISHED_PORT:-8700} on the server (from your computer: ssh -L 8700:127.0.0.1:8700 you@<server-address>)"
echo "  Token:       $KORVENA_EDGE_TOKEN"
exec python3 -m korvena_edge serve
