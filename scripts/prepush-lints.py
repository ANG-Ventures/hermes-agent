#!/usr/bin/env python3
"""Refuse a branch push whose commit fails a lint CI blocks on (t_ea44d752).

The pool's git pre-push hook (hermes-home ``scripts/worker-pre-push.sh``, on every worker host) runs the pushed
checkout's own ``scripts/prepush-lints.py`` and refuses the push when it exits non-zero. This is that file for
hermes-agent: the pushed commit's own ``scripts/check --blocking`` on that commit, against its merge-base with main. CI does not hold a
merge here, so between 2026-12-26 and 12-29 ten pull requests merged with findings their own lint job had not
reported yet. ``scripts/pre_push.py`` is another thing: the opt-in hook of a contributor's clone
(``scripts/check --install-hook pre-push``).

Exit 1 refuses, and only for a finding the push adds. A failed check runs again on the merge-base; when every line it
prints was printed there too (line numbers and counts aside), the finding is main's: it is named and the push goes on.
Anything else (no merge-base, no Python 3.11, a crash of this file, of scripts/check or of one guard, the time limit)
prints one line that says why it was not judged and lets the push go on: CI still judges it.

Not judged: a push to main or a tag, a delete, a commit older than ``--blocking``, a lane push (HERMES_GH_LANE without
HERMES_PROFILE).

Off: ``PREPUSH_LINTS=0``, as in hermes-home. From a kanban worker (HERMES_KANBAN_TASK or HERMES_KANBAN_WORKSPACE, or a
checkout path that names a card) it also needs ``PREPUSH_LINTS_WHY`` with at least 20 characters; the bypass is written
to ``<git dir>/prepush-lints-bypass.jsonl`` and printed, for the handback to quote.

argv: ``<remote name> <remote url>``; stdin: git's pre-push ref lines. Runs on Python 3.9 (macOS) and starts
scripts/check with a newer one.
"""

import collections
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

TAG = "pre-push lints:"
TIME_LIMIT_S = 240  # limit-reason: a loaded pool host took 60 s; past this the push is not worth holding
WHY_MIN = 20  # limit-reason: hermes-home scripts/prepush-lints.py WHY_MIN
WORKER_ENV = ("HERMES_KANBAN_TASK", "HERMES_KANBAN_WORKSPACE")
_CARD = re.compile(r"(?:^|/)(?:kb-)?(t_[0-9a-f]{8})(?=/|$|[-_.])")
_BLOCK = re.compile(r"^=== (\S+) \((failed|ok)\) ===$")
_SNAPSHOT = re.compile(r"\S*hermes-check-(?:tree-[^/\\\s]+[/\\]tree|slice-[^/\\\s]+)[/\\]?")
# Any other temp path: a lint's self-test prints the random names it made, and main can be red on one. Only where a path
# starts: ``scripts/tmp/a.py`` is a file of the repository. macOS resolves its temp directory to /private/...
_TEMP = re.compile(r"(?<![^\s'\"(\[=:,])(?:/private)?" + re.escape(tempfile.gettempdir()) + r"[/\\][^\s'\":;,)]*")
# ``:27:5`` or ``:27,31`` after a path, and a number that stands alone (a count, "line 27", a source gutter). Digits
# inside a name, a rule id or an address (``test_case2.py``, ``E402``, ``10.0.0.5:8080``) say which finding it is and stay.
_POSITION = re.compile(r"(?<!\d):\d+(?::\d+|(?:,\d+)+)?(?!\w|\.\w)|(?<![\w.:/-])\d+(?![\w/-]|\.\w)")
# Closing lines whose words change with the findings: "1 error" against "2 errors", "docs stale" against "docs current".
_SUMMARY = re.compile(r"Found \d+ errors?\b|\[\*\] \d+ fixable\b|No fixes available \(|desktop design tokens: \d+ findings\b")
# A guard that prints one line per file however many findings it has: "a.py: 11 slots token(s), baseline 9",
# "a.py (3, baseline 1)", "site: write x5 > allowed 3", "a.py: 4 hit(s), baseline allows 2", "a.py: 5 > base 3",
# "a.yml: listens to 5 upstream workflows (max 3)". Or a row above what the file has, further off with each one removed:
# "a.py: 1 host-load comparisons, baseline 3 (lower", "a.py: f ssh: allowlist row is stale (count 3, 1 ungated now)".
_OVER_CAP = re.compile(r"(?<!\d)(\d+)\b\D{0,40}?(?:baseline(?: allows)?|> allowed|> allowlisted|> base|\(max) (\d+)\b"
                       r"|\(count (\d+), (\d+) ungated now\)")
