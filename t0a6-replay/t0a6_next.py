"""t_0a6c1817 replay: the RECEIVING turn of each matched prefetch (the next user message in the same session
after the turn whose text was searched). Step A (local, repo venv): build the lookup list. Step B (Studio, READ ONLY
via stdin): read the next user message. Usage: python t0a6_next.py build | ssh studio 'python3 -' < next_run.py"""
import json, sys
D = "/srv/ci/scratch/t_0a6c1817"
if sys.argv[1:] == ["build"]:
    sys.path.insert(0, ".")
    from agent.memory_manager import MemoryManager
    m = json.load(open(D + "/matched.json"))
    rec = json.load(open(D + "/recover.json"))
    want = []
    for eid, v in m.items():
        flat = " ".join(v["query"].split())
        best = None
        for x in rec[eid]["db"]:
            c = MemoryManager._strip_skill_scaffolding(x["text"]) or ""
            if " ".join(c.split()) == flat and (best is None or x["gap"] < best["gap"]):
                best = x
        if best:
            want.append({"event": eid, "sid": best["sid"], "db": best["db"], "stop": v["ts"] - best["gap"]})
    src = open(__file__).read().split("# ---- STUDIO ----\n", 1)[1].replace("WANT_JSON", json.dumps(want))
    open(D + "/next_run.py", "w").write(src)
    print("lookups", len(want), "of", len(m))
    sys.exit(0)
# ---- STUDIO ----
import json, os, sqlite3
want = json.loads(r'''WANT_JSON''')
home = os.path.expanduser("~/.hermes")
out = {}
cons = {}
for w in want:
    db = w["db"]
    if db not in cons:
        cons[db] = sqlite3.connect("file:" + os.path.join(home, db) + "?mode=ro", uri=True, timeout=30)
    r = cons[db].execute("select content, timestamp from messages where session_id=? and role='user' and timestamp>? "
                         "order by timestamp limit 1", (w["sid"], w["stop"] + 0.5)).fetchone()
    out[w["event"]] = {"next": r[0], "next_ts": r[1]} if r else None
print(json.dumps(out))
