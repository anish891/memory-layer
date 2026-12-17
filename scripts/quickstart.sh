#!/usr/bin/env bash
# Try memory_layer end to end with no LLM account (DX-004, UX-010): start it, make a key,
# store a fact, find it, see where it came from, forget the user and prove the forget
# against the audit chain. Then open the console with the key it prints.
#
#   make try          (or: scripts/quickstart.sh)
#
# The first run builds the image (a few minutes: it includes CPU-only PyTorch) and the
# first search downloads the embedding model (~130 MB, about half a minute).
set -euo pipefail

url=http://localhost:${API_PORT:-8000}
user="demo:u_$(date +%s)"
step() { printf '\n\033[1m%s\033[0m\n' "$*"; }
fail() { echo "quickstart: $*" >&2; exit 1; }
json() { python3 -c "import json,sys; d=json.load(sys.stdin); print($1)"; }
api() {  # api METHOD PATH [BODY]
  curl -fsS -X "$1" -H "Authorization: Bearer $key" -H 'content-type: application/json' \
    "$url$2" ${3:+-d "$3"}
}

command -v docker >/dev/null || fail "needs Docker"
command -v python3 >/dev/null || fail "needs python3 (only to read JSON replies)"

step "1. Start Postgres and the API"
docker compose up -d --build --wait postgres api

step "2. Make an admin key (printed once; keep it for the console)"
key=$(docker compose exec -T api python -m memory_layer.keys create --name "quickstart-$(date +%s)" \
  --admin | awk '/^    mr_/ {print $1}')
[ -n "$key" ] || fail "the key command printed no key"
echo "   $key"

step "3. Store a fact, with the message it came from"
# A fact you extracted yourself needs no LLM. With one configured, send the messages
# alone and memory_layer extracts the facts and reconciles them with what it knows.
id=$(api POST /memories/add "{\"user_id\": \"$user\", \"facts\": [{\"text\": \"Asha lives in Pune.\",
  \"confidence\": 0.9, \"source_message_id\": \"m1\",
  \"source_excerpt\": \"I moved to Pune last month.\"}]}" | json "d['changes'][0]['memory_id']")
echo "   memory $id for $user"

step "4. Search (the first one loads the embedding model)"
api POST /memories/search "{\"user_id\": \"$user\", \"query\": \"where does she live\"}" \
  | json "'\n'.join(f\"   #{h['rank']} {h['memory']['text']}  score {h['breakdown']['score']:.3f}\" for h in d['hits'])"

step "5. Why it believes that: source, version, audit entries"
api GET "/memories/$id/explain" | json "f\"   source: {d['sources'][0]['source_message_id']!r} ({d['sources'][0]['source_excerpt']!r}), version {d['memory']['version']}\""

step "6. Forget the user and get a receipt"
receipt=$(api POST "/scopes/$user/forget" '{"reason": "quickstart"}')
echo "$receipt" | json "f\"   receipt {d['receipt_id']}: {d['memories_forgotten']} memory forgotten, audit entry #{d['audit_seq']}\""

step "7. Prove the receipt against the hash-chained audit log"
seq=$(echo "$receipt" | json "d['audit_seq']")
head=$(echo "$receipt" | json "d['chain_head']")
api GET "/audit/verify?anchor_seq=$seq&anchor_hash=$head" \
  | json "'   chain intact, receipt matches' if d['ok'] and d['anchor']['matches'] else '   CHECK FAILED'"

step "Next"
cat <<EOF
   Console:  $url/console   (paste the key above)
   API docs: $url/docs
   To extract facts from conversations, set an LLM in .env (MEMORY_LAYER_OPENROUTER_API_KEY,
   Bedrock or a local model: see README) and run: docker compose up -d api
   Stop: docker compose down     (add -v to delete the data too)
EOF
