#!/bin/sh
# memory_layer hook: sends a coding agent's hook event (JSON on stdin) to the memory_layer
# API and prints the answer, which is already in the agent's hook output format.
#
#   memory-layer-hook.sh session-start   brief of what is known about the user
#   memory-layer-hook.sh prompt          memories near the prompt, and/or save the prompt
#
# Settings come from the Claude Code plugin's options (CLAUDE_PLUGIN_OPTION_*) or, for
# other agents, from MEMORY_LAYER_* environment variables. Each part is off unless its
# switch is "true" (recall at session start defaults to on).
#
# The project is the git repository the agent works in, named by its origin remote
# (github.com/owner/repo: the same on every clone) or, without one, by the repository
# folder's name; MEMORY_LAYER_PROJECT overrides it. Credentials in the remote URL are
# dropped. Memories saved here are kept to that project; see the server's /hooks.
#
# Memory is optional: whatever goes wrong (no curl, API down, bad key), this prints
# nothing and exits 0, so the agent carries on without it.

event="$1"
url="${CLAUDE_PLUGIN_OPTION_API_URL:-${MEMORY_LAYER_API_URL:-}}"
key="${CLAUDE_PLUGIN_OPTION_API_KEY:-${MEMORY_LAYER_API_KEY:-}}"
user="${CLAUDE_PLUGIN_OPTION_USER_ID:-${MEMORY_LAYER_MCP_USER_ID:-}}"
at_start="${CLAUDE_PLUGIN_OPTION_RECALL_AT_START:-${MEMORY_LAYER_RECALL_AT_START:-true}}"
each_prompt="${CLAUDE_PLUGIN_OPTION_RECALL_EACH_PROMPT:-${MEMORY_LAYER_RECALL_EACH_PROMPT:-false}}"
save="${CLAUDE_PLUGIN_OPTION_SAVE_PROMPTS:-${MEMORY_LAYER_SAVE_PROMPTS:-false}}"

[ -n "$url" ] && [ -n "$user" ] || exit 0
command -v curl >/dev/null 2>&1 || exit 0

project="${MEMORY_LAYER_PROJECT:-}"
if [ -z "$project" ] && command -v git >/dev/null 2>&1; then
    dir="${CLAUDE_PROJECT_DIR:-$PWD}"
    remote=$(git -C "$dir" config --get remote.origin.url 2>/dev/null)
    if [ -n "$remote" ]; then
        # scheme://, user:token@, a port, then host:path -> host/path, no .git
        project=$(printf '%s' "$remote" | sed -E \
            -e 's#^[A-Za-z][A-Za-z0-9+.-]*://##' -e 's#^[^@/]*@##' \
            -e 's#:[0-9]+/#/#' -e 's#:#/#' -e 's#\.git$##' -e 's#/+$##')
    else
        top=$(git -C "$dir" rev-parse --show-toplevel 2>/dev/null) && project=$(basename "$top")
    fi
fi

body=$(mktemp 2>/dev/null) || exit 0
trap 'rm -f "$body"' EXIT
cat >"$body"

# POST the event to one endpoint and print the answer. The key reaches curl on stdin
# as a config line, never on its command line, where other users could read it.
post() {
    printf 'header = "Authorization: Bearer %s"\n' "$key" |
        curl --silent --fail --connect-timeout 2 --max-time "$2" --config - \
            --header "Content-Type: application/json" \
            --header "X-Memory-Layer-User-Id: $user" \
            --header "X-Memory-Layer-Project: $project" \
            --data-binary @"$body" "${url%/}/hooks/$1" 2>/dev/null
}

case "$event" in
session-start)
    [ "$at_start" = "true" ] && post session-start 5
    ;;
prompt)
    # Saving answers at once (the server learns from the prompt afterwards), so it
    # goes first and its empty answer is dropped; recall's answer is what is printed.
    [ "$save" = "true" ] && post prompt/save 3 >/dev/null
    [ "$each_prompt" = "true" ] && post prompt 5
    ;;
esac
exit 0
