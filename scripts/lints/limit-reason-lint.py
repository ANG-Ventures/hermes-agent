#!/usr/bin/env python3
# SCHEDULE: manual (CI suite limit_reason_lint on every PR that changes config/, fleet/ or scripts/; by hand)
# ci-pr-only: off a pull_request (a main train, a hand run with no --base) it prints the count and exits 0; a pull_request run with no base is rc 2 (cannot scan)
"""limit-reason-lint -- every limit of ours carries its written reason where it is set (owner rule, t_4b8a830d).

A ROW is one line under the count file's `scope` dirs (read from git, tests/fixtures/baselines skipped) that sets a
NAME to a non-zero number (`NAME = 8`, `def f(max_x=3)`, `"max_x": 3`, `MAX_X=${MAX_X:-3}`) where NAME matches
max / maximum / limit / cap / concurren / slot / budget / ttl. It is MARKED when `limit-reason: <why this number>`
is on the line, or alone on a comment line just above (JSON: a sibling key `"<name>_reason": "<why>"` on the line above or below); the
why must be 20+ characters besides card ids (a measurement, an external ceiling, an owner ruling with its date).
A PR FAILS (rc 1) only for a row it adds or changes itself: an unmarked row no base row of the same file, name and
value accounts for (named with file:line; a renamed file's rows are accounted by the same name and value in a
base file the head no longer has), or a scope dir dropped or a skip entry added without a new `count_reason`, or a raise of the stored `count` without a new `count_reason`, or a lower
of it by more than the PR's own marked/removed rows. A row already on the base never fails a PR. No base (a main
train, a hand run): print the count, exit 0. rc 2 = cannot scan, never a verdict: a pull_request run with no base, a
missing base object, a count file that is not valid JSON, a failing git call. Unmarked total vs stored `count` is a notice that says the number to
write; above it, it names the rows merged without a reason. Skip: a generated table, listed under the count file's
`skip` with its formula. Kill switch: state/limit-reason.off.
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
def marked(lines, i, name):   # the marker on the line, or alone on a comment line above; JSON: the sibling key above or below
    own = [lines[i]] + [lines[i - 1]] * (i > 0 and lines[i - 1].lstrip().startswith("#"))   # a trailing marker marks its own line only
    return any((m := re.search(r"limit-reason:(.*)", s)) and why_ok(m.group(1)) for s in own) or any(
        (m := re.search(r'"%s_reason"\s*:\s*"(.*)"' % re.escape(name), s)) and why_ok(m.group(1)) for s in lines[max(i - 1, 0):i + 2])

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
def unaccounted(new, old, paths):
    """Rows of `new` that no row of `old` with the same file, name and value accounts for; then, a rename: an otherwise
    unaccounted row of `old` with the same name and value, in a file `paths` (the tree of `new`) no longer holds."""
    left, miss = {}, []
    for r in old:
        left.setdefault((r[0], r[2]), []).append(r[3])
    for r in new:
        vals = left.get((r[0], r[2]), [])
        vals.remove(r[3]) if r[3] in vals else miss.append(r)
    moved = [(k[1], v) for k, vals in left.items() if k[0] not in paths for v in vals]
    out = []
    for r in miss:
        moved.remove((r[2], r[3])) if (r[2], r[3]) in moved else out.append(r)
    return out
def tree(root, rev):
    return set(git(root, "ls-tree", "-r", "-z", "--name-only", rev).split("\0"))

def main(argv=None):
    try:
        return grade(argv)
    except (subprocess.CalledProcessError, RuntimeError, OSError, ImportError, ValueError, KeyError, TypeError) as e:   # never a verdict
        why = (getattr(e, "stderr", None) or "").strip().splitlines()
        print("limit-reason: cannot scan: %s%s" % (str(e).splitlines()[0][:200], ": " + why[0][:200] if why else ""), file=sys.stderr)
        return 2
def grade(argv):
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
        import lint_scope  # the PR base, as every scoped lint reads it; none -> rc 2 (cannot scan), never a pass
        a.base = os.environ.get("LINT_SCOPE_BASE") or lint_scope.pr_base(a.root)
        if not a.base:
            return print("limit-reason: a pull_request run with no PR base: cannot scan", file=sys.stderr) or 2
        lint_scope.ensure_commit(a.root, a.base)
    skip = {p for p, why in cfg.get("skip", {}).items() if why_ok(why)}   # a generated table: one stated formula sets every number
    unmarked = lambda rev: [r for r in rows(a.root, rev, cfg["scope"], skip) if not r[4]]
    head, bad, ref, n = unmarked(a.head), [], None, cfg["count"]
    if not a.base:
        print("limit-reason: no PR base (a main train or a run by hand): nothing graded")
    else:   # grade only what this PR adds or changes; a row already on the base never fails a PR
        has = subprocess.run(["git", "-C", str(a.root), "cat-file", "-e", "%s:%s" % (a.base, COUNT_FILE)], capture_output=True).returncode == 0
        bcfg = json.loads(git(a.root, "show", "%s:%s" % (a.base, COUNT_FILE))) if has else cfg   # no count file = the lint's first PR
        bn, bwhy = bcfg["count"], bcfg.get("count_reason")
        ref = base = unmarked(a.base)
        raise_ok = n > bn and cfg.get("count_reason") != bwhy and why_ok(cfg.get("count_reason", ""))
        if n > bn and not raise_ok:
            bad.append("%s: count raised %d -> %d without a new count_reason sentence (20+ characters)" % (COUNT_FILE, bn, n))
        if (set(bcfg["scope"]) - set(cfg["scope"]) or set(cfg.get("skip", {})) - set(bcfg.get("skip", {}))) and (
                cfg.get("count_reason") == bwhy or not why_ok(cfg.get("count_reason", ""))):
            bad.append("%s: scope dir dropped or skip entry added without a new count_reason sentence (20+ characters)" % COUNT_FILE)
        htree, btree = tree(a.root, a.head), tree(a.root, a.base)
        gone = len(unaccounted(base, head, btree))   # base rows this PR marks or removes
        if n < bn - gone:
            bad.append("%s: count lowered to %d but this PR marks or removes only %d rows: write %d" % (COUNT_FILE, n, gone, bn - gone))
        found = []
        for p, ln, k, v, _ in unaccounted(head, base, htree):
            was = [r[3] for r in base if r[0] == p and r[2] == k]
            same = len(was) == sum(1 for r in head if r[0] == p and r[2] == k)   # as many rows of this name as before: a changed value
            found.append("%s:%d: %s %s with no reason; %s" % (p, ln, k, ("changed %s -> %s" % ("/".join(sorted(set(was))), v)) if same else "= %s is a new limit" % v, fmt(p, k)))
        if raise_ok and len(found) <= n - bn:   # a parity merge: the count raise with its sentence admits these rows
            print("".join("limit-reason: admitted by the count raise: %s\n" % f for f in found), end="")
        else:
            bad += found
    if len(head) < n:
        print("limit-reason: notice: %d unmarked < stored %d: write \"count\": %d in %s" % (len(head), n, len(head), COUNT_FILE))
    elif len(head) > n:   # unmarked rows merged without this check (landings do not wait for CI)
        at = git(a.root, "log", "-1", "--format=%H", a.base or a.head, "--", COUNT_FILE).strip()
        slip = unaccounted(head if ref is None else ref, unmarked(at), tree(a.root, a.base or a.head)) if at else []
        print("limit-reason: notice: %d unmarked > stored %d: mark the rows below, merged with no reason since %s (the count stays %d), "
              "or write \"count\": %d with a new count_reason" % (len(head), n, at[:10] or "?", n, len(head)))
        show = 20   # limit-reason: one screen of a CI log; past it the rest is a count, the head of the list is enough to start marking
        print("".join("  %s:%d: %s = %s; %s\n" % (p, ln, k, v, fmt(p, k)) for p, ln, k, v, _ in slip[:show]), end="")
        print("  and %d more\n" % (len(slip) - show) if len(slip) > show else "", end="")
    print("\n".join(bad + ["limit-reason: %d unmarked (stored %d): %s" % (len(head), n, "FAIL" if bad else "ok")]))
    return 1 if bad else 0

if __name__ == "__main__":
    sys.exit(main())
