#!/usr/bin/env python3
# SCHEDULE: manual (CI suite limit_reason_lint on every PR that changes config/, fleet/ or scripts/; by hand)
"""limit-reason-lint -- every limit of ours carries its written reason where it is set (owner rule, t_4b8a830d).

A ROW is one line under the count file's `scope` dirs (read from git, tests/fixtures/baselines skipped) that sets a
NAME to a non-zero number (`NAME = 8`, `def f(max_x=3)`, `"max_x": 3`, `MAX_X=${MAX_X:-3}`) where NAME matches
max / maximum / limit / cap / concurren / slot / budget / ttl. It is MARKED when `limit-reason: <why this number>`
is on the line or the line above (JSON: a sibling key `"<name>_reason": "<why>"` on the line above or below); the
why must be 20+ characters besides card ids (a measurement, an external ceiling, an owner ruling with its date).
FAILS (rc 1) when the unmarked count at HEAD is above the stored `count` (or above the base's own count on a PR),
or an unmarked row's value changed vs the base (same file and name). Lower `count` freely; raising it needs a new
`count_reason` sentence in the same PR. A generated table (one stated formula sets every number) is listed under the
count file's `skip` with that reason. Kill switch: state/limit-reason.off.
  python3 scripts/lints/limit-reason-lint.py [--base REF] [--head REF] [--root DIR]
"""
import argparse, json, os, re, subprocess, sys
from pathlib import Path
COUNT_FILE = "scripts/lints/limit-reason-count.json"
NAME = r"(?:(?:^|_)max(?:_|$)|^max[a-z]|maximum|limit|(?:^|_)caps?(?:_|$)|_cap$|concurren|(?:^|_)slots?(?:_|$)|budget|(?:^|_)ttl(?:_|$))"
ROW = re.compile(r"""["']([A-Za-z_][\w-]*)["']\s*:\s*(-?\d[\d_.]*(?:[eE][-+]?\d+)?)|(?:^|[\s,(.])([A-Za-z_]\w*)\s*(?::\s*[\w\[\]., ]+)?=\s*(?:"?\$\{\w+:-)?["']?(-?\d[\d_.]*(?:[eE][-+]?\d+)?)""")
SKIP = re.compile(r"(^|/)(tests?|fixtures|baselines?)/|(^|/)test[-_][^/]*$|baseline|\.schema\.json$")
def fmt(path, name):
    if path.endswith(".json"):
        return 'add a sibling key "%s_reason": "<why THIS number: a measurement, an external ceiling, or an owner ruling + date>"' % name
    return "add `# limit-reason: <why THIS number: a measurement, an external ceiling, or an owner ruling + date>` on the line or the line above"

def git(root, *a):
    return subprocess.run(["git", "-C", str(root), *a], capture_output=True, text=True, errors="replace", check=True).stdout

def why_ok(text):
    return len(re.sub(r"\bt_[0-9a-f]{6,}\b|#\d+|[\s\W]+", " ", text).strip()) >= 20

def marked(lines, i, name):
    near = lines[max(i - 1, 0):i + 2]
    if any((m := re.search(r"limit-reason:(.*)", s)) and why_ok(m.group(1)) for s in lines[max(i - 1, 0):i + 1]):
        return True
    return any((m := re.search(r'"%s_reason"\s*:\s*"(.*)"' % re.escape(name), s)) and why_ok(m.group(1)) for s in near)

def rows(root, rev, scope, skip=()):
    """[(path, line, name, value, marked)] for every row in the scope at rev."""
    out, files = [], []
    for ent in git(root, "ls-tree", "-r", "-z", rev, "--", *scope).split("\0"):
        meta, _, path = ent.partition("\t")
        if path and meta.split()[1] == "blob" and not SKIP.search(path) and path not in (COUNT_FILE, "scripts/lints/limit-reason-lint.py") and path not in skip and re.search(r"\.(py|sh|bash|json)$|^[^.]*$", path.rsplit("/", 1)[-1]):
            files.append((path, meta.split()[2]))
    blob, pos = subprocess.run(["git", "-C", str(root), "cat-file", "--batch"], input="".join(s + "\n" for _, s in files).encode(), capture_output=True, check=True).stdout, 0
    for path, _ in files:
        eol = blob.index(b"\n", pos)
        size = int(blob[pos:eol].split()[2])
        lines, pos = blob[eol + 1:eol + 1 + size].decode("utf-8", "replace").split("\n"), eol + 2 + size
        for i, s in enumerate(lines):
            for m in ROW.finditer(s):
                name, val = (m.group(1) or m.group(3)), (m.group(2) or m.group(4)).rstrip(".")
                if re.search(NAME, name, re.I) and name != "maxsplit" and re.sub(r"[0._]", "", val) not in ("", "-"):
                    out.append((path, i + 1, name, val, marked(lines, i, name)))
    return out

