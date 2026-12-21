#!/usr/bin/env bash
set -euo pipefail
source "$HATCH_HOOK_RUNTIME"
OUT=$(python3 - <<'PYEOF'
import json, os, time
home = os.path.expanduser("~")
req_path = os.path.join(home, "workspace/discord/action-requests.jsonl")
done_path = os.path.join(home, "workspace/discord/action-done.jsonl")
state_dir = os.environ.get("HATCH_HOOK_STATE_DIR", os.path.join(home, "hooks/state"))
wakes_path = os.path.join(state_dir, "action-wakes.json")
dry = os.environ.get("HATCH_HOOK_DRY_RUN") == "1"
now = time.time()

def load_jsonl(path):
    rows = []
    if os.path.exists(path):
        with open(path) as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        rows.append(json.loads(line))
                    except Exception:
                        pass
    return rows

reqs = load_jsonl(req_path)
done_ts = {d.get("ts") for d in load_jsonl(done_path)}
try:
    wakes = json.load(open(wakes_path))
except Exception:
    wakes = {}

pending = []
for r in reqs:
    ts = r.get("ts")
    if ts is None or ts in done_ts:
        continue
    if now - ts < 45:
        continue
    if now - wakes.get(str(ts), 0) < 300:
        continue
    pending.append(r)

if pending:
    if not dry:
        for r in pending:
            wakes[str(r["ts"])] = now
        os.makedirs(state_dir, exist_ok=True)
        with open(wakes_path, "w") as f:
            json.dump(wakes, f)
    print("WAKE " + json.dumps({"requests": pending}))
else:
    print("SILENT " + json.dumps({"requests": len(reqs), "done": len(done_ts)}))
PYEOF
)
DECISION="${OUT%% *}"
PAYLOAD="${OUT#* }"
if [ "$DECISION" = "WAKE" ]; then
  wake "pending discord action requests" "$PAYLOAD"
else
  silent "no pending requests" "$PAYLOAD"
fi