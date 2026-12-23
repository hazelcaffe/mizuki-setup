# Discord VC bridge for Mizuki (bomberfish muse-client + discord.py-self)

Half-duplex bridge: Discord VC audio -> Muse "voice lite" turn
(`voice.dictation` -> chat -> `voice.speak`) -> reply spoken back
into the Discord call. Full-duplex WebRTC call is out of scope for
muse-client (see `docs/VOICE.md` §7) and is not attempted here.

## Status (2026-12-22, built on the Muse VM)

| Piece | Result |
|---|---|
| Core library `make check` | PASS (all suites, incl. test_voice) |
| mbedTLS 4.0.0 | apt mirror unreachable from this VM, built from source tarball into `third_party/mbedtls-install/` |
| CLI `make cli mock-gw` | PASS, linked against the local mbedTLS build |
| Mock-gateway voice e2e | PASS: `voice in.wav` -> `you: heard 36000 samples`, reply `Hello from the mock.`, 83-byte MP3 with ID3 header; gw.log shows `thread_is_dictation_used`, `voice_id:"v:mock"`, `last chunk 0 bytes`. `dictate` on a 16 kHz 24-bit WAV -> `heard 7998 samples`, exit 0 |
| Live login / chat / voice | **DONE 2026-12-22 ~19:18 EST.** hazel logged in via muse-cli on LXC 300 (hazel@qwq.sh, session /root/.config/muse-cli/session, VM 162647b6-8179-4c21-93a6-2677a0fdc099). Chat works (`send` replied "hiya, it's mizuki nya :3"). `voice.speak` WORKS (25,632-byte MP3, 2.14 s, 24 kHz mono, Impish Jellybean — file `speak-test.mp3`). `voice.dictation` FAILS twice, HTTP 500 internal_error, upstream ASR closes the session: this VM does not serve server dictation. Bridge therefore uses LOCAL faster-whisper transcription. Muse VM DNS does not resolve hatch-api.meta.ai / hatch.metaaivm.com; LXC 300 resolves them fine, so the bridge runs on LXC 300. |
| Discord VC join (DM / group DM) | API supports it: discord.py-self 2.1.0, `DMChannel` and `GroupChannel` both implement `discord.abc.Connectable`. **Deployed, not live-tested** — no call joined yet (joining = ringing, needs hazel). |
| Discord voice deps on LXC 300 | INSTALLED 2026-12-22 ~19:30 EST: ffmpeg 7.1.6, libopus0 1.5.2, PyNaCl 1.6.2, faster-whisper 1.2.1 + base model. `discord.opus.load_opus("libopus.so.0")` == True. |
| Hearing (receive) | BUILT: custom RTP receive via `VoiceConnectionState.add_socket_listener`, decrypt mirrors discord.py `_encrypt_*` for all 4 legacy modes, Opus decode, energy VAD, local faster-whisper. Validated offline (`test_receive.py`): all 4 modes decrypt+decode, corr 0.987. Live hearing untested — needs a real call. |
| Bridge service | DEPLOYED on LXC 300: `/opt/mizuki-vc-bridge/bridge.py` (+ `voice_turn.py`, `transcribe.py`), systemd `mizuki-vc-bridge.service` (enabled, active, PID 374007 at deploy). Watches `/var/lib/mizuki-discord/vc-control.jsonl`, reports to `vc-status.jsonl`. Control actions: join / ring / leave / speak / status. See `bridge/HOW_TO_CALL.md` (copy on LXC). |
| Listener / responder | untouched. Listener still active and sending; text responder still polling. |

## How hazel calls her (deployed)

- Hazel starts a call in the DM or group DM, pings Mizuki "join vc" → responder writes `{"action": "join", "channel_id": ...}` to `vc-control.jsonl`.
- Or hazel pings "call me" → responder writes `{"action": "ring", "channel_id": <DM id>, "by": "hazelcaffe"}` (ring only on explicit instruction).
- `{"action": "leave"}` leaves clean; `{"action": "speak", "text": "..."}` speaks one line in the current call.
- Safety verified live: `join` with no active call FAILS without ringing; `speak` with no call FAILS. No call has been joined or rung yet — the first live call test needs hazel in the call.

