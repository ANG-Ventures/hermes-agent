#!/usr/bin/env python3
# SCHEDULE: manual (CI suite limit_reason_lint on every PR that changes config/, fleet/ or scripts/; by hand)
# ci-pr-only: off a pull_request (a main train, a push, a hand run with no --base) it grades nothing and exits 0; a pull_request run with no readable base is rc 2 (cannot scan)
"""limit-reason-lint -- a limit a PR adds carries its written reason where it is set (owner rule, t_4b8a830d).

Graded: only lines a PR ADDS under SCOPE (`git diff -M`: a move or rename adds none) that set a name
matching max/maximum/limit/cap/concurren/slot/budget/ttl to a non-zero number (decimal or 0x hex). Each needs
`limit-reason: <why THIS number, 20+ chars besides card ids>` on the line or alone on the comment line above (JSON: the
sibling key `"<name>_reason": "<why>"` within one line, one quoted string). Fail = rc 1 naming file:line and the line to
add. No base (main train, push, hand run): exit 0. rc 2 = cannot scan, never a verdict. Skipped: tests/fixtures/
baselines and a generated file whose text says `limit-reason-skip: <why>`. Kill switch: state/limit-reason.off.
NAMED LIMITS (accepted): a row merged without CI is never noticed later; .conf/YAML/TOML are not read; names the pattern
misses; values written as expressions. A changed number on an unmarked line counts (it is an added line)."""
import argparse, os, re, subprocess, sys
from pathlib import Path
SCOPE = {"hermes-home": ("config", "fleet", "scripts"), "hermes-agent": ("gateway", "tools", "hermes_cli/config_defaults.py")}
NAME = r"(?:(?:^|_)max(?:_|$)|^max[a-z]|maximum|limit|(?:^|_)caps?(?:_|$)|_cap$|concurren|(?:^|_)slots?(?:_|$)|budget|(?:^|_)ttl(?:_|$))"
NUM = r"(-?(?:0[xXoObB][\da-fA-F_]+|\d[\d_.]*(?:[eE][-+]?\d+)?))"
ROW = re.compile(r"""["']([A-Za-z_][\w-]*)["']\s*:\s*""" + NUM + r"""|(?:^|[\s,(.])([A-Za-z_]\w*)\s*(?::\s*[\w\[\]., ]+)?=\s*(?:"?\$\{\w+:-)?["']?""" + NUM)
SKIP = re.compile(r"(^|/)(tests?|fixtures|baselines?)/|(^|/)test[-_][^/]*$|baseline|\.schema\.json$|^scripts/lints/limit-reason-lint\.py$")
FIX = "a measurement, an external ceiling, or an owner ruling + date"
def git(root, *a):
    return subprocess.run(["git", "-C", str(root), "-c", "core.quotePath=false", *a], capture_output=True, encoding="utf-8", errors="replace", check=True).stdout
def why_ok(text):
    return len(re.sub(r"\bt_[0-9a-f]{6,}\b|#\d+|[\s\W]+", " ", text).strip()) >= 20
def marked(lines, i, name):   # on the line, or alone on a comment line above; JSON: the sibling key's one quoted string
    own = [lines[i]] + [lines[i - 1]] * (i > 0 and lines[i - 1].lstrip().startswith("#"))
    return any((m := re.search(r"limit-reason:(.*)", s)) and why_ok(m.group(1)) for s in own) or any(
        (m := re.search(r'"%s_reason"\s*:\s*"((?:[^"\\]|\\.)*)"' % re.escape(name), s)) and why_ok(m.group(1)) for s in lines[max(i - 1, 0):i + 2])
def added(root, base, head):   # {path: [line numbers the diff base..head adds]} under the repo's SCOPE, renames detected
    out, path = {}, None
    for s in git(root, "diff", "-M", "-U0", "--no-color", "--no-ext-diff", base, head, "--", *SCOPE["hermes-agent" if (Path(root) / "hermes_cli").is_dir() else "hermes-home"]).split("\n"):
        if s.startswith("+++ "):
            path = s[6:].rstrip("\t") if s.startswith("+++ b/") else None
        elif s.startswith("@@") and path and (m := re.search(r"\+(\d+)(?:,(\d+))?", s)):
            out.setdefault(path, []).extend(range(int(m.group(1)), int(m.group(1)) + int(m.group(2) or 1)))
    return out
def main(argv=None):
    try:
        return grade(argv)
    except (subprocess.CalledProcessError, RuntimeError, OSError, ImportError, ValueError, KeyError, TypeError, IndexError) as e:   # never a verdict
        print("limit-reason: cannot scan: %s" % ": ".join(t.strip().splitlines()[0][:200] for t in (str(e), getattr(e, "stderr", None) or "") if t.strip()), file=sys.stderr)
        return 2
def grade(argv):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])   # [--base REF] [--head REF] [--root DIR]
    for k, v in (("--root", str(Path(__file__).resolve().parents[2])), ("--base", ""), ("--head", "HEAD")):
        ap.add_argument(k, default=v)
    a, bad = ap.parse_args(argv), []
    if (Path(a.root) / "state/limit-reason.off").exists(): return print("limit-reason: off (state/limit-reason.off): nothing graded") or 0
    if not a.base and (os.environ.get("GITHUB_EVENT_NAME") == "pull_request" or os.environ.get("LINT_SCOPE") == "pr"):
        sys.path.insert(0, str(Path(a.root) / "scripts/lib"))
        import lint_scope  # the PR base, as every scoped lint reads it; none -> rc 2 (cannot scan), never a pass
        a.base = os.environ.get("LINT_SCOPE_BASE") or lint_scope.pr_base(a.root)
        if not a.base: return print("limit-reason: cannot scan: a pull_request run with no PR base", file=sys.stderr) or 2
        lint_scope.ensure_commit(a.root, a.base)
    if not a.base: return print("limit-reason: no PR base (a main train, a push or a run by hand): nothing graded") or 0
    for path, nums in added(a.root, a.base, a.head).items():
        if SKIP.search(path) or not re.search(r"\.(py|sh|bash|json)$|^[^.]*$", path.rsplit("/", 1)[-1]): continue
        lines = (text := git(a.root, "show", "%s:%s" % (a.head, path))).split("\n")
        if (m := re.search(r"limit-reason-skip:(.*)", text)) and why_ok(m.group(1)): continue   # a generated file says why
        for n, m in ((n, m) for n in nums for m in ROW.finditer(lines[n - 1] if n <= len(lines) else "")):
            name, val = (m.group(1) or m.group(3)), (m.group(2) or m.group(4)).rstrip(".")
            if re.search(NAME, name, re.I) and name != "maxsplit" and re.sub(r"^-?0[xob]|[-0._]", "", val.lower()) and not marked(lines, n - 1, name):
                bad.append("%s:%d: %s = %s is a limit with no reason; add %s" % (path, n, name, val, '"%s_reason": "<why THIS number: %s>" beside it' % (name, FIX)
                           if path.endswith(".json") else "`# limit-reason: <why THIS number: %s>` on the line or alone on the line above" % FIX))
    print("\n".join(bad + ["limit-reason: %d added limit line(s) with no reason vs %s: %s" % (len(bad), a.base[:12], "FAIL" if bad else "ok")]))
    return 1 if bad else 0
if __name__ == "__main__":
    sys.exit(main())