# The same for a file with no allowance: "a.py:3,9: f: ungated ssh spawn (2x) not via", "a.py: 2 new host-load comparison(s)".
_UNLISTED = re.compile(r"\((\d+)x\) not via|(?<!\d)(\d+) new host-load")
# What a guard prints beside its findings: an allowance that can be lowered. "advisory \u2014" heads an indented list.
_ADVICE = ("note: ", "advisory: ", "INFO ")
_ADVICE_LIST = "advisory \u2014 "
# The checks scripts/check --changed judges on a copy of the changed files (its _CiStep.sliced_unless): 100 to 190 s each
# on the whole tree. The merge-base is judged on the same files, or whole when the push changes one of the paths named here.
_SLICED = {"spawn-site": (), "admission-decider": ("fleet/admission-decider-baseline.json",)}
_CRASH = "Traceback (most recent call last):"
_NEW_ENOUGH = "import sys; raise SystemExit(sys.version_info < (3, 11))"


def say(message):
    print("%s %s" % (TAG, message), file=sys.stderr, flush=True)


def not_judged(what, exc):
    """One line, whatever the exception's text holds."""
    why = "over the %d s limit" % TIME_LIMIT_S if isinstance(exc, subprocess.TimeoutExpired) else \
        "%s: %s" % (type(exc).__name__, " ".join(str(exc).split())[:300])
    say("%s not judged (%s); CI judges it" % (what, why))


def clean_env():
    """Git exports its own GIT_DIR and friends to a hook; a check that runs git elsewhere must not inherit them."""
    keep = ("GIT_SSH", "GIT_SSH_COMMAND", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM")
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_") or k in keep}


def git(top, *args):
    """stdout of a git command, "" when it fails."""
    done = subprocess.run(["git", "-C", top] + list(args), capture_output=True, text=True, encoding="utf-8",
                          errors="replace", env=clean_env(), stdin=subprocess.DEVNULL, timeout=60, check=False)
    return done.stdout.strip() if done.returncode == 0 else ""


def switched_off(top, refs):
    """None when the check is on, else the exit code of a push that turned it off."""
    if os.environ.get("PREPUSH_LINTS", "1").strip() != "0":
        return None
    workspace = os.environ.get(WORKER_ENV[1], "")
    cards = _CARD.findall(workspace + "/" + top)
    if not cards and not any(os.environ.get(name, "").strip() for name in WORKER_ENV):
        say("off (PREPUSH_LINTS=0)")
        return 0
    why = os.environ.get("PREPUSH_LINTS_WHY", "").strip()
    if len(why) < WHY_MIN:
        say('REFUSED: PREPUSH_LINTS=0 from a kanban worker needs PREPUSH_LINTS_WHY="<why, at least %d characters>".'
            " A finding main already has does not refuse, so push without PREPUSH_LINTS=0 first." % WHY_MIN)
        return 1
    row = json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                      "card": os.environ.get(WORKER_ENV[0], "").strip() or (cards[-1] if cards else ""),
                      "refs": [{"ref": ref[2], "sha": ref[1]} for ref in refs], "why": why}, sort_keys=True)
    path = os.path.join(git(top, "rev-parse", "--path-format=absolute", "--git-common-dir"), "prepush-lints-bypass.jsonl")
    try:
        with open(path, "a", encoding="utf-8") as ledger:
            ledger.write(row + "\n")
    except OSError as exc:
        say("REFUSED: PREPUSH_LINTS=0 could not be recorded in %s (%s)" % (path, exc))
        return 1
    say("off (PREPUSH_LINTS=0), recorded in %s. Quote this row in the handback:\n  %s" % (path, row))
    return 0