## Known limits

- No DAVE: `davey` 0.2.1 was installed then REMOVED (it failed an execution-risk check; do not reinstall without hazel's go-ahead). The bridge negotiates legacy voice encryption only. If Discord refuses non-DAVE voice, join fails with the exact error in vc-status.jsonl.
- `muse-cli send` posts each voice transcript into the main Muse chat as "[voice call] ..." — hazel sees those while Mizuki is in a call.
- Half-duplex only: while Mizuki speaks, incoming audio is ignored (no barge-in).

## What hazel must do (live test)

1. Run the login herself, on the machine that will run the bridge
   (the Muse VM for a test, LXC 300 for deployment):
   ```sh
   ./examples/cli/muse-cli login
   ```
   It prompts for her Meta account email/phone, then a one-time code
   sent to that account. Do NOT paste passwords or codes in chat.
   This writes `~/.config/muse-cli/session` (device id, access and
   refresh tokens). Never copy that file into chat or a repo.
2. Then the live voice test:
   ```sh
   ./examples/cli/muse-cli -v -o reply.mp3 voice in.wav && afplay reply.mp3
   # or from a microphone pipe (Ctrl-C to stop):
   rec -q -t raw -r 24000 -e signed -b 16 -c 1 - | ./examples/cli/muse-cli -v voice -
   ```
   What it proves: whether a standard VM serves `voice.dictation`
   and `voice.speak` at all. Both official clients route standard
   VMs to Voyager instead, so the VM endpoint may answer 404 /
   `not_found` / `tts_unavailable` — the CLI prints the exact HTTP
   status and error code, which is the answer either way.
3. A live call test with hazel (or izzy) in a DM/group call, once the
   deps below are installed: Mizuki joins, speaks a prepared line,
   leaves clean. Ring only when hazel says so plainly.

## Install the Discord voice deps (on LXC 300, as root)

```sh
apt-get install -y libopus0 ffmpeg
/opt/mizuki-discord/venv/bin/pip install PyNaCl
/opt/mizuki-discord/venv/bin/python -c "import discord; discord.opus.load_opus('opus'); print(discord.opus.is_loaded())"
```

Copy the bridge + CLI to the LXC (the CLI links the mbedTLS build in
`third_party/mbedtls-install/`, so copy that too, or rebuild mbedTLS
on the LXC the same way). Do the listener restart from main chat
with hazel present — the live text responder is running on that box.

## Run the bridge (speak-only, stage 1)

On LXC 300, inside `/opt/mizuki-discord/venv`:

```sh
# speak a line into a call (group DM 1554326753336631469 or a 1:1 DM id)
python3 bridge/bridge.py --channel 1554326753336631469 --text "hello everyone:3"
# or run a full Muse voice turn on a WAV, then speak the reply
python3 bridge/bridge.py --channel <id> --voice-turn /path/to/utterance.wav
```

`bridge/voice_turn.py` wraps the CLI: `run_voice_turn(wav)` returns
(transcript, reply_text, mp3_path); `speak_text(text)` returns an MP3
path. The bridge joins the call, plays the MP3 with
`FFmpegOpusAudio`, then leaves clean.

## Files

- `bridge/bridge.py` — discord.py-self client: join DM/group call,
  play reply audio, leave clean. Speak-only.
- `bridge/voice_turn.py` — muse-cli wrapper (voice turn / speak /
  dictate).
- `bridge/receive_notes.md` — what hearing needs and how to build it.
- `examples/cli/muse-cli` — the built CLI (mbedTLS 4.0.0).
- `tests/cli/mock_gw_server` — mock gateway used for the e2e test.
- `third_party/mbedtls-install/` — local mbedTLS 4.0.0 build
  (apt was unreachable from this VM).
- Reproduce the mock e2e: `sh /tmp/muse-e2e-run.sh` (regenerates the
  WAV fixtures with python; needs no sox).

## Held files — do not touch

On LXC 300, these claimed files are held for hazel's decision and
must not be processed, replied to, logged, or deleted:
`events.pending.1797909751011380604` / `...761` / `...774` /
`events.pending.1797984082658861019` (all `.jsonl.claimed`).
