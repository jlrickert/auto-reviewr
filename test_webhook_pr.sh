#!/usr/bin/env bash
set -euo pipefail

# Simulate a GitHub pull_request webhook against server.py.
#
# Defaults target:
#   http://127.0.0.1:8000/webhooks/github
#   jlrickert/auto-reviewr
#
# If WEBHOOK_SECRET is set, the request is signed with X-Hub-Signature-256.
# If WEBHOOK_SECRET is not set, the request is unsigned and requires the server
# to be running with --allow-unsigned.

WEBHOOK_URL="${WEBHOOK_URL:-http://127.0.0.1:8000/webhooks/github}"
REPO="${REPO:-jlrickert/auto-reviewr}"
ACTION="${ACTION:-opened}"
PR_NUMBER="${PR_NUMBER:-1}"
DRAFT="${DRAFT:-false}"
HEAD_SHA="${HEAD_SHA:-1111111111111111111111111111111111111111}"
SENDER="${SENDER:-local-test}"
DELIVERY_ID="${DELIVERY_ID:-sim-pr-${PR_NUMBER}-$(date +%s)}"
ENV_FILE="${ENV_FILE:-.env}"

if [[ -z "${WEBHOOK_SECRET:-}" && -f "$ENV_FILE" ]]; then
  WEBHOOK_SECRET="$(
    awk -F= '
      /^[[:space:]]*WEBHOOK_SECRET[[:space:]]*=/ {
        value=$0
        sub(/^[^=]*=/, "", value)
        gsub(/^[[:space:]]+|[[:space:]]+$/, "", value)
        gsub(/^["\047]|["\047]$/, "", value)
        print value
        exit
      }
    ' "$ENV_FILE"
  )"
fi

payload="$(
  REPO="$REPO" \
  ACTION="$ACTION" \
  PR_NUMBER="$PR_NUMBER" \
  DRAFT="$DRAFT" \
  HEAD_SHA="$HEAD_SHA" \
  SENDER="$SENDER" \
  python3 - <<'PY'
import json
import os

draft = os.environ["DRAFT"].strip().lower() in {"1", "true", "yes", "on"}
payload = {
    "action": os.environ["ACTION"],
    "number": int(os.environ["PR_NUMBER"]),
    "repository": {
        "full_name": os.environ["REPO"],
    },
    "pull_request": {
        "number": int(os.environ["PR_NUMBER"]),
        "draft": draft,
        "head": {
            "sha": os.environ["HEAD_SHA"],
        },
    },
    "sender": {
        "login": os.environ["SENDER"],
    },
}
print(json.dumps(payload, separators=(",", ":")))
PY
)"

headers=(
  -H "Content-Type: application/json"
  -H "X-GitHub-Event: pull_request"
  -H "X-GitHub-Delivery: $DELIVERY_ID"
)

if [[ -n "${WEBHOOK_SECRET:-}" ]]; then
  if ! command -v openssl >/dev/null 2>&1; then
    echo "WEBHOOK_SECRET is set, but openssl is not available to sign the payload." >&2
    exit 1
  fi
  signature="$(printf '%s' "$payload" | openssl dgst -sha256 -hmac "$WEBHOOK_SECRET" | awk '{print $NF}')"
  headers+=(-H "X-Hub-Signature-256: sha256=$signature")
  echo "Sending signed pull_request.$ACTION webhook to $WEBHOOK_URL"
else
  echo "Sending unsigned pull_request.$ACTION webhook to $WEBHOOK_URL"
  echo "Start server.py with --allow-unsigned, or set WEBHOOK_SECRET to sign this request."
fi

curl -i -X POST "$WEBHOOK_URL" "${headers[@]}" --data-binary "$payload"
