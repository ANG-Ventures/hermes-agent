#!/usr/bin/env python3
# SCHEDULE: manual (CI suite limit_reason_lint on every PR that changes config/, fleet/ or scripts/; by hand)
"""limit-reason-lint -- REPORT-ONLY: name each limit a PR adds with no written reason beside it (owner rule, t_4b8a830d).

Read: the lines `git diff -M base HEAD` ADDS (whole diff, renames detected, then only destination paths under SCOPE;
a move or rename adds none) that set a name matching max/maximum/limit/cap/concurren/slot/budget/ttl to a non-zero
number (decimal or 0x hex). A reason is `limit-reason: <why THIS number, 20+ chars besides card ids>` on the line or
alone on the comment line above (JSON: the sibling key `"<name>_reason": "<why>"`, one quoted string, within one
line). One line per finding: file:line, name, the line to add; also to $GITHUB_STEP_SUMMARY. Exit 0 on findings,
always; rc 2 only when it cannot run (a base or git call it cannot read). No --base (main train, push, hand run):
nothing read, exit 0. Skipped: tests/fixtures/baselines, comment-only lines, a generated file whose text says
`limit-reason-skip: <why>`. The weekly #logs count with and without a reason: hermes-home scripts/limit-reason-weekly.py.
NAMED MISSES (accepted): deleting a reason comment while the limit stays; a union annotation such as `x: int | None =
5`; timeouts are out of scope; .conf, YAML and TOML are not read; names the pattern misses; values written as
expressions; a row merged without CI is never read later."""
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
def scope(root):
    return SCOPE["hermes-agent" if (Path(root) / "hermes_cli").is_dir() else "hermes-home"]
def why_ok(text):
    return len(re.sub(r"\bt_[0-9a-f]{6,}\b|#\d+|[\s\W]+", " ", text).strip()) >= 20
def marked(lines, i, name):   # on the line, or alone on a comment line above; JSON: the sibling key's one quoted string
    own = [lines[i]] + [lines[i - 1]] * (i > 0 and lines[i - 1].lstrip().startswith("#"))
    return any((m := re.search(r"limit-reason:(.*)", s)) and why_ok(m.group(1)) for s in own) or any(
        (m := re.search(r'"%s_reason"\s*:\s*"((?:[^"\\]|\\.)*)"' % re.escape(name), s)) and why_ok(m.group(1)) for s in lines[max(i - 1, 0):i + 2])
def read(path):   # a file type this lint reads, outside tests/fixtures/baselines
    return not SKIP.search(path) and re.search(r"\.(py|sh|bash|json)$|^[^.]*$", path.rsplit("/", 1)[-1])
def limits(path, text, nums=None):   # (line, name, value, has_reason) for each limit set on lines nums (None: every line)
    if (m := re.search(r"limit-reason-skip:(.*)", text)) and why_ok(m.group(1)):
        return   # a generated file says why
    lines = text.split("\n")
    for n in (range(1, len(lines) + 1) if nums is None else nums):
        s = lines[n - 1] if n <= len(lines) else ""
        for m in ROW.finditer("" if s.lstrip().startswith(("#", "//")) else s):
            name, val = (m.group(1) or m.group(3)), (m.group(2) or m.group(4)).rstrip(".")
            if re.search(NAME, name, re.I) and name != "maxsplit" and re.sub(r"^-?0[xob]|[-0._]", "", val.lower()):
                yield n, name, val, marked(lines, n - 1, name)
def added(root, base):   # {path: [line numbers base..HEAD adds]}: the whole diff with renames, then destination paths in scope
    out, path, keep = {}, None, scope(root)
    for s in git(root, "diff", "-M", "-U0", "--no-color", "--no-ext-diff", base, "HEAD").split("\n"):
        if s.startswith("+++ "):
            path = s[6:].rstrip("\t") if s.startswith("+++ b/") else None
            path = path if path and any(path == k or path.startswith(k + "/") for k in keep) else None
        elif s.startswith("@@") and path and (m := re.search(r"\+(\d+)(?:,(\d+))?", s)):
            out.setdefault(path, []).extend(range(int(m.group(1)), int(m.group(1)) + int(m.group(2) or 1)))
    return out
def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--root", default=str(Path(__file__).resolve().parents[2]))
    ap.add_argument("--base", default="")
    a = ap.parse_args(argv)
    if not a.base:
        return print("limit-reason: no PR base (a main train, a push or a run by hand): nothing graded") or 0
    try:
        bad = ["%s:%d: %s = %s is a limit with no reason; add %s" % (path, n, name, val, '"%s_reason": "<why THIS number: %s>" beside it' % (name, FIX)
               if path.endswith(".json") else "`# limit-reason: <why THIS number: %s>` on the line or alone on the line above" % FIX)
               for path, nums in added(a.root, a.base).items() if read(path) for n, name, val, ok in limits(path, git(a.root, "show", "HEAD:" + path), nums) if not ok]
    except (subprocess.CalledProcessError, OSError) as e:   # cannot run: rc 2, never a verdict
        print("limit-reason: cannot scan: %s" % ": ".join(t.strip().splitlines()[0][:200] for t in (str(e), getattr(e, "stderr", None) or "") if t.strip()), file=sys.stderr)
        return 2
    tail = "limit-reason: %d added limit line(s) with no written reason vs %s (report only, never fails)" % (len(bad), a.base[:12])
    print("\n".join(bad + [tail]))
    try:   # the PR's job summary; a summary it cannot write changes nothing
        if bad and os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as fh:
                fh.write("### limit-reason (report only)\n" + "".join("- `%s`\n" % b for b in bad) + tail + "\n")
    except OSError as e:
        print("limit-reason: job summary not written: %s" % e, file=sys.stderr)
    return 0
if __name__ == "__main__":
    sys.exit(main())
