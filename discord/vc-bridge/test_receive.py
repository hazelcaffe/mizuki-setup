#!/usr/bin/env python3
"""Offline unit test for the bridge receive path (no live call needed).

Takes real speech (voice-test-in.wav), resamples to 48 kHz stereo,
Opus-encodes it, wraps each frame in an RTP packet encrypted with a
random 32-byte key in each legacy mode, then runs bridge.decrypt_packet
+ discord.opus.Decoder and compares the recovered PCM with the source.
"""
import os
import struct
import subprocess
import sys

import numpy as np

sys.path.insert(0, "/opt/mizuki-vc-bridge")
import discord
discord.opus.load_opus("libopus.so.0")
from bridge import decrypt_packet

WAV = "/root/voice-test-in.wav"


def load_48k_stereo(path):
    proc = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", path, "-ac", "2", "-ar", "48000",
         "-f", "s16le", "-"], capture_output=True, check=True)
    return np.frombuffer(proc.stdout, dtype=np.int16)


def encrypt_packet(mode, key, header, data, seq_state):
    import nacl.secret
    if mode == "xsalsa20_poly1305":
        nonce = bytearray(24)
        nonce[:12] = header
        box = nacl.secret.SecretBox(bytes(key))
        return header + box.encrypt(bytes(data), bytes(nonce)).ciphertext
    if mode == "xsalsa20_poly1305_suffix":
        nonce = nacl.utils.random(nacl.secret.SecretBox.NONCE_SIZE)
        box = nacl.secret.SecretBox(bytes(key))
        return header + box.encrypt(bytes(data), nonce).ciphertext + nonce
    if mode == "xsalsa20_poly1305_lite":
        nonce = bytearray(24)
        nonce[:4] = struct.pack(">I", seq_state[0])
        seq_state[0] += 1
        box = nacl.secret.SecretBox(bytes(key))
        return header + box.encrypt(bytes(data), bytes(nonce)).ciphertext + nonce[:4]
    if mode == "aead_xchacha20_poly1305_rtpsize":
        nonce = bytearray(24)
        nonce[:4] = struct.pack(">I", seq_state[0])
        seq_state[0] += 1
        box = nacl.secret.Aead(bytes(key))
        return (header + box.encrypt(bytes(data), bytes(header), bytes(nonce)).ciphertext
                + nonce[:4])
    raise ValueError(mode)


def main():
    import nacl.utils
    pcm = load_48k_stereo(WAV)
    frames = pcm.reshape(-1, 960 * 2)  # 20 ms stereo frames
    print(f"source: {frames.shape[0]} frames, {len(pcm) // 2} samples")
    enc = discord.opus.Encoder()
    for mode in ["xsalsa20_poly1305", "xsalsa20_poly1305_suffix",
                 "xsalsa20_poly1305_lite", "aead_xchacha20_poly1305_rtpsize"]:
        key = nacl.utils.random(32)
        dec = discord.opus.Decoder()
        seq_state = [1]
        recovered = []
        n_ok = 0
        for i, frame in enumerate(frames):
            opus = enc.encode(frame.tobytes(), 960)
            header = bytearray(12)
            header[0] = 0x80
            header[1] = 0x78
            struct.pack_into(">H", header, 2, i % 65536)
            struct.pack_into(">I", header, 4, i * 960)
            struct.pack_into(">I", header, 8, 424242)
            packet = encrypt_packet(mode, key, bytes(header), opus, seq_state)
            res = decrypt_packet(mode, key, packet)
            assert res is not None, f"{mode}: decrypt returned None on frame {i}"
            ssrc, payload = res
            assert ssrc == 424242, f"{mode}: wrong ssrc {ssrc}"
            assert payload == opus, f"{mode}: payload mismatch frame {i}"
            out = dec.decode(payload)
            recovered.append(np.frombuffer(out, dtype=np.int16))
            n_ok += 1
        rec = np.concatenate(recovered).astype(np.float64)
        src = pcm[:len(rec)].astype(np.float64)
        # Opus is lossy and the encode/decode chain has a fixed ~13 ms
        # delay: compare at the best lag, not sample-aligned.
        best = -1.0
        for lag in range(0, 2000):
            a = src[:len(src) - lag] if lag else src
            b = rec[lag:lag + len(a)]
            if len(a) < 1000:
                break
            c = float(np.corrcoef(a, b)[0, 1])
            best = max(best, c)
        corr = best
        print(f"{mode}: {n_ok}/{len(frames)} frames decrypted+decoded, "
              f"corr={corr:.3f}, src_rms={float(np.sqrt((src.astype(float)**2).mean())):.0f}, "
              f"rec_rms={float(np.sqrt((rec.astype(float)**2).mean())):.0f}")
        assert corr > 0.9, f"{mode}: correlation too low ({corr})"
    print("RECEIVE PATH OK — all 4 modes decrypt and decode")


if __name__ == "__main__":
    main()