def python(top):
    """A Python 3.11+ for scripts/check: the checkout's own, ours, else a newer one on PATH; "" when there is none."""
    names = ["python3.%d" % minor for minor in (14, 13, 12, 11)] + ["python3"]
    paths = [os.path.join(top, ".venv", "bin", "python"), sys.executable] + [shutil.which(name) for name in names]
    for path in paths:
        if path and os.access(path, os.X_OK):
            if subprocess.run([path, "-c", _NEW_ENOUGH], stdin=subprocess.DEVNULL, timeout=30, check=False).returncode == 0:
                return path
    return ""


def merge_base(top, remote, sha):
    for ref in ("refs/remotes/%s/main" % remote, "refs/remotes/origin/main"):
        base = git(top, "merge-base", sha, ref)
        if base:
            return base
    return ""


def failures(report):
    """{check: its output lines} for each failed check in a scripts/check report."""
    out, name = {}, None
    for line in report.splitlines():
        block = _BLOCK.match(line)
        if block or line.startswith("scripts/check: "):
            name = block.group(1) if block and block.group(2) == "failed" else None
            if name:
                out[name] = []
        elif name:
            out[name].append(line)
    return out


def _comparable(lines):
    """Finding lines without what moves when nothing about them changed: the snapshot's path, positions and counts.

    A line off a file's allowance counts once per finding above or below it, so one more there is one more here.
    """
    out = collections.Counter()
    in_advice = False
    for line in lines:
        in_advice = line.startswith(_ADVICE_LIST) or (in_advice and line.startswith("  "))
        if in_advice or not line.strip() or line.startswith(_ADVICE) or _SUMMARY.match(line):
            continue
        over = _OVER_CAP.search(line)
        unlisted = _UNLISTED.search(line)
        counts = [int(number) for number in over.groups() if number] if over else []
        weight = max(1, abs(counts[0] - counts[1])) if over else \
            int(unlisted.group(1) or unlisted.group(2)) if unlisted else 1
        line = _UNLISTED.sub("unlisted", _OVER_CAP.sub("over", _TEMP.sub("TEMP", _SNAPSHOT.sub("", line))))
        out[_POSITION.sub("N", line).strip()] += weight
    return out


def added(head, base):
    """The failed checks that print a line at the pushed commit they do not print, as often, at the merge-base."""
    return [name for name, lines in head.items()
            if name not in base or _comparable(lines) - _comparable(base[name])]


def checker(top, sha, tmp):
    """(directory, environment) to run ``sha``'s own scripts/check in: the work tree may hold another one."""
    tree = os.path.join(tmp, "checker")
    os.mkdir(tree)
    # uv installs there, and a worker's push from execute_code has a PATH without it: no ruff, so nothing was judged.
    path = os.pathsep.join([os.environ.get("PATH", os.defpath), os.path.expanduser("~/.local/bin")])
    # concise: one line per finding. ruff's default also prints the source beside it, which an unrelated edit changes.
    env = dict(clean_env(), GIT_DIR=git(top, "rev-parse", "--absolute-git-dir"), PATH=path, RUFF_OUTPUT_FORMAT="concise")
    env.pop("GITHUB_ACTIONS", None)  # it adds ::group:: and ::error lines to a report of several checks, not to one of one
    # scripts/check and what it imports; the tree it judges is a snapshot it makes itself.
    subprocess.run(["git", "--work-tree=" + tree, "checkout", sha, "--", "scripts", "hermes_agent"], cwd=tree,
                   env=dict(env, GIT_INDEX_FILE=os.path.join(tmp, "index")), stdin=subprocess.DEVNULL,
                   capture_output=True, timeout=60, check=True)
    return tree, env


def check(py, where, deadline, *args):
    """(exit code, report) of the scripts/check that ``checker`` laid out."""
    tree, env = where
    done = subprocess.run([py, os.path.join(tree, "scripts", "check"), "--blocking"] + list(args), cwd=tree,
                          env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True, encoding="utf-8", errors="replace", timeout=max(1.0, deadline - time.monotonic()),
                          check=False)
    return done.returncode, done.stdout


