# How hazel calls Mizuki on Discord (live voice)

Service: `mizuki-vc-bridge` on LXC 300 — running, logged in as mizukimuse,
watching `/var/lib/mizuki-discord/vc-control.jsonl` every 2 s.
Results land in `/var/lib/mizuki-discord/vc-status.jsonl`.

## For the text responder: what to write, and when

The responder appends ONE JSON object per line to `vc-control.jsonl`.
It must NEVER write a `ring` action unless hazel (or another
authorized user in rules.json) explicitly asked Mizuki to call them.

### Hazel starts a call herself (no ringing, preferred)
1. Hazel starts a voice call in the 1:1 DM with Mizuki, or in the
   group DM (1554326753336631469).
2. Hazel pings Mizuki "join vc" / "join the call".
3. Responder appends:
   `{"action": "join", "channel_id": 1554326753336631469}`
   (or the 1:1 DM channel id for a DM call).
4. Mizuki joins, listens, and answers out loud. She stays in the call
   until hazel says "leave" / hangs up.

### Hazel asks Mizuki to call her ("call me")
1. Hazel pings Mizuki "call me" in the DM.
2. Responder appends:
   `{"action": "ring", "channel_id": <hazel's DM channel id>, "by": "hazelcaffe"}`
   The `by` field is required; without it the bridge refuses.
3. Mizuki rings hazel, joins when she picks up, talks, leaves clean.

### Leaving / speaking on demand
- `{"action": "leave"}` — Mizuki leaves the call clean.
- `{"action": "speak", "text": "hello everyone:3"}` — speak one line
  into the current call (fails safely if she is not in a call).
- `{"action": "status"}` — write a status line to vc-status.jsonl.

## How a live turn works (half-duplex)
1. Someone speaks in the call -> bridge captures RTP, decrypts with
   the voice key, Opus-decodes, VAD detects the end of the turn.
2. The utterance is transcribed LOCALLY with faster-whisper
   (the gateway's voice.dictation is dead on this VM: HTTP 500).
3. The transcript is sent as a gateway chat turn
   (`muse-cli send "[voice call] <text>"`) — NOTE: it appears in the
   main Muse chat as a message, and the reply there is what she says.
4. The reply is spoken with the gateway's voice.speak (Impish
   Jellybean) and played into the call. While she speaks, incoming
   audio is ignored (no barge-in).

## Known limits
- DAVE is required: the `davey` package (0.2.1) is installed, Discord
  requires DAVE encrypted voice for DM calls and refuses the join with
  4017 without it. The bridge drives the DAVE transition itself
  (discord.py never does) and decrypts incoming audio with the DAVE
  session. If a join fails, the exact error lands in vc-status.jsonl.
- The bridge and the text listener are two gateway sessions with the
  same token; both were connected at deploy time with no kick.
- `muse-cli send` posts the transcript into the main chat — hazel
  will see "[voice call] ..." messages there while Mizuki is in a call.
