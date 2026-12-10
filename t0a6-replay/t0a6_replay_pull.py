"""t_0a6c1817 replay step 1 (READ ONLY on prod gbrain): every search with a capture-router page in its results
since feedback.enabled, with all its pages and ranks, plus the chunks (router lines only matter) of every router
page involved. Run on the Studio via stdin; prints one JSON document to stdout."""
import json, subprocess

def psql(sql):
    script = "BEGIN TRANSACTION READ ONLY;\nSET LOCAL statement_timeout='900s';\n\\pset format unaligned\n\\pset tuples_only on\n" + sql + "\nROLLBACK;\n"
    r = subprocess.run(["docker", "exec", "-i", "gbrain-pg", "sh", "-c",
                        'psql -X -q -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"'],
                       input=script, capture_output=True, text=True, timeout=1800)
    if r.returncode != 0:
        raise SystemExit(r.stderr[-800:])
    return [l for l in r.stdout.splitlines() if l.strip()]

RP = """rp AS (SELECT DISTINCT p.id AS page_id, p.source_id, p.slug FROM pages p JOIN content_chunks c ON c.page_id = p.id
   WHERE c.chunk_text ~ 'brain/inbox/[0-9]{4}-[0-9]{2}-[0-9]{2}/[0-9a-f]{16}[.]md')"""
ev = json.loads("\n".join(psql("""WITH %s,
hit AS (SELECT DISTINCT e.id FROM retrieval_events e JOIN retrieval_event_pages p ON p.event_id = e.id
        JOIN rp ON rp.source_id = p.source_id AND rp.slug = p.slug WHERE e.op IN ('search','query') AND p.rank < 5)
SELECT coalesce(json_agg(x ORDER BY x.ts), '[]') FROM (
  SELECT e.id, extract(epoch from e.created_at) AS ts, e.op, coalesce(o.client_name, e.client_id) AS client,
         (SELECT json_agg(json_build_object('slug', p.slug, 'rank', p.rank, 'router', rp.slug IS NOT NULL,
                 'hash', p.content_hash) ORDER BY p.rank)
            FROM retrieval_event_pages p LEFT JOIN rp ON rp.source_id = p.source_id AND rp.slug = p.slug
           WHERE p.event_id = e.id) AS pages
    FROM retrieval_events e JOIN hit ON hit.id = e.id LEFT JOIN oauth_clients o ON o.client_id = e.client_id) x;""" % RP)))
slugs = sorted({p["slug"] for e in ev for p in (e["pages"] or []) if p["router"]})
vals = ",".join("('" + s.replace("'", "''") + "')" for s in slugs)
chunks = json.loads("\n".join(psql("""SELECT coalesce(json_agg(json_build_object('slug', p.slug, 'title', p.title, 'idx', c.chunk_index,
  'src', c.chunk_source, 'text', c.chunk_text) ORDER BY p.slug, c.chunk_index), '[]')
  FROM pages p JOIN (VALUES %s) v(s) ON p.slug = v.s JOIN content_chunks c ON c.page_id = p.id
 WHERE c.chunk_text ~ 'brain/inbox/[0-9]{4}-[0-9]{2}-[0-9]{2}/[0-9a-f]{16}[.]md';""" % vals)))
total = psql("SELECT count(*) FROM retrieval_events WHERE op IN ('search','query');")[0]
print(json.dumps({"events": ev, "chunks": chunks, "all_events": int(total)}))
