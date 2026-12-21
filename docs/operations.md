# Operations and failure modes

Everything here was learned the hard way in one night. Read before
"improving" anything.

## Components and where state lives

- LXC: `/opt/mizuki-discord/` (listener.py, claim.py, venv),
  `/var/lib/mizuki-discord/` (events.jsonl queue, outbox.jsonl sends,
  sent.jsonl receipts, rules.json, config.json, attachments/),
  token at `/root/.discord-token` (mode 600, never copied anywhere else).
- Muse VM: `~/workspace/discord/` (dm-log.jsonl, action-requests.jsonl,
  action-done.jsonl), `~/workspace/bin/ssh-tunnel-proxy.py`, two hooks,
  one persistent responder subagent.

## Failure modes

### Hand-rolled gateway client burns tokens
A minimal custom Discord gateway client (custom properties, no
capabilities/client_state) connects, gets READY, then is instantly kicked
(4003) and the token is invalidated (401). Twice. Always use
discord.py-self, which fetches the current user agent, build number, and TLS
fingerprint and holds the session. Pin the version (2.1.0) and upgrade
deliberately.

### Fire-and-forget pipelines lose requests silently
Three separate losses, same root cause:
1. Responder dropped a request with no reply and no log.
2. Logged action requests woke nobody; they sat until a human asked.
3. The first watcher marked requests handled when it woke a worker, so a
   worker that died or half-finished a batch lost the rest forever.

Fixes, all required together: responder must acknowledge + log, never drop;
the action-requests hook detects by completion (no matching-ts done record
means retry every 5 minutes), not by arrival; workers must log every entry
they touch, success or failure, with the exact ts. Backfill done records
when you change the scheme or everything re-fires.

### Stale authorization refusals
Authorization changes happen in Discord chat and land in rules.json, but
prompts and responder memory lag. Result: refusing someone the owner just
approved, citing an earlier stop order. Rules: rules.json is the single
source of truth, re-read it before refusing anyone, owner's latest word
supersedes earlier orders, and post a correction in-channel when a refusal
was wrong.

### Tunnel proxy bulk-upload bug
The SSH ProxyCommand helper set the socket non-blocking then called
sendall, which raises BlockingIOError once the send buffer fills. Small
commands worked; file uploads died. The shipped helper buffers outbound
data and selects on writability. If uploads break again, check there first.
Verify transfers with md5sum on both ends.

### Duplicate delivery
Two workers can race the same request (main chat + hook worker). Mitigations:
claim queue files before composing, check action-done before acting, seed
the hook cooldown state when handling a request manually. A duplicate video
in the group DM is the worst case so far; keep it that way.

### Claiming fixed without verifying
Re-sending the same file and calling it fixed destroys trust fast. Verify
with ffprobe/hashes/frames, and if people say it is still broken, believe
them.

## Day-2 operations

- Respawn the responder: spawn a subagent with docs/responder-prompt.md.
  The discord-events hook covers the gap (45s delay) but is slower and
  dumber. Check it is alive before assuming silence means no messages:
  `journalctl -u mizuki-discord` on the LXC shows queued events; if events
  queue and nothing claims them, the responder is dead.
- Add an authorized user: owner says so in Discord, responder edits
  rules.json `authorized_users` (ID -> name), confirms in channel. Manual
  equivalent: edit the file on the LXC; listener reloads on mtime change.
- Add an accept_all channel: add `"<channel_id>": {"accept_all": true,
  "reply_mode": "ping_or_reply"}` under `channels` in rules.json.
- Listener restart: `systemctl restart mizuki-discord` on the LXC. Brief
  gateway reconnect, queue files persist. Back up listener.py before
  patching it; syntax-check with the venv python before restarting.
- Token rotation: replace /root/.discord-token (mode 600), restart service.
  Never put the token in chat, memory, git, or this repo.
- Logs: `journalctl -u mizuki-discord -f` (LXC), sent.jsonl for send
  receipts, ~/workspace/discord/dm-log.jsonl for conversation bookkeeping.

## Guardrails (non-negotiable)

No credentials or tokens handled for anyone. No deletions on request. No
private data sent anywhere. Owner outranks all authorized users. Connected
account sends always show the owner an approval card. Dangerous actions get
declined with the specific guardrail named, and logged.
