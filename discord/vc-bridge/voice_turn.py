#!/usr/bin/env python3
"""Voice turns for the Mizuki Discord VC bridge.

The gateway does NOT serve server dictation on this VM (voice.dictation
fails: HTTP 500 internal_error, upstream ASR closes the session), so a
voice turn is:

  1. local transcription with faster-whisper on this box
     (transcribe.py, base model, CPU int8)
  2. chat turn via the logged-in muse-cli: /root/muse-cli send <text>
     (the transcript lands in the gateway chat, flagged "[voice call]";
     the reply streams back on stdout)
  3. speech out via the gateway: /root/muse-cli speak <reply> -> MP3
     (voice.speak works; the VM's active voice is Impish Jellybean,
     avocado_v2:vd5007_ja_jp_34cb081f)

Do NOT use `muse-cli voice` / `dictate` here: they hit the dead
voice.dictation endpoint.
"""
import json
import os
import subprocess
import tempfile

CLI = "/root/muse-cli"
TRANSCRIBE = "/opt/mizuki-discord/venv/bin/python"
TRANSCRIBE_SCRIPT = "/opt/mizuki-vc-bridge/transcribe.py"


def transcribe_wav(wav_path, language=None):
    """Local faster-whisper transcription. Returns (text, language, prob)."""
    cmd = [TRANSCRIBE, TRANSCRIBE_SCRIPT, wav_path]
    if language:
        cmd += ["--language", language]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    if r.returncode != 0:
        raise RuntimeError(f"transcribe failed: {r.stderr.strip()[-300:] or r.stdout.strip()[-300:]}")
    d = json.loads(r.stdout.strip().splitlines()[-1])
    if "error" in d:
        raise RuntimeError(f"transcribe error: {d['error']}")
    return d["text"], d.get("language"), d.get("language_probability", 0.0)


def chat_reply(text):
    """Send a chat turn through the gateway; return the reply text."""
    cmd = [CLI, "-t", "/root/.config/muse-cli/session", "send", text]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    if r.returncode != 0:
        raise RuntimeError(f"muse-cli send failed (exit {r.returncode}): "
                           f"{(r.stderr or r.stdout).strip()[-300:]}")
    return r.stdout.strip()


def speak_text(text, max_chars=600):
    """Speak text via the gateway; return the MP3 path."""
    text = text[:max_chars]
    out = tempfile.NamedTemporaryFile(suffix=".mp3", delete=False)
    out.close()
    cmd = [CLI, "-t", "/root/.config/muse-cli/session", "-o", out.name, "speak", text]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise RuntimeError(f"muse-cli speak failed (exit {r.returncode}): "
                           f"{(r.stderr or r.stdout).strip()[-300:]}")
    if os.path.getsize(out.name) < 100:
        raise RuntimeError("muse-cli speak returned an empty MP3")
    return out.name


def voice_turn(wav_path):
    """Full turn from a WAV: (transcript, reply_text, mp3_path)."""
    text, lang, prob = transcribe_wav(wav_path)
    if not text.strip():
        return text, "", ""
    reply = chat_reply(f"[voice call] {text}")
    mp3 = speak_text(reply)
    return text, reply, mp3