def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--root", default=str(Path(__file__).resolve().parents[2]))
    ap.add_argument("--base", default="")
    ap.add_argument("--head", default="HEAD")
    a = ap.parse_args(argv)
    if (Path(a.root) / "state/limit-reason.off").exists():
        return print("limit-reason: off (state/limit-reason.off): nothing graded") or 0
    cfg = json.loads(git(a.root, "show", "%s:%s" % (a.head, COUNT_FILE)))
    if not a.base and (os.environ.get("GITHUB_EVENT_NAME") == "pull_request" or os.environ.get("LINT_SCOPE") == "pr"):
        sys.path.insert(0, str(Path(a.root) / "scripts/lib"))
        import lint_scope  # the PR base, as every scoped lint reads it; none -> rc 2, never a pass
        a.base = os.environ.get("LINT_SCOPE_BASE") or lint_scope.pr_base(a.root) or sys.exit("limit-reason: a pull_request run with no PR base: could not grade")
        lint_scope.ensure_commit(a.root, a.base)
    skip = {p for p, why in cfg.get("skip", {}).items() if why_ok(why)}   # a generated table: one stated formula sets every number
    head = [r for r in rows(a.root, a.head, cfg["scope"], skip) if not r[4]]
    allowed, bad = cfg["count"], []
    if a.base:
        has = subprocess.run(["git", "-C", str(a.root), "cat-file", "-e", "%s:%s" % (a.base, COUNT_FILE)], capture_output=True).returncode == 0
        bcfg = json.loads(git(a.root, "show", "%s:%s" % (a.base, COUNT_FILE))) if has else {}   # {} = this lint's first PR
        base = [r for r in rows(a.root, a.base, cfg["scope"], skip) if not r[4]]
        raised = bcfg and cfg["count"] > bcfg["count"]
        if raised and (cfg.get("count_reason") == bcfg.get("count_reason") or not why_ok(cfg.get("count_reason", ""))):
            bad.append("%s: count raised %d -> %d without a new count_reason sentence (20+ characters)" % (COUNT_FILE, bcfg["count"], cfg["count"]))
        allowed = cfg["count"] if raised or not bcfg else min(cfg["count"], len(base))
        was, now = {}, {}
        for side, rs in ((was, base), (now, head)):
            for p, _, n, v, _ in rs:
                side.setdefault((p, n), []).append(v)
        left = {k: list(v) for k, v in was.items()}
        for p, ln, n, v, _ in head:   # a row no base row of the same file, name and value accounts for
            if v in left.get((p, n), ()):
                left[(p, n)].remove(v)
            elif len(now[(p, n)]) == len(was.get((p, n), ())):   # as many rows of this name as before: a changed value
                bad.append("%s:%d: %s changed %s -> %s with no reason; %s" % (p, ln, n, "/".join(sorted(set(was[(p, n)]))), v, fmt(p, n)))
            else:
                print("%s:%d: %s = %s is a new limit with no reason; %s" % (p, ln, n, v, fmt(p, n)))
    if len(head) > allowed:
        bad.append("%d unmarked limit rows, allowed %d: mark the new ones above (or delete them)" % (len(head), allowed))
    elif len(head) < cfg["count"]:
        print("limit-reason: %d unmarked < stored %d: lower `count` in %s to %d" % (len(head), cfg["count"], COUNT_FILE, len(head)))
    print("\n".join(bad + ["limit-reason: %d unmarked (stored %d, allowed %d): %s" % (len(head), cfg["count"], allowed, "FAIL" if bad else "ok")]))
    return 1 if bad else 0

if __name__ == "__main__":
    sys.exit(main())
