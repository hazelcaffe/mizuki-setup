# Voice receive: what is missing and how to build it

Status 2026-12-22: NOT built. This is the "hearing road" — same
situation as Tung's prototype (speak-only, cannot hear answers yet).

## What the library gives us

discord.py-self 2.1.0 `VoiceClient` (on LXC 300,
`/opt/mizuki-discord/venv`) has:
- `play` / `send_audio_packet` — sending works
- `on_voice_server_update`, `on_voice_state_update` — gateway events
- `secret_key`, `ssrc`, `mode`, `endpoint` — the voice session keys
- `opus.load_opus(name)` / `opus.is_loaded()` — needs libopus installed

It does NOT have:
- `discord.sinks` — no module at all, so no `start_recording`,
  no `WaveSink` / `PCMSink` / `MP3Sink`
- any voice receive API

## What hearing needs

1. **Deps**: PyNaCl (voice packet decryption, DAVE), libopus
   (Opus decode), ffmpeg (resample Opus 48 kHz stereo -> PCM 24 kHz
   mono for muse-cli).
2. **Packet capture**: `VoiceClient` opens a UDP socket to the voice
   endpoint. Incoming RTP packets arrive on that socket; discord.py
   does not expose a receive loop, so the bridge needs its own:
   read from `vc.socket`, parse the RTP header (SSRC -> speaker),
   decrypt with `vc.secret_key` (xsalsa20-poly1305 for `aead_xchacha20_poly1305_rtpsize`
   / DAVE, or the legacy modes), strip the header, Opus-decode.
3. **Speaker mapping**: SSRC -> user id comes from voice state
   updates (`on_voice_state_update` gives ssrc per user).
4. **Turn-taking**: per-speaker energy VAD + silence timeout (e.g.
   800 ms) to decide a turn ended, then feed the accumulated PCM
   (resampled to 24 kHz mono s16le) to `muse-cli voice -` via stdin
   (see voice_turn.py / muse-cli usage: raw s16le 24 kHz mono on stdin).
5. **Half-duplex**: while Mizuki is speaking, ignore incoming audio
   (no barge-in). Full-duplex WebRTC to the Meta edge is out of scope
   for muse-client (docs/VOICE.md §7) and is not needed for this.

## References to steal from

- discord.py `VoiceClient._create_socket` / `send_audio_packet`
  (same venv) for the UDP socket and encryption modes in use.
- Tung's setup: izzy's Mac listener joins the call and plays prepared
  voice; it is also speak-only today. His "hearing road still growing"
  note (group DM, 2026-12-22) means the same receive work is pending
  on his side too — worth comparing notes with izzy before building
  this from scratch.
- `muse-cli voice -` already accepts raw PCM on stdin, so the bridge
  does not need to write WAV files for a turn.