def judge(py, top, remote, ref):
    """True when the push of this ref is refused. Whatever goes wrong here is this check's fault, not the push's."""
    try:
        with tempfile.TemporaryDirectory(prefix="hermes-prepush-") as tmp:
            return _judge(py, top, remote, ref, tmp)
    except Exception as exc:
        not_judged(ref[0], exc)
        return False


def _judge(py, top, remote, ref, tmp):
    start = time.monotonic()
    local, sha, target = ref[0], ref[1], ref[2]
    if not sha.strip("0") or target == "refs/heads/main" or target.startswith("refs/tags/"):
        return False
    if '"--blocking"' not in git(top, "show", sha + ":scripts/check"):
        say("%s not judged: its scripts/check has no --blocking (rebase on main to get it)" % local)
        return False
    base = merge_base(top, remote, sha)
    if not base:
        say("%s not judged: no merge-base with origin/main here (git fetch origin main); CI judges it" % local)
        return False
    if base == sha:
        return False
    deadline = start + TIME_LIMIT_S
    where = checker(top, sha, tmp)
    code, report = check(py, where, deadline, "--commit", sha, "--base", base)
    head = failures(report)
    if code != 0 and not head:
        last = (report.strip().splitlines() or ["no output"])[-1]
        say("%s not judged: scripts/check exited %d (%s); CI judges it" % (local, code, last[:300]))
        return False
    mine = []
    if head:
        at_base = {}
        sliced = [name for name in head if name in _SLICED and not (
            _SLICED[name] and git(top, "diff", "--name-only", "--no-renames", base, sha, "--", *_SLICED[name]))]
        for names, args in (([name for name in head if name not in sliced], ("--full", "--base", base)),
                            (sliced, ("--changed", "--base", sha))):
            if not names:
                continue
            code, report = check(py, where, deadline, "--only", ",".join(names), "--commit", base, *args)
            found = failures(report)
            if code != 0 and not found:
                say("%s not judged: scripts/check exited %d at the merge-base; CI judges it" % (local, code))
                return False
            at_base.update(found)
        crashed = [name for name in head if _CRASH in head[name] + at_base.get(name, [])]
        if crashed:
            say("not judged, the guard itself crashed: %s; CI judges it" % ", ".join(crashed))
            head = {name: lines for name, lines in head.items() if name not in crashed}
            if not head:
                return False
        mine = added(head, at_base)
        inherited = [name for name in head if name not in mine]
        if inherited:
            say("red before this push too, at the merge-base %s: %s" % (base[:12], ", ".join(inherited)))
    took = time.monotonic() - start
    if not mine:
        say("scripts/check --blocking on %s: nothing new red (%.0f s)" % (sha[:12], took))
        return False
    for name in mine:
        print("\n=== %s ===\n%s" % (name, "\n".join(head[name]).strip()), file=sys.stderr)
    say("REFUSED %s (%s): %s failed (%.0f s). CI blocks on the same." % (
        local, sha[:12], ", ".join(mine), took))
    say("  fix, commit, then: python3 scripts/check --changed --only %s   and push again" % ",".join(mine))
    say('  off for one push: PREPUSH_LINTS=0 PREPUSH_LINTS_WHY="<why, at least %d characters>"' % WHY_MIN)
    return True


def main(argv):
    remote = argv[0] if argv else "origin"
    refs = [line.split() for line in sys.stdin.read().splitlines() if len(line.split()) == 4]
    top = git(".", "rev-parse", "--show-toplevel") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if not refs or os.environ.get("PREPUSH_LINTS_RAN") == "1":
        return 0
    if os.environ.get("HERMES_GH_LANE", "").strip() and not os.environ.get("HERMES_PROFILE", "").strip():
        say("not judged: lane push (HERMES_GH_LANE)")
        return 0
    off = switched_off(top, refs)
    if off is not None:
        return off
    py = python(top)
    if not py:
        say("not judged: scripts/check needs Python 3.11 and this host has none on PATH; CI judges the push")
        return 0
    return int(any([judge(py, top, remote, ref) for ref in refs]))


if __name__ == "__main__":
    try:
        code = main(sys.argv[1:])
    except Exception as crash:
        not_judged("the push", crash)
        code = 0
    raise SystemExit(code)
