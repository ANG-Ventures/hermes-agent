"""t_0a6c1817 replay: before/after of the prefetch gbrain block for every matched router-hit search.

before = render_gbrain_block(pointers)                      (today: page names only)
after  = the same with router_facts on: gbrain_search(router_facts=True) through a local HTTP server that
         serves the reconstructed search response (same parse/pick/render code the prefetch runs).
Reconstruction (stated in the PR): the search returned one chunk per page; for a router page the chunk is the
page's router chunk whose best line overlaps the query most (an upper bound on what the picker gets), with
fact lines dated after the search could have seen them removed (filed 04:30 PT next day, imported nightly:
cutoff = date(search - 14 h) - 1 day). Non-router pages get a filler chunk of median size with no router line.
Latency: per search, 41 alternating calls each way; we report per-search medians.
Run from the repo root with the repo venv. Writes replay.json (+ grading packet)."""
import http.server, json, random, re, statistics, sys, threading, time, datetime as dt
sys.path.insert(0, ".")
from plugins.memory.mem0 import gbrain_recall as gr
from agent.memory_manager import MemoryManager

D = "/srv/ci/scratch/t_0a6c1817"
m = json.load(open(D + "/matched.json"))
pull = json.load(open(D + "/pull.json"))
titles = json.load(open(D + "/titles.json"))
NEXT = json.load(open(D + "/next.json"))   # event -> receiving turn's user message (None: session ended)
chunks = {}
for c in pull["chunks"]:
    chunks.setdefault(c["slug"], []).append(c)
DATE = re.compile(r"^- \*\*(\d{4}-\d{2}-\d{2})\*\* \(source: `brain/inbox/")
FILLER = "lorem ipsum filler text without router facts " * 90   # ~4.1 KB, the median chunk size


def cut_lines(text, cutoff):
    keep = []
    for line in text.split("\n"):
        mm = DATE.match(line.strip())
        if mm and mm.group(1) > cutoff:
            continue
        keep.append(line)
    return "\n".join(keep)


def best_chunk(slug, query, cutoff):
    best, bkey, bsrc = None, None, None
    q = gr._content_words(query)
    for c in chunks.get(slug, []):
        text = cut_lines(c["text"], cutoff)
        score = 0
        for _d, fact in gr.router_fact_lines(text):
            score = max(score, len(gr._content_words(fact) & q))
        key = (score, -c["idx"])
        if bkey is None or key > bkey:
            best, bkey, bsrc = text, key, c["src"]
    return best, bsrc


PAYLOAD = {"body": b""}


class H(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(n)
        body = (json.dumps({"access_token": "t", "expires_in": 3600}).encode() if self.path == "/token"
                else PAYLOAD["body"])
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
url = "http://127.0.0.1:%d" % srv.server_address[1]
gr._read_client_creds = lambda p: {"client_id": "c", "client_secret": "s"}

rows_out = []
for eid, v in sorted(m.items(), key=lambda kv: kv[1]["ts"]):
    q = v["query"]
    nx = NEXT.get(eid)
    recv = MemoryManager._strip_skill_scaffolding(nx["next"]) if nx else None
    recv_state = "unknown" if eid not in NEXT else ("none" if nx is None else "yes")
    t = dt.datetime.fromtimestamp(v["ts"], dt.timezone.utc)
    cutoff = ((t - dt.timedelta(hours=14)).date() - dt.timedelta(days=1)).isoformat()
    rows = []
    for p in sorted(v["pages"] or [], key=lambda p: p["rank"])[:3]:
        score = round(0.9 - 0.1 * p["rank"], 2)
        text, src = best_chunk(p["slug"], q, cutoff) if p["router"] else (FILLER, "compiled_truth")
        rows.append({"slug": p["slug"], "page_id": p["rank"], "title": titles.get(p["slug"], p["slug"]),
                     "score": score, "chunk_text": text or "", "chunk_source": src or "compiled_truth"})
    PAYLOAD["body"] = json.dumps({"result": {"content": [{"type": "text", "text": json.dumps(rows)}]}}).encode()
    kw = dict(limit=3, min_score=0.5, deadline_s=4.0, url=url, creds_path="/x")
    t_off, t_on = [], []
    for i in range(41):
        for flag in ((False, True) if i % 2 == 0 else (True, False)):
            t0 = time.perf_counter()
            hits = gr.gbrain_search(q, router_facts=flag, **kw)
            block = gr.render_gbrain_block(hits)
            if flag and any(h.get("fact") for h in hits):   # prefetch() of the receiving turn
                block = gr.render_gbrain_block(gr.recheck_router_facts(hits, recv or ""))
            (t_on if flag else t_off).append(time.perf_counter() - t0)
            if flag:
                after = block
            else:
                before = block
    picked = [h for h in gr.gbrain_search(q, router_facts=True, **kw) if h.get("fact")]
    facts = [h for h in gr.recheck_router_facts(picked, recv or "") if h.get("fact")]
    rows_out.append({
        "event": eid, "set": v["set"], "Q": v.get("Q"), "ts": v["ts"], "query": q,
        "pages": [(p["slug"], p["rank"], p["router"]) for p in sorted(v["pages"] or [], key=lambda p: p["rank"])],
        "before_chars": len(before), "after_chars": len(after), "added_chars": len(after) - len(before),
        "facts": [{"slug": h["file"], "fact": h["fact"]} for h in facts], "picked": len(picked),
        "recv_state": recv_state, "recv_query": recv,
        "client_ms_off": statistics.median(t_off) * 1000, "client_ms_on": statistics.median(t_on) * 1000,
        "server_ms": v["lat_ms"], "g1_prev": v.get("g1_prev"), "g2_prev": v.get("g2_prev"),
        "size_fits": v.get("size_fits", True), "start_anchored_agrees": v.get("start_anchored_agrees", True),
        "before_block": before, "after_block": after,
    })
srv.shutdown()
json.dump(rows_out, open(D + "/replay.json", "w"), indent=1)


def pct(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p * (len(xs) - 1))))]


add = [r["added_chars"] for r in rows_out]
dl = [r["client_ms_on"] - r["client_ms_off"] for r in rows_out]
import collections
print("receiving turn:", dict(collections.Counter(r["recv_state"] for r in rows_out)))
print("searches", len(rows_out), "picked for the searched turn", sum(1 for r in rows_out if r["picked"]),
      "| fact delivered to the receiving turn", sum(1 for r in rows_out if r["facts"]),
      "facts", sum(len(r["facts"]) for r in rows_out))
print("no-fact searches byte-identical:", sum(1 for r in rows_out if not r["facts"] and r["before_block"] == r["after_block"]),
      "of", sum(1 for r in rows_out if not r["facts"]))
print("added chars all: median %d p90 %d max %d" % (pct(add, .5), pct(add, .9), max(add)))
fa = [a for a in add if a]
if fa:
    print("added chars when a fact shown: median %d p90 %d max %d" % (pct(fa, .5), pct(fa, .9), max(fa)))
print("client ms off: median %.3f p90 %.3f | on: median %.3f p90 %.3f | delta median %.3f p90 %.3f max %.3f" % (
    pct([r["client_ms_off"] for r in rows_out], .5), pct([r["client_ms_off"] for r in rows_out], .9),
    pct([r["client_ms_on"] for r in rows_out], .5), pct([r["client_ms_on"] for r in rows_out], .9),
    pct(dl, .5), pct(dl, .9), max(dl)))
sv = [r["server_ms"] for r in rows_out]
print("server search ms (unchanged request): median %d p90 %d" % (pct(sv, .5), pct(sv, .9)))
