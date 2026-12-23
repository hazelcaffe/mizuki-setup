#!/usr/bin/env python3
"""Mizuki Discord VC bridge — live voice calls in DMs and group DMs.

Persistent service next to the listener (/opt/mizuki-discord). It logs in
as the mizukimuse selfbot account, watches a control file for actions,
joins DM / group DM calls, HEARS the other side (custom RTP receive:
decrypt with the voice secret key via PyNaCl, Opus-decode per speaker,
energy VAD, local faster-whisper transcription), runs a Muse voice turn
(local transcript -> gateway chat -> gateway TTS) and plays the spoken
reply back into the call. Half-duplex: while Mizuki is speaking,
incoming audio is ignored.

Control file: /var/lib/mizuki-discord/vc-control.jsonl
  The text responder (or main chat) appends one JSON object per line.
  The bridge polls it every 2 s and appends results to
  /var/lib/mizuki-discord/vc-status.jsonl.

  Actions:
    {"action": "join", "channel_id": 1554326753336631469}
        Join an already-active call in that DM/group DM. If no call is
        active, FAILS (does not ring anyone) — use "ring" instead.
    {"action": "ring", "channel_id": 123..., "by": "hazelcaffe"}
        Join AND ring the other participants. Only ever send this on an
        explicit instruction from an authorized user (rules.json).
        Never ring unprompted.
    {"action": "leave"}
        Leave the current call clean.
    {"action": "speak", "text": "hello everyone:3"}
        Speak text into the current call (must already be in a call).
    {"action": "status"}
        Write a status line (in call? channel? listening?).

  How hazel triggers a call (tell the responder this):
    - Hazel starts a call in the DM / group DM herself, then pings
      Mizuki "join vc" -> responder writes {"action": "join", ...}.
    - Or hazel pings Mizuki "call me" -> responder writes
      {"action": "ring", "channel_id": <her DM id>, "by": "hazelcaffe"}.

Safety rules (from Tung's design):
  - Ring only on an explicit instruction from an authorized user.
  - Never claim to hear in a call unless the receive loop is running.
  - Leave clean after speaking; disconnect on "leave" or on error.

Encryption: DAVE (MLS) is used when the `davey` package is present:
outgoing Opus is encrypted by discord.py via dave_session.encrypt_opus
when can_encrypt is true, and incoming packets carry an outer legacy
AEAD layer (voice secret key) around an inner DAVE/MLS layer, which
must be decrypted with the voice connection's dave_session.decrypt
(after stripping the outer layer). Legacy-only decrypt is kept as a
fallback for passthrough mode.
"""
import argparse
import asyncio
import json
import logging
import os
import queue
import struct
import sys
import threading
import time
import wave

import discord
import numpy as np

try:
    import davey
except Exception:  # noqa: BLE001
    davey = None

TOKEN_PATH = "/root/.discord-token"
CONTROL_PATH = "/var/lib/mizuki-discord/vc-control.jsonl"
STATUS_PATH = "/var/lib/mizuki-discord/vc-status.jsonl"
VOICE_ID = "avocado_v2:vd5007_ja_jp_34cb081f"  # Impish Jellybean (gateway active voice)

# VAD / turn-taking
SPEECH_RMS = 400.0       # int16 RMS above this counts as speech
SILENCE_END_S = 0.9      # silence this long ends a turn
MIN_UTTERANCE_S = 0.35   # ignore blips shorter than this

# Voice commands spoken in a call. Transcripts matching one of these
# exactly (case-insensitive, trimmed, trailing sentence punctuation
# ignored -- faster-whisper often adds a period) are intercepted in
# _run_turn BEFORE the gateway chat turn, so "leave" out loud actually
# leaves the call instead of being answered as chat. Anything else is
# a normal chat turn.
LEAVE_COMMANDS = ("leave", "leave vc", "leave the call")


def is_leave_command(text):
    """True if a voice transcript is exactly a leave command."""
    cmd = text.strip().lower()
    cmd = cmd.rstrip(".!").strip()
    return cmd in LEAVE_COMMANDS
