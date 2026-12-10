"""t_0a6c1817 replay step 2 (READ ONLY on the Studio): recover the prefetch query text of each router-hit search.
stdin = this script with EVENTS_JSON substituted. Two sources:
  log: a `mem0.prefetch injected=... qtext=` line (logged just before the gbrain leg runs) 0..6 s before the event
  db:  a state.db turn whose final assistant message landed 0..12 s before the event; query = that turn's user text
Prints JSON {event_id: {"log": [...], "db": [...]}}; each candidate carries the time gap and the text."""
import datetime as dt, glob, json, os, re, sqlite3, zoneinfo

EVENTS = json.loads(r'''EVENTS_JSON''')
home = os.path.expanduser("~/.hermes")
PT = zoneinfo.ZoneInfo("America/Los_Angeles")
tmin = min(e["ts"] for e in EVENTS) - 120
tmax = max(e["ts"] for e in EVENTS) + 60
out = {e["id"]: {"log": [], "db": []} for e in EVENTS}
ev_sorted = sorted(EVENTS, key=lambda e: e["ts"])

# ---- log source
LINE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),(\d{3}) .*?mem0\.prefetch injected=\S+ .*? q=(\S+) qtext=(.*)$")
logs = glob.glob(home + "/logs/agent.log*") + glob.glob(home + "/profiles/*/logs/agent.log*")
for f in logs:
    try:
        fh = open(f, encoding="utf-8", errors="replace")
    except OSError:
        continue
    with fh:
        for line in fh:
            if "mem0.prefetch injected=" not in line:
                continue
            m = LINE.match(line.rstrip("\n"))
            if not m:
                continue
            t = dt.datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=PT).timestamp() + int(m.group(2)) / 1000
            if t < tmin or t > tmax:
                continue
            for e in ev_sorted:
                gap = e["ts"] - t
                if 0 <= gap <= 6:
                    out[e["id"]]["log"].append({"gap": round(gap, 3), "q": m.group(3), "text": m.group(4),
                                                "src": os.path.relpath(f, home)})

# ---- state.db source
def rowid_at(con, ts):
    lo, hi = 1, con.execute("select max(id) from messages").fetchone()[0]
    if hi is None:
        return 1
    while lo < hi:
        mid = (lo + hi) // 2
        r = con.execute("select timestamp from messages where id >= ? order by id limit 1", (mid,)).fetchone()
        if r is None or r[0] >= ts:
            hi = mid
        else:
            lo = mid + 1
    return lo

dbs = [home + "/state.db"] + glob.glob(home + "/profiles/*/state.db")
for db in dbs:
    try:
        con = sqlite3.connect("file:" + db + "?mode=ro", uri=True, timeout=30)
        start = max(1, rowid_at(con, tmin - 3 * 3600) - 1000)
        cur = con.execute("select id, session_id, role, timestamp, tool_calls, content from messages "
                          "where id >= ? and role in ('user','assistant') order by id", (start,))
    except sqlite3.Error:
        continue
    last_user = {}
    for mid, sid, role, ts, tc, content in cur:
        if role == "user":
            last_user[sid] = content or ""
            continue
        if tc not in (None, "", "[]", "null") or ts is None or ts < tmin or ts > tmax:
            continue
        q = last_user.get(sid)
        if not q:
            continue
        for e in ev_sorted:
            gap = e["ts"] - ts
            if 0 <= gap <= 30:
                out[e["id"]]["db"].append({"gap": round(gap, 3), "sid": sid, "db": os.path.relpath(db, home),
                                           "text": q})
    con.close()
print(json.dumps(out))
