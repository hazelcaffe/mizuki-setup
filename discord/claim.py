#!/usr/bin/env python3
import glob, json, os, time
STATE_DIR = "/var/lib/mizuki-discord"
os.chdir(STATE_DIR)
if os.path.exists("events.jsonl") and os.path.getsize("events.jsonl") > 0:
    os.rename("events.jsonl", f"events.pending.{time.time_ns()}.jsonl")
out = []
for f in sorted(glob.glob("events.pending.*.jsonl")):
    try:
        lines = [json.loads(l) for l in open(f) if l.strip()]
    except Exception:
        continue
    if any(e.get("type") in ("dm", "mention", "edit", "channel_msg", "reaction") for e in lines):
        claimed = f + ".claimed"
        try:
            os.rename(f, claimed)
        except FileNotFoundError:
            continue
        out.append({"file": claimed, "events": lines})
print(json.dumps(out))