MAX_UTTERANCE_S = 30.0   # force-finalize a turn this long

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from voice_turn import transcribe_wav, chat_reply, speak_text  # noqa: E402


def log_status(action, ok, detail=""):
    rec = {"ts": time.time(), "action": action, "ok": ok, "detail": str(detail)[:500]}
    with open(STATUS_PATH, "a") as f:
        f.write(json.dumps(rec) + "\n")
    print(f"[bridge] {action}: {'ok' if ok else 'FAIL'} {detail}", flush=True)


# ---------------------------------------------------------------- decrypt

def _rtp_header_len(packet):
    """Full RTP header length: 12 bytes + CSRC list + header extension.

    Real Discord voice packets carry an RTP header extension (first
    byte 0x90, not 0x80), so the header is longer than 12 bytes.
    Note: only the 4-byte extension PREAMBLE is AEAD additional
    data; the extension data itself is inside the encrypted payload
    (see decrypt_packet).
    """
    if len(packet) < 12:
        return None
    cc = packet[0] & 0x0F
    hdr_len = 12 + 4 * cc
    if packet[0] & 0x10:  # extension bit
        if len(packet) < hdr_len + 4:
            return None
        ext_len = struct.unpack(">H", packet[hdr_len + 2:hdr_len + 4])[0]
        hdr_len += 4 + 4 * ext_len
    return hdr_len


def decrypt_packet(mode, secret_key, packet):
    """Decrypt one RTP voice packet. Mirrors discord.py's _encrypt_*.

    Returns (ssrc, opus_bytes) or None if the packet is not voice data.
    """
    if len(packet) < 12:
        return None
    if packet[0] & 0x80 == 0:
        return None
    payload_type = packet[1] & 0x7F
    if payload_type != 120:  # Opus voice payload type
        return None
    hdr_len = _rtp_header_len(packet)
    if hdr_len is None or len(packet) < hdr_len + 4:
        return None
    header = packet[:hdr_len]
    ssrc = struct.unpack(">I", packet[8:12])[0]
    body = packet[hdr_len:]
    try:
        if mode == "xsalsa20_poly1305":
            import nacl.secret
            nonce = bytearray(24)
            nonce[:12] = packet[:12]
            box = nacl.secret.SecretBox(bytes(secret_key))
            return ssrc, box.decrypt(bytes(body), bytes(nonce))
        if mode == "xsalsa20_poly1305_suffix":
            import nacl.secret
            nonce, body = body[-24:], body[:-24]
            box = nacl.secret.SecretBox(bytes(secret_key))
            return ssrc, box.decrypt(bytes(body), bytes(nonce))
        if mode == "xsalsa20_poly1305_lite":
            import nacl.secret
            nonce = bytearray(24)
            nonce[:4] = body[-4:]
            body = body[:-4]
            box = nacl.secret.SecretBox(bytes(secret_key))
            return ssrc, box.decrypt(bytes(body), bytes(nonce))
        if mode == "aead_xchacha20_poly1305_rtpsize":
            import nacl.secret
            box = nacl.secret.Aead(bytes(secret_key))
            # rtpsize AAD = 12-byte base header + CSRC list + the 4-byte
            # extension preamble (profile + length) when the X bit is
            # set. The extension DATA is inside the encrypted payload:
            # the ciphertext starts right after the preamble, and the
            # plaintext begins with the extension data, which must be
            # stripped to reach the DAVE frame / Opus payload.
            # (cordslite VoiceClient.decrypt + swift-discord-voice-poc
            # both pin this layout; the old 12/full-header AAD guesses
            # all failed against live packets.)
            nonce = bytearray(24)
            nonce[:4] = packet[-4:]
            cc = packet[0] & 0x0F
            aad_len = 12 + 4 * cc
            ext_words = 0
            if packet[0] & 0x10:
                aad_len += 4
                ext_words = struct.unpack(
                    ">H", packet[12 + 4 * cc + 2:12 + 4 * cc + 4])[0]
            try:
                plain = box.decrypt(bytes(packet[aad_len:-4]),
                                    bytes(packet[:aad_len]), bytes(nonce))
            except Exception:
                return None
            if ext_words:
                plain = plain[4 * ext_words:]
            return ssrc, plain
    except Exception:
        return None
    return None


