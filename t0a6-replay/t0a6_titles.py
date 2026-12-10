"""t_0a6c1817 replay step: titles of every page the matched searches returned (READ ONLY). stdin to the Studio."""
import json, subprocess, sys
slugs = json.loads(r'''SLUGS_JSON''')
vals = ",".join("('" + s.replace("'", "''") + "')" for s in slugs)
sql = ("BEGIN TRANSACTION READ ONLY;\n\\pset format unaligned\n\\pset tuples_only on\n"
       "SELECT json_object_agg(p.slug, p.title) FROM pages p JOIN (VALUES " + vals + ") v(s) ON p.slug = v.s;\nROLLBACK;\n")
r = subprocess.run(["docker", "exec", "-i", "gbrain-pg", "sh", "-c", 'psql -X -q -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"'],
                   input=sql, capture_output=True, text=True, timeout=600)
sys.stdout.write("\n".join(l for l in r.stdout.splitlines() if l.startswith("{")))
