#!/usr/bin/env python3
"""Transcribe a Discord voice note locally with faster-whisper.

Replicates Tung's pipeline for Mizuki: local faster-whisper 1.2.1 venv,
base ctranslate2 model, CPU int8. No audio ever leaves this machine.

Usage:
    transcribe.py <audio_path> [--model base] [--language en]

Prints one JSON object on stdout:
    {"text": ..., "language": ..., "language_probability": ...,
     "segments": [{"start": ..., "end": ..., "text": ...}, ...]}

Honest output: if the audio is empty or mush, text comes back empty or
low-confidence and the caller must say so instead of bluffing.
"""
import argparse
import json
import os
import subprocess
import sys

import numpy as np

MODEL_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "models")


def decode_audio(path):
    """Decode any audio file to 16 kHz mono float32 samples with ffmpeg.

    faster-whisper 1.2.1 decodes via PyAV, but the venv's PyAV 19 dropped
    the `metadata_errors` kwarg faster-whisper still passes, so decode
    here and hand faster-whisper a numpy array instead. Same model,
    same int8 inference, same JSON out.
    """
    proc = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", path,
         "-ac", "1", "-ar", "16000", "-f", "f32le", "-"],
        capture_output=True)
    if proc.returncode != 0:
        raise RuntimeError(
            f"ffmpeg could not decode {path}: "
            f"{proc.stderr.decode(errors='replace').strip()[-300:]}")
    return np.frombuffer(proc.stdout, dtype=np.float32)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("audio")
    ap.add_argument("--model", default="base")
    ap.add_argument("--language", default=None,
                    help="force language code (e.g. en); default auto-detect")
    args = ap.parse_args()

    if not os.path.isfile(args.audio):
        print(json.dumps({"error": f"no such file: {args.audio}"}))
        return 2

    from faster_whisper import WhisperModel

    try:
        audio = decode_audio(args.audio)
    except RuntimeError as e:
        print(json.dumps({"error": str(e)}))
        return 2
    if audio.size == 0:
        print(json.dumps({"text": "", "language": None,
                          "language_probability": 0.0, "segments": []}))
        return 0

    model = WhisperModel(args.model, device="cpu", compute_type="int8",
                         download_root=MODEL_DIR)
    segments, info = model.transcribe(audio, language=args.language,
                                      beam_size=5)
    seg_list = [{"start": round(s.start, 2), "end": round(s.end, 2),
                 "text": s.text.strip()} for s in segments]
    text = " ".join(s["text"] for s in seg_list).strip()
    print(json.dumps({
        "text": text,
        "language": info.language,
        "language_probability": round(info.language_probability, 3),
        "segments": seg_list,
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