def decrypt_packet_full_header(mode, secret_key, packet):
    """Like decrypt_packet, but also returns the full RTP header.

    Returns (ssrc, opus_bytes, full_header_bytes) or None.
    """
    res = decrypt_packet(mode, secret_key, packet)
    if res is None:
        return None
    hdr_len = _rtp_header_len(packet)
    return res[0], res[1], packet[:hdr_len]


# ---------------------------------------------------------------- bridge

class Bridge(discord.Client):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.vc = None
        self.channel_id = None
        self._channel = None
        self._call = None
        self._speaking = False
        self._play_lock = asyncio.Lock()
        self._packet_q = queue.Queue()
        self._decoders = {}          # ssrc -> opus.Decoder
        self._ssrc_user = {}         # ssrc -> discord user id (DAVE decrypt)
        self._pkt_seen = 0
        self._pkt_dave_ok = 0
        self._pkt_legacy_ok = 0
        self._pkt_fail = 0
        self._dave_logged = False    # one-shot log of decrypt return shape
        self._last_dave_log = 0.0
        self._pcm = {}               # ssrc -> list of int16 mono 24k samples
        self._last_speech = {}       # ssrc -> monotonic time of last speech frame
        self._utterance_start = {}   # ssrc -> monotonic time speech began
        self._loop = None
        self._control_offset = 0
        self._stop = False

    async def on_ready(self):
        print(f"ready as {self.user} ({self.user.id})", flush=True)
        log_status("ready", True, f"logged in as {self.user}")
        self._loop = asyncio.get_running_loop()
        asyncio.create_task(self._control_loop())
        asyncio.create_task(self._receiver_loop())

    # ---- control file ----

    async def _control_loop(self):
        while not self._stop:
            await asyncio.sleep(2)
            try:
                if not os.path.exists(CONTROL_PATH):
                    continue
                with open(CONTROL_PATH, "r") as f:
                    f.seek(self._control_offset)
                    lines = f.readlines()
                    self._control_offset = f.tell()
                for line in lines:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        await self._handle_action(json.loads(line))
                    except Exception as e:  # noqa: BLE001
                        log_status("action", False, f"{e}")
            except Exception as e:  # noqa: BLE001
                print(f"[bridge] control loop error: {e}", flush=True)

    async def _handle_action(self, act):
        action = act.get("action")
        if action == "join":
            await self._join(act["channel_id"], ring=False)
        elif action == "ring":
            await self._join(act["channel_id"], ring=True, by=act.get("by"))
        elif action == "leave":
            await self._leave()
        elif action == "speak":
            await self._speak(act.get("text", ""))
        elif action == "status":
            log_status("status", True, self._status_text())
        elif action == "selftest":
            await self._selftest()
        else:
            log_status("action", False, f"unknown action {action!r}")

    def _status_text(self):
        if self.vc and self.vc.is_connected():
            return (f"in call channel={self.channel_id} "
                    f"mode={self.vc.mode} listening={len(self._decoders)} speakers "
                    f"{self._dave_state_str()}")
        return "idle, not in a call"

    # ---- DAVE diagnostics / decrypt ----

    def _dave_state_str(self):
        try:
            conn = self.vc._connection if self.vc else None
            if conn is None:
                return "dave=no-conn"
            ds = getattr(conn, "dave_session", None)
            if ds is None:
                return f"dave=no-session proto={conn.dave_protocol_version}"
            try:
                enc = ds.get_encryption_stats()
                enc_str = (f"enc ok={enc.successes}/{enc.attempts} "
                           f"fail={enc.failures} missing={enc.missing_keys}")
            except Exception as e:  # noqa: BLE001
                enc_str = f"enc=err:{e}"
            dec_str = ""
            try:
                for uid in self._call_member_ids() or [self.user.id]:
                    d = ds.get_decryption_stats(uid)
                    dec_str += (f" dec[{uid}] ok={d.successes}/{d.attempts} "
                                f"fail={d.failures} missing={d.missing_keys} "
                                f"passthrough={d.passthroughs}")
            except Exception as e:  # noqa: BLE001
                dec_str = f" dec=err:{e}"
            return (f"dave proto={conn.dave_protocol_version} ready={ds.ready} "
                    f"can_encrypt={conn.can_encrypt} status={ds.status} epoch={ds.epoch} "
                    f"{enc_str}{dec_str}")
        except Exception as e:  # noqa: BLE001
            return f"dave=err:{e}"

    def _log_dave_state(self, tag):
        print(f"[bridge] dave[{tag}]: {self._dave_state_str()} "
              f"pkts seen={self._pkt_seen} dave_ok={self._pkt_dave_ok} "
              f"legacy_ok={self._pkt_legacy_ok} fail={self._pkt_fail}", flush=True)

    def _call_member_ids(self):
        # Prefer the MLS group's own member list; fall back to the call.
        try:
            conn = self.vc._connection if self.vc else None
            ds = getattr(conn, "dave_session", None) if conn else None
            if ds is not None:
                ids = [uid for uid in ds.get_user_ids() if uid != self.user.id]
                if ids:
                    return ids
        except Exception:  # noqa: BLE001
            pass
        try:
            call = getattr(self._channel, "call", None) or self._call
            if call is None:
                return []
            return [m.id for m in call.members if m.id != self.user.id]
        except Exception:  # noqa: BLE001
            return []

    def _drive_dave_transition(self):
        """Drive the DAVE key transition discord.py never drives.

        discord.py 2.1.0 processes MLS commits/welcomes but never calls
        dave_session.prepare_transition() / execute_transition(), so the
        session sits at status=active, epoch=1, ready=False forever:
        can_encrypt stays False (outgoing audio goes out legacy-only and
        the other side drops it) and decrypt has no keys (incoming audio
        is dropped). After a commit/welcome the session must prepare
        then execute transition 0 (the initial epoch) to switch keys.
        """
        try:
            if not (self.vc and self.vc.is_connected()):
                return
            conn = self.vc._connection
            ds = getattr(conn, "dave_session", None)
            if ds is None or ds.ready:
                return
            if ds.status != davey.SessionStatus.active or ds.epoch is None:
                return
            proto = conn.dave_protocol_version or 1
            try:
                ds.prepare_transition(0, proto)
                print("[bridge] dave prepare_transition(0, %s) ok" % proto, flush=True)
            except Exception as e:  # noqa: BLE001
                print(f"[bridge] dave prepare_transition FAIL: {e}", flush=True)
            try:
                ok = ds.execute_transition(0)
                print(f"[bridge] dave execute_transition(0) -> {ok}", flush=True)
            except Exception as e:  # noqa: BLE001
                print(f"[bridge] dave execute_transition FAIL: {e}", flush=True)
            self._log_dave_state("after-drive")
        except Exception as e:  # noqa: BLE001
            print(f"[bridge] dave drive error: {e}", flush=True)

    def _dave_decrypt(self, packet):
        """Decrypt one incoming RTP packet under DAVE.

        Wire layout (rtpsize): 12-byte base header + 4-byte extension
        preamble are the outer-AEAD AAD; the ciphertext follows the
        preamble and its plaintext is the extension data + the DAVE
        frame. decrypt_packet() strips the extension data, so its
        result IS the DAVE frame; davey decrypts that with the
        sender's user id. If davey says the frame is unencrypted
        (passthrough), the frame itself is the Opus payload.

        Returns (ssrc, opus_bytes) or None.
        """
        conn = self.vc._connection
        ds = getattr(conn, "dave_session", None)
        if ds is None:
            return None
        if len(packet) < 12 or (packet[1] & 0x7F) != 120:
            return None
        hdr_len = _rtp_header_len(packet)
        if hdr_len is None:
            return None
        ssrc = struct.unpack(">I", packet[8:12])[0]
        if ssrc == self.vc.ssrc:
            return None
        uid = self._ssrc_user.get(ssrc)
        candidates = [uid] if uid else self._call_member_ids()
        if not candidates:
            return None
        # Variant A: outer legacy AEAD layer present — strip it first.
        # decrypt_packet() already strips the extension data, so inner
        # is the DAVE frame itself.
        res = decrypt_packet_full_header(self.vc.mode, self.vc.secret_key, packet)
        inner = res[1] if res is not None else None
        payloads = []
        if inner is not None:
            payloads.append((inner, "inner"))
        # Variant B: DAVE-only on the wire — no outer layer.
        payloads += [(packet, "wire"),
                     (packet[hdr_len:], "raw")]
        for cand in candidates:
            for data, label in payloads:
                try:
                    out = ds.decrypt(cand, davey.MediaType.audio, data)
                except Exception as e:  # noqa: BLE001
                    if (label == "inner" and inner is not None
                            and "UnencryptedWhenPassthroughDisabled" in str(e)):
                        # Unencrypted frame under DAVE: the transport
                        # plaintext is the Opus payload as-is.
                        if not self._dave_logged:
                            self._dave_logged = True
                            print(f"[bridge] dave passthrough ssrc={ssrc} "
                                  f"user={cand}", flush=True)
                        return ssrc, inner
                    continue
                # Normalize: bytes, or a tuple/object carrying bytes.
                opus = None
                if isinstance(out, (bytes, bytearray)):
                    opus = bytes(out)
                elif isinstance(out, (tuple, list)):
                    for part in out:
                        if isinstance(part, (bytes, bytearray)):
                            opus = bytes(part)
                            break
                if opus is None:
                    continue
                if not self._dave_logged:
                    self._dave_logged = True
                    print(f"[bridge] dave decrypt ok via {label} "
                          f"ssrc={ssrc} user={cand} out_type={type(out).__name__} "
                          f"opus_len={len(opus)}", flush=True)
                self._ssrc_user[ssrc] = cand
                return ssrc, opus
        return None

    # ---- call control ----

    async def _fetch_channel(self, channel_id):
        ch = self.get_channel(channel_id)
        if ch is None:
            ch = await self.fetch_channel(channel_id)
        return ch

    async def _join(self, channel_id, ring, by=None):
        if self.vc and self.vc.is_connected():
            if self.channel_id == channel_id:
                log_status("join", True, f"already in call {channel_id}")
                return
            await self._leave()
        ch = await self._fetch_channel(channel_id)
        call = getattr(ch, "call", None)
        if not ring and call is None:
            log_status("join", False,
                       f"no active call in {channel_id}; not ringing anyone "
                       f"(send action=ring on an explicit instruction instead)")
            return
        if ring and not by:
            log_status("ring", False, "ring needs 'by' (authorized user)")
            return
        print(f"[bridge] joining call in {channel_id} (ring={ring})", flush=True)
        self.vc = await ch.connect()
        self.channel_id = channel_id
        self._channel = ch
        self._call = call
        self._ssrc_user.clear()
        self.vc._connection.add_socket_listener(self._on_voice_packet)
        self._log_dave_state("join")
        log_status("ring" if ring else "join", True,
                   f"in call {channel_id}, mode={self.vc.mode}, "
                   f"members={[m.name for m in (call.members if call else [])]} "
                   f"{self._dave_state_str()}")

    async def _leave(self):
        if self.vc:
            try:
                self.vc._connection.remove_socket_listener(self._on_voice_packet)
            except Exception:
                pass
            await self.vc.disconnect()
        self.vc = None
        self.channel_id = None
        self._channel = None
        self._call = None
        self._decoders.clear()
        self._ssrc_user.clear()
        self._pcm.clear()
        self._last_speech.clear()
        self._utterance_start.clear()
        log_status("leave", True, "left the call clean")

    async def _speak(self, text):
        if not (self.vc and self.vc.is_connected()):
            log_status("speak", False, "not in a call")
            return
        if not text.strip():
            log_status("speak", False, "empty text")
            return
        mp3 = speak_text(text)
        await self._play(mp3)
        log_status("speak", True, f"spoke {len(text)} chars")

    async def _play(self, mp3_path):
        # Serialize playback: two turns ending close together used to
        # race into vc.play() and the second died "Already playing
        # audio." The lock makes the second wait its turn instead.
        async with self._play_lock:
            await self._play_locked(mp3_path)

    async def _play_locked(self, mp3_path):
        self._speaking = True
        self._log_dave_state("pre-play")
        try:
            source = discord.FFmpegOpusAudio(mp3_path)
            self.vc.play(source)
            while self.vc.is_playing():
                await asyncio.sleep(0.2)
        finally:
            self._speaking = False
            self._log_dave_state("post-play")

    # ---- receive path (socket thread -> queue -> asyncio loop) ----

    def _on_voice_packet(self, packet):
        # Runs in the voice socket reader thread. Only enqueue raw bytes.
        try:
            self._packet_q.put_nowait(packet)
        except queue.Full:
            pass

    async def _receiver_loop(self):
        while not self._stop:
            await asyncio.sleep(0.02)
            if not (self.vc and self.vc.is_connected()):
                continue
            drained = 0
            while drained < 50:
                try:
                    packet = self._packet_q.get_nowait()
                except queue.Empty:
                    break
                drained += 1
                self._handle_packet(packet)
            self._check_turn_ends()
            now = time.monotonic()
            if now - self._last_dave_log >= 5:
                self._last_dave_log = now
                self._drive_dave_transition()
                self._log_dave_state("tick")

    async def _selftest(self):
        """Validate the outer decrypt against discord.py's own encrypt
        with the live secret key. Logs pass/fail only, never the key."""
        if not (self.vc and self.vc.is_connected()):
            log_status("selftest", False, "not in a call")
            return
        try:
            header = bytearray(12)
            header[0] = 0x80
            header[1] = 0x78
            struct.pack_into(">H", header, 2, 1234)
            struct.pack_into(">I", header, 4, 5678)
            struct.pack_into(">I", header, 8, self.vc.ssrc)
            data = b"hello-dave-test-opus-payload-0123456789"
            enc = self.vc._encrypt_aead_xchacha20_poly1305_rtpsize(
                bytes(header), data)
            res = decrypt_packet(self.vc.mode, self.vc.secret_key, enc)
            ok = res is not None and res[1] == data
            print(f"[bridge] selftest encrypt->decrypt: {'PASS' if ok else 'FAIL'} "
                  f"enc_len={len(enc)} nonce_tail={enc[-4:].hex()}", flush=True)
            log_status("selftest", bool(ok),
                       "round-trip PASS" if ok else "round-trip FAIL")
        except Exception as e:  # noqa: BLE001
            print(f"[bridge] selftest FAIL: {type(e).__name__}: {e}", flush=True)
            log_status("selftest", False, f"{e}")

    def _debug_drop(self, packet):
        """One-shot diagnostics for undecryptable packets."""
        try:
            if len(packet) < 12:
                print(f"[bridge] drop: short len={len(packet)}", flush=True)
                return
            hdr_len = _rtp_header_len(packet)
            ext = ""
            if hdr_len is not None and hdr_len > 12 and len(packet) >= 16:
                prof = packet[12:14].hex()
                elen = struct.unpack(">H", packet[14:16])[0]
                ext = f" ext prof={prof} words={elen} extbytes={packet[16:hdr_len].hex()}"
            print(f"[bridge] drop: len={len(packet)} hdr={packet[:12].hex()} "
                  f"pt={packet[1] & 0x7F} ver={packet[0] >> 6} "
                  f"ssrc={struct.unpack('>I', packet[8:12])[0]} mode={self.vc.mode} "
                  f"hdr_len={hdr_len}{ext} raw_payload[:16]={packet[hdr_len:hdr_len + 16].hex() if hdr_len else ''}",
                  flush=True)
            # Outer layer with the rtpsize layout: AAD = base header +
            # extension preamble, ciphertext starts after the preamble.
            res = decrypt_packet_full_header(self.vc.mode, self.vc.secret_key, packet)
            if res is None:
                print("[bridge] drop: outer decrypt FAIL (rtpsize preamble-AAD)",
                      flush=True)
            else:
                ssrc, inner, full_header = res
                print(f"[bridge] drop: outer decrypt OK ssrc={ssrc} "
                      f"inner_len={len(inner)} inner[:16]={inner[:16].hex()}",
                      flush=True)
            conn = self.vc._connection
            ds = getattr(conn, "dave_session", None)
            if ds is not None:
                raw_payload = packet[hdr_len:] if hdr_len else b""
                variants = ([(res[1], "inner")] if res is not None else [])
                variants += [(packet, "wire"), (raw_payload, "raw")]
                for cand in self._call_member_ids():
                    for data, label in variants:
                        try:
                            out = ds.decrypt(cand, davey.MediaType.audio, data)
                            print(f"[bridge] drop: dave decrypt {label} user={cand} -> "
                                  f"{type(out).__name__} len={len(out) if out else 0}",
                                  flush=True)
                        except Exception as e:  # noqa: BLE001
                            print(f"[bridge] drop: dave decrypt {label} user={cand} "
                                  f"RAISED {type(e).__name__}: {e}", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"[bridge] drop: debug FAIL: {type(e).__name__}: {e}", flush=True)

    def _handle_packet(self, packet):
        if self._speaking or self.vc is None:
            return
        # RTCP control packets (PT 73 etc.) are not voice; don't count
        # them as decrypt failures.
        if len(packet) >= 2 and (packet[1] & 0x7F) != 120:
            return
        self._pkt_seen += 1
        conn = self.vc._connection
        ds = getattr(conn, "dave_session", None)
        res = None
        if davey is not None and ds is not None:
            res = self._dave_decrypt(packet)
            if res is not None:
                self._pkt_dave_ok += 1
        if res is None and ds is None:
            # Legacy / passthrough fallback, only when no DAVE session:
            # with DAVE active, decrypt_packet() returns the DAVE frame,
            # not Opus, so treating it as Opus would be wrong.
            res = decrypt_packet(self.vc.mode, self.vc.secret_key, packet)
            if res is not None:
                self._pkt_legacy_ok += 1
        if res is None:
            self._pkt_fail += 1
            if self._pkt_seen <= 10:
                self._debug_drop(packet)
            elif self._pkt_seen % 500 == 0:
                print(f"[bridge] packet drop #{self._pkt_seen} len={len(packet)} "
                      f"dave_ready={getattr(ds, 'ready', None)}", flush=True)
            return
        ssrc, opus = res
        if ssrc == self.vc.ssrc:
            return
        dec = self._decoders.get(ssrc)
        if dec is None:
            dec = discord.opus.Decoder()
            self._decoders[ssrc] = dec
            print(f"[bridge] new speaker ssrc={ssrc}", flush=True)
        try:
            pcm48 = dec.decode(opus)  # 48 kHz stereo s16le, 20 ms frames
        except Exception:
            return
        samples = np.frombuffer(pcm48, dtype=np.int16).astype(np.float32)
        if samples.size == 0:
            return
        stereo = samples.reshape(-1, 2)
        mono48 = stereo.mean(axis=1)
        # 48 kHz -> 24 kHz by averaging pairs
        mono24 = mono48.reshape(-1, 2).mean(axis=1)
        rms = float(np.sqrt(np.mean(mono24 ** 2))) if mono24.size else 0.0
        now = time.monotonic()
        if rms >= SPEECH_RMS:
            if ssrc not in self._utterance_start:
                self._utterance_start[ssrc] = now
            self._last_speech[ssrc] = now
            self._pcm.setdefault(ssrc, []).append(mono24.astype(np.int16))
        else:
            # silence frame: keep buffering only if a turn is in progress
            if ssrc in self._utterance_start:
                self._pcm.setdefault(ssrc, []).append(mono24.astype(np.int16))

    def _check_turn_ends(self):
        now = time.monotonic()
        for ssrc in list(self._utterance_start):
            last = self._last_speech.get(ssrc, 0)
            started = self._utterance_start[ssrc]
            dur = now - started
            if dur >= MAX_UTTERANCE_S or (now - last >= SILENCE_END_S and dur >= MIN_UTTERANCE_S):
                chunks = self._pcm.pop(ssrc, [])
                del self._utterance_start[ssrc]
                self._last_speech.pop(ssrc, None)
                if not chunks:
                    continue
                pcm = np.concatenate(chunks)
                asyncio.create_task(self._run_turn(ssrc, pcm))

    # ---- voice turn ----

    async def _run_turn(self, ssrc, pcm24):
        if self._speaking or not (self.vc and self.vc.is_connected()):
            return
        tmp = f"/tmp/vc-utt-{ssrc}-{int(time.time())}.wav"
        try:
            with wave.open(tmp, "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(24000)
                w.writeframes(pcm24.tobytes())
            text, lang, prob = await asyncio.to_thread(transcribe_wav, tmp)
            print(f"[bridge] heard (ssrc={ssrc}, {lang}, p={prob}): {text!r}", flush=True)
            if not text.strip() or prob < 0.4:
                log_status("turn", True, f"unclear audio from ssrc={ssrc} (p={prob}), stayed silent")
                return
            if is_leave_command(text):
                print(f"[bridge] voice command: {text.strip()!r} -> leave", flush=True)
                await self._leave()
                log_status("turn", True, f"voice command {text.strip()!r} -> left the call")
                return
            reply = await asyncio.to_thread(chat_reply, f"[voice call] {text}")
            print(f"[bridge] reply: {reply!r}", flush=True)
            mp3 = await asyncio.to_thread(speak_text, reply)
            await self._play(mp3)
            log_status("turn", True, f"heard {text!r} -> replied {len(reply)} chars")
        except Exception as e:  # noqa: BLE001
            log_status("turn", False, f"{e}")
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def self_check(token):
    """Log in, fetch the group DM, report call state, exit. No join, no ring."""
    async def _run():
        client = discord.Client()
        await client.login(token)
        print(f"logged in as {client.user} ({client.user.id})", flush=True)
        ch = await client.fetch_channel(1554326753336631469)
        print(f"channel: {ch} ({type(ch).__name__})", flush=True)
        call = getattr(ch, "call", None)
        print(f"active call: {call}", flush=True)
        if call:
            print(f"members: {[m.name for m in call.members]} ringing: {[m.name for m in call.ringing]}", flush=True)
        await client.close()
    asyncio.run(_run())


def main():
    ap = argparse.ArgumentParser(description="Mizuki Discord VC bridge")
    ap.add_argument("--check", action="store_true",
                    help="log in, report the group DM call state, exit (no join)")
    args = ap.parse_args()
    with open(TOKEN_PATH) as f:
        token = f.read().strip()
    if args.check:
        self_check(token)
        return
    discord.opus.load_opus("libopus.so.0")
    print(f"opus loaded: {discord.opus.is_loaded()}", flush=True)
    logging.getLogger("discord.voice_state").setLevel(logging.DEBUG)
    logging.getLogger("discord.gateway").setLevel(logging.DEBUG)
    client = Bridge()
    client.run(token)


if __name__ == "__main__":
    main()
