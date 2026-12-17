#!/usr/bin/env bash
# Use a running API container the way a new deployment does (QA-005): make a key with
# the image's own CLI (README quickstart, step 2), then refuse a request without it,
# store a document, find it by search, export the user, forget them and prove the
# forget against the audit chain. Needs no LLM. Run by CI's Image workflow and by
# `make image-smoke`.
#
#   scripts/smoke_image.sh [container name] [base url]
set -euo pipefail

api=${1:-api}
url=${2:-http://localhost:8000}
user="smoke:asha-$(date +%s)"

fail() { echo "smoke: $*" >&2; docker logs --tail 50 "$api" >&2 || true; exit 1; }
json() { python3 -c "import json,sys; d=json.load(sys.stdin); print($1)"; }

key=$(docker exec "$api" python -m memory_layer.keys create --name "smoke-$(date +%s)" --admin \
  | awk '/^    mr_/ {print $1}')
[ -n "$key" ] || fail "the key command printed no key"
auth="Authorization: Bearer $key"
echo "smoke: made an admin key inside the image"

code=$(curl -s -o /dev/null -w '%{http_code}' "$url/scopes")
[ "$code" = 401 ] || fail "a request without a key got $code, not 401"
wrong="mr_$(date +%s)_not-a-key"  # well formed, but no such key
code=$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $wrong" "$url/scopes")
[ "$code" = 401 ] || fail "a request with a wrong key got $code, not 401"
echo "smoke: requests without a valid key get 401"

curl -fsS -H "$auth" -H 'content-type: application/json' "$url/documents" \
  -d "{\"user_id\": \"$user\", \"title\": \"Policy\", \"text\": \"Refunds take 14 days from the return date.\", \"extract_facts\": false}" \
  >/dev/null || fail "storing a document failed"
found=$(curl -fsS -H "$auth" -H 'content-type: application/json' "$url/memories/search" \
  -d "{\"user_id\": \"$user\", \"query\": \"how long do refunds take\", \"chunks_k\": 1}" \
  | json "d['chunks'][0]['chunk']['text']") || fail "search failed"
case "$found" in *"14 days"*) ;; *) fail "search didn't find the document: $found" ;; esac
echo "smoke: a stored document is found by search (the image's embedding model works)"

curl -fsS -H "$auth" "$url/scopes/$user/export?reason=smoke" | tail -n 1 \
  | json "d['type']" | grep -qx end || fail "export didn't end with its end line"
echo "smoke: export streams to its end line"

receipt=$(curl -fsS -H "$auth" -H 'content-type: application/json' \
  "$url/scopes/$user/forget" -d '{"reason": "smoke test"}') || fail "forget failed"
seq=$(echo "$receipt" | json "d['audit_seq']")
head=$(echo "$receipt" | json "d['chain_head']")
verified=$(curl -fsS -H "$auth" "$url/audit/verify?anchor_seq=$seq&anchor_hash=$head" \
  | json "d['ok'] and d['anchor']['matches']") || fail "verify failed"
[ "$verified" = True ] || fail "the audit chain didn't prove the forget receipt"
left=$(curl -fsS -H "$auth" -H 'content-type: application/json' "$url/memories/search" \
  -d "{\"user_id\": \"$user\", \"query\": \"refunds\", \"chunks_k\": 1}" | json "len(d['chunks'])")
[ "$left" = 0 ] || fail "search still finds a forgotten user's document"
echo "smoke: forget erased the user, and the chain proves its receipt"
echo "smoke: ok"
