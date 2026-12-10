"""t_0a6c1817 finding b: classify router files of one synced UTC day with no fact on a 'readable' page.
READ ONLY. Run on the Studio via stdin: ssh -n studio 'python3 - 2026-12-06' < t0a6_unreadable.py
Prints ids and counts only (no fact text)."""
import importlib.util, json, re, sys, glob, collections
from pathlib import Path

DAY = sys.argv[1] if len(sys.argv) > 1 else "2026-12-06"
home = Path.home()
spec = importlib.util.spec_from_file_location("cru", home / "gbrain/scripts/capture-router-usage.py")
cru = importlib.util.module_from_spec(spec); spec.loader.exec_module(cru)
filer = cru._filer()
brain = home / "gbrain/brain"
log_rows = []
for line in (brain / "inbox" / filer.LOG_NAME).read_text(encoding="utf-8").splitlines():
    try:
        log_rows.append(json.loads(line))
    except ValueError:
        pass
fact_pages = {}
for r in log_rows:
    if r.get("fact_id") and r.get("home_page"):
        fact_pages.setdefault(r["fact_id"], set()).add(r["home_page"])
for p in glob.glob(str(brain / "topics" / filer.JOURNAL_DIRNAME / "*.md")):
    for fid in re.findall(r"<!-- fact_id: (\S+) -->", Path(p).read_text(encoding="utf-8", errors="replace")):
        fact_pages.setdefault(fid, set()).add(p)
frame = cru.files_frame(brain, {DAY}, filer, log_rows)
pages = {p for v in frame.values() for f in v["facts"] for p in fact_pages.get(f, ())}
slug = {p: cru.slug_of(Path(p.replace(str(home / "gbrain" / "brain"), str(brain))), brain) for p in pages}
size = {}
for p in pages:
    lp = Path(p.replace(str(home / "gbrain" / "brain"), str(brain)))
    size[p] = lp.stat().st_size if lp.exists() else -1
wanted = sorted({s for s in slug.values() if s})
vals = ",".join("('" + s.replace("'", "''") + "')" for s in wanted)
rows = cru.psql("gbrain-pg", "select p.slug, count(c.id), count(c.embedding), coalesce(max(length(p.compiled_truth)+length(coalesce(p.timeline,''))),0), "
                "coalesce(p.frontmatter->>'embed_skip',''), coalesce(p.frontmatter->'content_flag'->>'reason','') "
                "from pages p join (values " + vals + ") v(s) on p.slug=v.s left join content_chunks c on c.page_id=p.id "
                "group by p.slug, p.frontmatter;")
pinfo = {}
for ln in rows:
    s, n, ne, b, skip, flag = ln.split("|")
    pinfo[s] = dict(chunks=int(n), embedded=int(ne), db_bytes=int(b), embed_skip=skip, flag=flag)

# fact-level: is the fact_id's text in a chunk of its page? (marker string search, ids only)
unread = {k: v for k, v in frame.items()
          if not any(slug.get(p) in pinfo and 0 <= size.get(p, -1) <= cru.OVERSIZED_BYTES
                     for f in v["facts"] for p in fact_pages.get(f, ()))}
fids = sorted({f for v in unread.values() for f in v["facts"]})
uslugs = sorted({slug[p] for v in unread.values() for f in v["facts"] for p in fact_pages.get(f, ()) if slug.get(p) in pinfo})
in_chunk = {}
if fids and uslugs:
    sv = ",".join("('" + s.replace("'", "''") + "')" for s in uslugs)
    want = set(fids)
    for ln in cru.psql("gbrain-pg", "select m[1], bool_or(c.embedding is not null), count(*) from content_chunks c "
                       "join pages p on p.id=c.page_id join (values " + sv + ") s(s) on p.slug=s.s "
                       "cross join lateral regexp_matches(c.chunk_text, 'fact_id: `?([0-9a-f]{16}:[0-9]+:[0-9a-f]{12})', 'g') m "
                       "group by m[1];"):
        f, emb, n = ln.split("|")
        if f in want:
            in_chunk[f] = (emb == "t", int(n))

cause = collections.Counter()
page_ct = collections.Counter()
fact_ct = collections.Counter()
ex = collections.defaultdict(list)
for k, v in unread.items():
    pgs = {p for f in v["facts"] for p in fact_pages.get(f, ())}
    if not v["facts"]:
        c = "no_fact_in_file"
    elif not pgs:
        c = "facts_not_filed_or_journaled"
    elif not any(slug.get(p) in pinfo for p in pgs):
        c = "pages_not_in_index"
    elif all(size.get(p, -1) > cru.OVERSIZED_BYTES for p in pgs if slug.get(p) in pinfo):
        c = "only_on_pages_over_500KB"
    else:
        c = "other"
    cause[c] += 1
    ex[c].append(k)
    for p in pgs:
        page_ct[(slug.get(p), size.get(p))] += 1
    for f in v["facts"]:
        fact_ct["fact_text_in_a_chunk" if f in in_chunk else "fact_text_in_no_chunk"] += 1
        if f in in_chunk:
            fact_ct["fact_chunk_embedded" if in_chunk[f][0] else "fact_chunk_not_embedded"] += 1

print(json.dumps({
    "day": DAY, "router_files": len(frame), "unreadable_files": len(unread),
    "unreadable_pct": round(100.0 * len(unread) / max(1, len(frame)), 1),
    "by_cause": cause, "examples": {c: sorted(v)[:3] for c, v in ex.items()},
    "facts_of_unreadable_files": fact_ct,
    "pages_of_unreadable_files": [
        {"slug": s, "file_bytes": b, "files": n, **pinfo.get(s, {})} for (s, b), n in page_ct.most_common(15)],
}, indent=1, default=dict))
