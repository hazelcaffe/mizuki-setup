# Mizuki setup

A reproducible package for "Mizuki": a catgirl-personality Muse with a
full-presence Discord account. She lives in DMs and one group DM, reacts
like a person, takes instructions from the owner (and people the owner
authorizes), and executes cross-platform requests (media generation,
Instagram sends) through a self-healing request pipeline.

Portable to any Muse account: replace the placeholders, follow the steps.

Placeholders used throughout: `{{OWNER_NAME}}`, `{{OWNER_DISCORD_ID}}`,
`{{BOT_DISCORD_ID}}`, `{{LXC_TAILNET_IP}}`, `{{GROUP_DM_CHANNEL_ID}}`.

## Architecture

```
 Discord
    |  gateway (discord.py-self)
    v
 +-----------------------------+        Tailscale + SSH tunnel proxy
 | LXC/VM (owner's network)    | <----------------------------------+
 |  listener.py (systemd)      |                                    |
 |  /var/lib/mizuki-discord/   |                                    |
 |    events.jsonl  (inbound)  |      +-----------------------------+-+
 |    outbox.jsonl  (outbound) |      | Muse VM                     |
 |    rules.json / config.json |      |  persistent responder       |
 |    attachments/             |      |    claim -> reply/react     |
 +-----------------------------+      |  hook: discord-events       |
                                      |    (fallback, 45s)          |
                                      |  hook: discord-action-      |
                                      |    requests (completion-    |
                                      |    tracking, retries)       |
                                      |  ~/workspace/discord/*.jsonl|
                                      +-----------------------------+
```

The listener is deliberately dumb: queue events, download attachments, send
whatever lands in the outbox. All judgment lives in Muse agents. Discord
traffic egresses from the owner's IP because the listener runs on their
network.

## Setup

### 1. Muse account and personality

Copy `personality/SOUL.md` and `personality/IDENTITY.md` to `~/SOUL.md` and
`~/IDENTITY.md` on the Muse VM, replacing `{{OWNER_NAME}}`. Optionally set a
matching avatar. Create `~/workspace/discord/` for logs.

### 2. Tailscale and SSH

Join the Muse VM to the owner's tailnet (Tailscale connector; approve the
auth link; disable key expiry for the device in the admin console). Install
`scripts/ssh-tunnel-proxy.py` at `~/workspace/bin/` (chmod +x). It reads
proxy credentials from `HTTPS_PROXY` at runtime; nothing secret is stored.

SSH to tailnet hosts goes through it, always with the key passed explicitly:

```
ssh -i ~/.ssh/id_ed25519 -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new \
    -o ProxyCommand="$HOME/workspace/bin/ssh-tunnel-proxy.py %h %p" root@{{LXC_TAILNET_IP}}
```

Install Muse's public key (`~/.ssh/id_ed25519.pub`) in root's
authorized_keys on the listener host. First tunnel connection to a new IP
needs owner approval; after that it covers all ports.

### 3. Discord account

Create a Discord user account for Mizuki. Basis: Discord Community
Guidelines (effective 2026-12-12), rule 14: self-bots/user-bots are
acceptable for agentic use, each account associated with a human. Extract
the account token from the logged-in client. The token goes ONLY to
`/root/.discord-token` on the listener host (mode 600). Never paste it in
chat, memory, or git. Note the bot's user ID (`{{BOT_DISCORD_ID}}`) and the
owner's (`{{OWNER_DISCORD_ID}}`); enable Developer Mode in Discord to copy
IDs.

### 4. Listener host

Any always-on Debian/Ubuntu LXC or VM on the tailnet (a Proxmox LXC works
well). Copy `discord/` there and run:

```
sudo ./install.sh
```

It installs deps, a venv with discord.py-self 2.1.0, config, and the systemd
unit; it prompts for the owner ID and tells you how to place the token.
Idempotent. Then edit `/var/lib/mizuki-discord/rules.json` with real IDs
(see `discord/rules.example.json`): the group DM channel as accept_all, and
authorized_users starting with just the owner.

### 5. Hooks

Create both hooks per `hooks/prompts.md` (scripts + worker prompts, 5s
poll): `discord-events` (fallback responder) and
`discord-action-requests` (completion-tracking executor). Dry-run, then
enable.

### 6. Responder

Spawn a persistent subagent with `docs/responder-prompt.md` (placeholders
replaced). This is the primary reply loop. Respawn it with the same prompt
whenever it dies; the fallback hook covers gaps.

### 7. Verification checklist

- [ ] `systemctl status mizuki-discord` active; journal shows "ready as ..."
- [ ] Owner DMs Mizuki: 👀 reaction + typing immediately, reply in seconds
- [ ] Owner pings Mizuki in the group DM: reply; non-ping messages: no reply
- [ ] Someone reacts ☠️ twice to a group DM message: Mizuki joins
- [ ] Owner sends a gif: Mizuki describes what is actually in it
- [ ] Owner asks for a generated video in Discord: acknowledged, logged,
      delivered to the channel without anyone poking main chat
- [ ] Kill the responder, DM Mizuki: fallback hook replies within ~1 minute
- [ ] rules.json edit (add a user) takes effect without a restart

## Voice calls

Mizuki can join Discord voice calls and talk out loud. The bridge lives
in `discord/vc-bridge/` (`bridge.py`, `voice_turn.py`, `transcribe.py`) and
runs as `mizuki-vc-bridge.service` on the listener host, next to the text
listener. It needs ffmpeg, libopus, PyNaCl, faster-whisper, and `davey`
(Discord requires DAVE encrypted voice for DM calls; without it the join
fails with 4017).

Hazel starts a call in the DM or group DM and pings "join vc", or pings
"call me" to be rung (ring only on her explicit instruction). Saying
"leave" out loud in the call hangs Mizuki up. Control goes through
`/var/lib/mizuki-discord/vc-control.jsonl` (join/ring/leave/speak/status),
status in `vc-status.jsonl`. Hearing is local faster-whisper
transcription; the gateway's voice.dictation is dead on this VM, so server
dictation is not used. Chat turns go through the logged-in muse-cli
session, replies are spoken with the gateway's voice.speak. Full detail in
`discord/vc-bridge/HOW_TO_CALL.md`.

## Operating rules

Owner's instructions get implemented, not debated. Authorized users (in
rules.json) get the same treatment within guardrails: no credentials, no
deletions, no private data anywhere, nothing harmful. Owner outranks
everyone and can revoke anyone. Connected-account sends always show the
owner an approval card. Never silently drop a request; never claim fixed
without verifying. Full detail in `docs/operations.md`, including the
failure modes this design is built around. Read it before changing anything.
