#!/usr/bin/env bash
set -euo pipefail
source "$HATCH_HOOK_RUNTIME"

ssh_lxc() {
  ssh -i "$HOME/.ssh/id_ed25519" -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new \
      -o ProxyCommand="$HOME/workspace/bin/ssh-tunnel-proxy.py %h %p" \
      -o BatchMode=yes -o ConnectTimeout=20 root@{{LXC_TAILNET_IP}} "$@"
}

STATE_FILE="$HATCH_HOOK_STATE_DIR/seen.txt"
mkdir -p "$HATCH_HOOK_STATE_DIR"
touch "$STATE_FILE"

if [ "${HATCH_HOOK_DRY_RUN:-0}" = "1" ]; then
  if result="$(ssh_lxc 'cd /var/lib/mizuki-discord && { [ -s events.jsonl ] && echo events.jsonl; ls events.pending.*.jsonl 2>/dev/null; } || true' 2>/dev/null)"; then
    if [ -n "$result" ]; then
      log "dry run: pending present" "{\"files\": $(printf '%s\n' "$result" | jq -R . | jq -s -c .)}"
    else
      log "dry run: no pending discord events" '{}'
    fi
  else
    log "dry run: ssh to discord lxc failed" '{}'
  fi
  silent "dry run"
fi

# Fallback only: a persistent responder normally claims events within seconds.
# Wake a worker only if events sit unclaimed for 45+ seconds.
if ! result="$(ssh_lxc 'cd /var/lib/mizuki-discord && if [ -s events.jsonl ]; then mv events.jsonl "events.pending.$(date +%s%N).jsonl"; fi; for f in events.pending.*.jsonl; do [ -e "$f" ] || continue; echo "FILE:$f"; cat "$f"; done' 2>/dev/null)"; then
  log "ssh to discord lxc failed" '{}'
  silent "ssh failed"
fi

if [ -z "$result" ]; then
  : > "$STATE_FILE"
  silent "no pending discord events"
fi

now="$(date +%s)"
events_json="$(printf '%s\n' "$result" | grep -v '^FILE:' | jq -s -c .)"
oldest_ts="$(printf '%s' "$events_json" | jq '[.[].ts] | min // 0' | cut -d. -f1)"
age=$((now - oldest_ts))

if [ "$age" -lt 45 ]; then
  silent "pending younger than 45s, responder handling"
fi

wake_files=""
new_state=""
current_files="$(printf '%s\n' "$result" | grep '^FILE:' | sed 's/^FILE://')"

while IFS= read -r f; do
  [ -n "$f" ] || continue
  seen_at="$(awk -v f="$f" '$1==f {print $2}' "$STATE_FILE" | tail -1)"
  if [ -z "$seen_at" ] || [ $((now - seen_at)) -ge 90 ]; then
    wake_files="${wake_files}${f}"$'\n'
    new_state="${new_state}${f} ${now}"$'\n'
  else
    new_state="${new_state}${f} ${seen_at}"$'\n'
  fi
done <<< "$current_files"

printf '%s' "$new_state" > "$STATE_FILE"

if [ -n "$wake_files" ]; then
  files_json="$(printf '%s' "$wake_files" | grep -v '^$' | jq -R . | jq -s -c .)"
  wake "discord events unclaimed for ${age}s, fallback" "{\"pending_files\": $files_json, \"events\": $events_json}"
else
  silent "fallback already woken, waiting on worker"
fi