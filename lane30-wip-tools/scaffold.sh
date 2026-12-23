# scaffold.sh NN: fill every file you do not own, so that your files can be imported and tested.
# Run it in the root of your own staged merge, after your files are resolved. Never commit the result.
set -eu
git show FETCH_HEAD:docs/sync/review/LANES-20261222-s3.json > "$(git rev-parse --git-dir)/lanes.json"
LANE="$1" python3 - <<'PY'
import json, os, subprocess
def g(*a):
    return subprocess.run(["git", *a], check=True, capture_output=True).stdout
m = json.load(open(os.path.join(g("rev-parse", "--git-dir").decode().strip(), "lanes.json")))
mine = set(next(l for l in m["lanes"] if l["lane"] == os.environ["LANE"])["files"])
pre, stages = m["lane_00"], {}
for row in g("ls-files", "-u", "-z").decode().split("\0"):
    if row:
        meta, path = row.split("\t", 1)
        stages.setdefault(path, set()).add(meta.split()[2])
for path, st in stages.items():
    if path in mine:
        continue
    if path in pre["resolved"]:
        blob = g("show", "FETCH_HEAD:" + path)
    elif {"2", "3"} <= st:
        blob = g("show", ":3:" + path)      # upstream's side
    elif st == {"2"}:
        blob = g("show", ":2:" + path)      # fork file in a folder upstream renamed
    else:
        if os.path.exists(path):
            os.remove(path)                 # deleted on one side
        continue
    open(path, "wb").write(blob)
# Three stand-ins. Without them about 580 modules fail to import. Skipped where the real fix is there.
def patch(path, have, old, new):
    s = open(path, encoding="utf-8").read()
    if have not in s:
        open(path, "w", encoding="utf-8").write(s.replace(old, old + new, 1) if old else s + new)
patch("gateway/shutdown_watchdog.py", "DEFAULT_LIVENESS_STARVATION_LOAD_FACTOR", "",
      "\nDEFAULT_LIVENESS_STARVATION_LOAD_FACTOR, DEFAULT_LIVENESS_STARVATION_MAX_HOLD_S = 2.0, 900.0\n")
line = "from hermes_cli.auth_plugin_providers import HomeScopedRegistry  # mirrored rows are read per home\n"
patch("hermes_cli/auth.py", "insert_after", line,
      "HomeScopedRegistry.insert_after = lambda self, after, row: self.__setitem__(row.id, row)\n")
path = "tui_gateway/contracts/registry.py"
s = open(path, encoding="utf-8").read()
open(path, "w", encoding="utf-8").write(
    s.replace("_declare(CANONICAL_NAMESPACES, entry)", "_declare(CANONICAL_NAMESPACES, entry, sys._getframe(1).f_globals)"))
print("scaffold ready:", len(set(stages) - mine), "files filled")
PY

