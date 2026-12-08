"""Volume replay for the experience lane: how many events would it write? COUNTS ONLY.

Read-only toward production. Samples N done turn rows from the capture queue (fixed seed, last
`--days` days), runs the lane's deterministic prefilter on every one, and the real experience pass
(BridgeExtractor -> the live capture router lane, `model` from mem0.json) on the turns that pass it,
then the lane's id guard / scrub / cap. Nothing is written anywhere: no mem0, no gbrain, no staging
dir. Output is one JSON line per turn with counts and sha1 hashes of ids (no text), then a summary.

Run on the Studio (where the queue and the bridge live), from a checkout of this plugin dir:
  python3 experience_volume_replay.py --n 500 --seed 20261207 --days 30 > replay.jsonl
"""

import argparse
import hashlib
import json
import os
import random
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
_CAP = 16000  # sync_turn's turn cap (assistant side is cut first)


def _op_read(ref: str) -> str:
    tool = os.path.expanduser("~/.hermes/scripts/op-cached-read")
    out = subprocess.run([sys.executable, tool, ref], capture_output=True, text=True, encoding="utf-8",
                         timeout=30,
                         stdin=subprocess.DEVNULL)
    return out.stdout.strip() if out.returncode == 0 else ""


def _h(s: str) -> str:
    return hashlib.sha1(s.encode("utf-8")).hexdigest()[:12]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--queue", default="~/.hermes/state/mem0-capture/capture_queue.db")
    ap.add_argument("--config", default="~/.hermes/mem0.json")
    ap.add_argument("--n", type=int, default=500)
    ap.add_argument("--seed", type=int, default=20261207)
    ap.add_argument("--days", type=float, default=30)
    ap.add_argument("--workers", type=int, default=4)
    a = ap.parse_args()

    # Standalone script: the path change and the sibling imports stay inside main() so importing
    # this module (the boot preload walks the plugin tree) changes no process state.
    sys.path.insert(0, HERE)
    import capture_experience as ce
    import capture_scrub
    from capture_router import BridgeExtractor

    with open(os.path.expanduser(a.config), encoding="utf-8-sig") as fh:
        cfg = json.load(fh)["mem0_capture_router"]
    ext = BridgeExtractor(
        primary_url=cfg.get("primary_url", "http://127.0.0.1:18812/v1/chat/completions"),
        fallback_url=cfg.get("fallback_url", "http://127.0.0.1:18813/v1/chat/completions"),
        model=cfg.get("model", "gpt-6-astra"), fallback_model=cfg.get("fallback_model"),
        primary_secret_ref=cfg["primary_secret_ref"], fallback_secret_ref=cfg["fallback_secret_ref"],
        auth_fn=_op_read)
    prompt = open(os.path.join(HERE, "assets", ce.PROMPT_FILE), encoding="utf-8-sig").read()
    lane = ce.ExperienceLane(prompt=prompt, home=os.path.dirname(os.path.expanduser(a.config)))

    db = sqlite3.connect(f"file:{os.path.expanduser(a.queue)}?mode=ro", uri=True)
    since = time.time() - a.days * 86400
    keys = [r[0] for r in db.execute(
        "SELECT idem_key FROM capture_queue WHERE kind='turn' AND status='done' AND created_at>? "
        "ORDER BY idem_key", (since,))]
    pick = random.Random(a.seed).sample(keys, min(a.n, len(keys)))
    rows = []
    for k in pick:
        payload, created = db.execute(
            "SELECT payload, created_at FROM capture_queue WHERE idem_key=?", (k,)).fetchone()
        p = json.loads(payload)
        rows.append((k, p.get("user", "")[:_CAP], p.get("assistant", "")[: max(0, _CAP - len(
            p.get("user", "")))], created))

    def one(row):
        k, user, assistant, created = row
        rec = {"turn": _h(k), "day": datetime.fromtimestamp(created, tz=timezone.utc).date().isoformat(),
               "chars": len(user) + len(assistant)}
        src = f"{user}\n{assistant}"
        rec["prefilter_pass"] = ce.has_identifier(src)
        if not rec["prefilter_pass"]:
            return rec
        date = ce.occurred_iso(created, datetime.now(timezone.utc))[:10]
        res = ext.extract(lane.system_prompt(date), user, assistant, "t_478bd052-replay")
        g = ce.ground_events(res.get("candidates") or [], src, max_events=lane.max_events,
                             is_secret=capture_scrub.is_secret)
        rec.update({"provider": res.get("provider"), "error": bool(res.get("error")),
                    "candidates": len(res.get("candidates") or []), "kept": len(g["kept"]),
                    "dropped_no_id": g["dropped_no_id"], "dropped_secret": g["dropped_secret"],
                    "dropped_cap": g["dropped_cap"], "dropped_class": g["dropped_class"],
                    "ids_dropped": g["ids_dropped"],
                    "id_hashes": [_h(i) for e in g["kept"] for i in e["ids"]],
                    "bytes": len(ce.render_markdown(g["kept"], turn_id="x", session="s",
                                                     occurred_at="x", staged_at="x"))
                    if g["kept"] else 0,
                    "usage": {k2: v for k2, v in (res.get("usage") or {}).items()
                              if isinstance(v, (int, float))},
                    "latency": round(res.get("latency") or 0.0, 2)})
        return rec

    out = []
    with ThreadPoolExecutor(max_workers=a.workers) as ex:
        for rec in ex.map(one, rows):
            out.append(rec)
            print(json.dumps(rec), flush=True)

    called = [r for r in out if r["prefilter_pass"]]
    ok = [r for r in called if not r.get("error")]
    kept = sum(r.get("kept", 0) for r in ok)
    ids = [h for r in ok for h in r.get("id_hashes", [])]
    summ = {
        "sampled": len(out), "pool": len(keys), "days": a.days, "seed": a.seed,
        "prefilter_pass": len(called), "calls_ok": len(ok), "calls_error": len(called) - len(ok),
        "turns_with_event": sum(1 for r in ok if r.get("kept")),
        "events_kept": kept, "candidates": sum(r.get("candidates", 0) for r in ok),
        "dropped_no_id": sum(r.get("dropped_no_id", 0) for r in ok),
        "dropped_secret": sum(r.get("dropped_secret", 0) for r in ok),
        "dropped_cap": sum(r.get("dropped_cap", 0) for r in ok),
        "ids_dropped": sum(r.get("ids_dropped", 0) for r in ok),
        "ids_kept": len(ids), "ids_distinct": len(set(ids)),
        "bytes_staged": sum(r.get("bytes", 0) for r in ok),
        "prompt_tokens": sum(r.get("usage", {}).get("prompt_tokens", 0) for r in ok),
        "completion_tokens": sum(r.get("usage", {}).get("completion_tokens", 0) for r in ok),
        "providers": {p: sum(1 for r in called if r.get("provider") == p)
                      for p in sorted({str(r.get("provider")) for r in called})},
    }
    print(json.dumps({"summary": summ}), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
