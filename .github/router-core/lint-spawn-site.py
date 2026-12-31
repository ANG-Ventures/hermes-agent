#!/usr/bin/env python3
# SCHEDULE: manual (CI lint: ci.yml lints-fast step lf_spawn_site_lint; no cron row)
# reconcile-deps: scripts/lib/external_roots.py scripts/lib/fleet_root.py scripts/lib/scan_scope.py
# reconcile-deps: scripts/fleet-drift-watch.sh scripts/owner-worker-setup.sh scripts/parakeet-asr-watchdog.sh
# reconcile-deps: scripts/ace-ai-ops-drift-nightly.sh scripts/boost-exit-check.sh scripts/cliproxy-lineage-probe.sh
"""lint-spawn-site: every place the fleet SPAWNS work on a host goes through the router (Router Core spec v5 §7.1, card t_3ca3dbc6).

WHY: the router (allocd, Card A) only balances what it is asked about. A spawn that never calls
alloc_client / placement.admit is invisible to the reservation ledger, so the next admit scores that host as
emptier than it is (the 10-12 failures: four generators, four private views of "free"). This lint is the
ratchet that makes the cutover (Card B) finish: today's ungated sites are grandfathered with an expiry, a NEW
ungated site is red.

SPAWN SITE (one per (file, enclosing function, kind); a function with three ssh calls is one key, count 3):
  ssh             subprocess run/Popen/call/check_*/os.system/asyncio.create_subprocess_* whose argv starts
                  with ssh (a literal, a `*ssh*` helper call or name, `ssh_cmd() + [...]`), or a shell line
                  running ssh. A literal non-fleet target (github.com, localhost, 127.0.0.1, a client's Mac) is not a spawn.
                  A call through a parameter or local bound to one of those (`run=subprocess.run` default,
                  `r = subprocess.run`, `functools.partial(subprocess.run, ...)`, inherited by nested functions)
                  is that call; a parameter with no such default (a test fake) is not.
                  HANDOFF (t_72312655): an ssh argv built in a function and handed to an executor is a spawn of
                  THAT function, whoever runs it: a call that also passes a subprocess callable (`_send(argv,
                  runner)`, runner=subprocess.run) or calls a function of this file whose parameter defaults to one
                  (`def _go(argv, run=subprocess.run)`). An argv only logged, printed or compared is not.
                  HELPER-EXECUTOR (t_836987d2), the same property with no runner default: a function (or
                  `name = lambda ..`) of this file that runs one of its PARAMETERS as a subprocess argv (`def _run(argv):
                  subprocess.run(argv)`, also `list(argv)`, `argv + [..]`, `[*argv, ..]`, or through another such
                  function) is an executor; an ssh argv bound to that parameter is an ssh spawn of the CALLER. A
                  method counts only as `self.m(..)` / `cls.m(..)` and only when `m` is an executor defined in the
                  SAME class body as the calling method (the innermost enclosing class; a nested class is its own
                  class); another object's `x.m(..)` is not file-local. ACCEPTED LIMIT: an executor INHERITED from a
                  base class (in this file or another) is not counted; no MRO or base lookup is done.
  docker-run      `docker run` / `docker container run` (argv or shell), INCLUDING a `docker run` script handed
                  to a `*ssh*` helper in the same function (the ci_runner_pool.start shape)
  systemd-run     systemd-run
  kickstart       launchctl kickstart
  workflow-run    gh workflow run
  runner-mint     a CI runner registration (generate-jitconfig / actions/runners/registration-token)
  kanban-dispatch `hermes|hermes kanban dispatch`
  named           a call to a known spawn entrypoint in another repo's tree (NAMED_SPAWNS: the dispatcher's
                  _default_spawn, Prism's start_arm)

GATED (AST/scope based, never line distance): the spawn carries a reservation bound in the SAME function.
  python  the function binds a name from an admit call (`d, rid = placement.admit(...)`,
          `rid = alloc_client.admit(...)`; receiver named *alloc* / *placement* / pl) and the spawn call
          references that name, or passes `reservation_id=`, or its env carries ALLOC_RESERVATION (a literal
          in the call, or an env name the function filled with ALLOC_RESERVATION).
  bash    the function (or top level) sets ALLOC_RESERVATION from `alloc-admit` BEFORE the spawn line.
  bash    (t_667c1690) a whole line before the spawn, in the same function, refuses without the reservation:
          `[ -n "${ALLOC_RESERVATION:-}" ] || { echo why >&2; exit|return N; }` (N >= 1; the caller admitted).
  bash    EXEMPT (t_a93526ab, until Card B ships alloc-admit): a whole line reading EXACTLY
          `# spawn-site: supervisor-singleton <row-id>` (indent allowed) inside the function an unexpired row of
          fleet/spawn-singletons.json {"sites": [{id, path, function, reason, expires, fn_sha}]} names, where fn_sha is
          the sha256 of that function's RAW BYTES: from its one header line, exactly `<function>() {`, through the
          first later line that is exactly `}`. No decoding, stripping or shell parsing: any edit re-pins. Every spawn
          in that function is gated. Red: a malformed pragma, an unlisted / expired / other-path id, a missing or
          repeated header, a pragma outside the function, a hash mismatch ("function changed"), a function with no
          spawn, an id used twice in the tree, a row no pragma names (stale). A malformed list is blind (rc 2); an
          absent one lists nothing.

DOOR CONSUMPTION (t_a951b32b; rule text at DOOR_BASH_LINE). THREAT MODEL: a `consumes: door` row catches ACCIDENTAL
drift at an allowlisted spawn site (the pinned function is edited and the door call goes missing, moves, or is
shadowed by a second definition of the name). It does NOT try to catch deliberate obfuscation inside our own repo
(a name built at runtime, sourced or generated code); spawn-site files are review-gated (Prism plus an operator) and
review is the control for that. The runtime door cannot see a path that never calls it, so this lint is the only
check on accidental drift. A finding that needs deliberate obfuscation is by design; one an ordinary edit reaches is
fixed.

DOOR SITES fleet/door-sites.json {"sites": [{path, function, fn_sha, why}]} (t_e66b68c3): a Python start boundary
that spawns nothing gets the same Python door rule, with no spawn count. A bash path is refused; a missing function,
a stale fn_sha or a missing call is red. Same threat model.

ALLOWLIST fleet/spawn-allowlist.json: {"sites": [{path, scope, kind, count, reason, expires}]}. A row covers
up to `count` ungated spawns of that key until `expires` (YYYY-MM-DD, inclusive). Red when: an ungated site has
no row, or more spawns than its count; a row is expired; a row is stale (its key is gone or now has fewer
ungated spawns: lower the count / delete the row, so the list only shrinks). The seeded rows ARE the cutover
inventory for Card B. Never add a row for new code: call alloc_client.
ROW CLASS (t_667c1690): a row may carry `"class": "readprobe" | "control" | "own-allocator" | "safety-drill" |
"fixed-host" | "ci-job"` (and a one-line `reason`) INSTEAD of `expires`: it never expires, and the class must be EARNED at every site of the row
(ROW_CLASSES below): a read probe shows a timeout of at most 300 s on the whole ssh call and a visible remote command
that does not detach; a control action shows a visible remote command whose every verb is a control verb, holds no
docker-run / runner-mint / workflow-run and does not pick its host from the pool; an own-allocator file imports its
allocator; a fixed-host row (t_915772da) is an ssh or systemd-run whose function holds no docker-run / runner-mint /
workflow-run and does not pick its host, with a reason of its own that says what runs and why only that machine can
run it: the lint cannot read those two facts, so the reason is the reviewed claim, as for the one-shot; a ci-job row
(t_b812e37e) is a docker-run on the runner of a CI job GitHub has already placed: a workflow or action of this repo runs
the script. A classed row that does not earn its class is red; the stale check is unchanged. A row with no class keeps
needing an expiry. `--differential REF` (run by hand, nothing in CI runs it) proves this lint finds every site the
lint at REF finds, each command-position drop listed with its reason.
Known limits of the classes (t_6e5d04b6; stated, not checked): a readprobe's `timeout` bounds the LOCAL ssh client,
not the remote command, which can keep running after the client is killed (`ssh -f` and a command handed to `at` /
`batch` are refused as detach forms, but the bound is still local); `systemctl start <unit>` is a control verb
whatever the unit does, so a control row can start a long job through a unit.
SHELL COMMAND POSITION (t_667c1690): a shell ssh / systemd-run / launchctl / docker / gh / hermes word counts only in
command position (see _sh_cmdpos): never a `read` target, a `[ x = ssh ]` operand, prose in a message, or the
value of GIT_SSH_COMMAND.

NO ROW (t_4bb97725; Ace, Discord 1587064679996592343): an ssh site whose whole remote command runs only NO_ROW_VERBS
(test, true, id, sha256sum: they change nothing on the host) needs no row, and a row that still counts it is stale.
Same limit as the classes: an argument filled in at run time (`test -d $DEST`) is not read.

ALLOWED BY NAME (t_b812e37e): the sites of ALLOWED_SITES need no row; each has its reason there.

OPERATOR ONE-SHOT (t_9a970a74): a script a person runs by hand against a fixed appliance or host (enroll an
agent, install an add-on, edit a DNS rewrite) places no work, so the router has nothing to balance. Such a file
declares it with a whole-line comment in its first 20 lines:
    # spawn-site-oneshot: <why this is a hand-run one-shot, >= 10 chars>
and its ssh sites (kind ssh ONLY; docker-run, systemd-run, ... still need a gate or a row) are exempt. Red when:
the marker has no reason; the file also carries a `# SCHEDULE:` header that is not `manual` (a scheduled job is
not a one-shot); the marked file has no ssh site left (stale marker). An unmarked ssh stays red.

SCHEDULED READ PROBE (t_d56918cb): a scheduled monitor whose ssh only runs a fixed read-only command on another host
(a SMART read) places no work: the Studio side is an idle ssh client. Booking it against the Studio's cpu line refused
every remote read of ssd-wear's tick while the Studio was busy (12-13: 16 of 18 hosts `no_headroom`, cpu_busy 0.92
over the line on its own, so no footprint could pass). Such a file declares the ONE function that holds those ssh
calls with a whole-line header comment in its first 20 lines (one line per function):
    # spawn-site-readprobe: <function> <why this ssh is a fixed read-only probe, >= 10 chars>
and the ssh sites in THAT function (kind ssh ONLY, that scope only) are exempt. Red when: the reason is short; the
file has no non-manual `# SCHEDULE:` header (a hand-run script uses spawn-site-oneshot); the named function has no
ssh site (stale marker). Read-only and fixed-command are the reviewed claim of the reason, as for the one-shot. The
caller keeps its own bound on parallel reads (ssd-wear: READ_WORKERS).

S6: a lint that scans nothing is RED, never clean (empty scan root, or zero files read -> rc 1).
Exit 0 clean (silent), 1 findings (one line each), 2 blind (allowlist unreadable/invalid).
  --root DIR          lint another tree (default: the checkout this script lives in)
  --allowlist F       allowlist path (default <root>/fleet/spawn-allowlist.json)
  --today YYYY-MM-DD  the date expiry is judged against (default: today, local)
  --list              print every spawn site with its verdict, exit 0
  --seed-allowlist    write every currently ungated site as a row (keeps existing reasons/expiries). ONE-TIME
                      seeding tool; re-running it to make a new site green defeats the lint.
  --selftest          prove red and green on fixtures
  --check-allowlist --base REF --main REF
                      (t_262713ff) a row THIS tree adds to the allowlist (absent at --base, the PR base) whose key
                      --main (the main tip, fetched fresh) already has is RED: two PRs fixing one main red each add
                      the same row, both green on their own base, main red on the duplicate (#7443/#7445/#7447).
                      Also RED: a key twice in this tree's file. No scan; exit 0 clean, 1 findings, 2 a ref unreadable.
"""
from __future__ import annotations

import argparse
import ast
import bisect
import copy
import datetime as dt
import hashlib
import heapq
import io
import itertools
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import tokenize
import warnings
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
from scan_scope import is_live_source  # noqa: E402  scripts/retired/ + scripts/attic/: not live source

HERE = Path(__file__).resolve().parent
# CODE ROOT: inspect/install this checkout, including linked worktrees; never the shared fleet state.
DEFAULT_ROOT = HERE.parent
ALLOWLIST = "fleet/spawn-allowlist.json"
DOOR_SITES = "fleet/door-sites.json"   # t_e66b68c3: Python start boundaries that spawn nothing (see door_site_findings)
SINGLETONS = "fleet/spawn-singletons.json"   # t_a93526ab: fn_sha-pinned supervisor-singleton rows (see docstring)
SEED_EXPIRES = "2027-01-15"
SEED_REASON = ("grandfathered when the spawn-site lint landed (t_3ca3dbc6); Card B cutover inventory: route it "
               "through alloc_client.admit / placement.admit (or ALLOC_RESERVATION from alloc-admit), then delete")

SCAN_EXT = (".py", ".sh", ".bash")
EXCLUDE = re.compile(r"(^|/)(tests?|fixtures|\.venv|venv|node_modules|retired|_archive|archive|__pycache__)/"
                     r"|^plans/|(^|/)test_[^/]*\.py$|_test\.py$|(^|/)conftest\.py$")
# cheap pre-filter: a file with none of these cannot hold a spawn
PREFILTER = re.compile(r"ssh|docker|systemd-run|kickstart|workflow|jitconfig|registration-token|kanban|"
                       r"_default_spawn|start_arm")
# Extensionless shebang scripts are scanned only under these top-level dirs. The CI trigger (.github/ci/suites.json
# lf_spawn_site_lint) and the autocommit gate (scripts/lib/main-gate-set.json spawn-site-lint#2) must list
# `<dir>/**` for each, plus **/*.py **/*.sh **/*.bash; lint() checks that parity, so scan surface == trigger surface.
EXTLESS_DIRS = ("scripts", "fleet", "bin", "profiles", "skills-shared", "var", "cron", "hooks")
TRIGGER_GLOBS = ("**/*.py", "**/*.sh", "**/*.bash") + tuple(f"{d}/**" for d in EXTLESS_DIRS)
ARGV_CAP = 32   # tokens kept per bound argv (cmd.append in a loop)
NAMED_SPAWNS = frozenset(("_default_spawn", "start_arm"))
# 100.84.24.94 is a client's own Mac (skill ganymede-operations): the router has no row for it and places nothing there.
NON_FLEET = re.compile(r"^(?:[\w.-]+@)?(?:github\.com|gitlab\.com|localhost|127\.0\.0\.1|::1|100\.84\.24\.94)$")

SUBP_ATTR = frozenset(("run", "Popen", "call", "check_call", "check_output"))
SUBP_MOD = frozenset(("subprocess", "sp", "_sp", "_subprocess"))
OS_ATTR = frozenset(("system", "popen", "execv", "execvp", "execve", "execvpe", "execl", "execlp", "execle",
                     "execlpe", "spawnv", "spawnvp", "spawnve", "spawnvpe", "spawnl", "spawnlp", "spawnle", "spawnlpe",
                     "posix_spawn", "posix_spawnp"))
ASYNC_ATTR = frozenset(("create_subprocess_exec", "create_subprocess_shell"))
BARE_SUBP = frozenset(("run", "call", "check_call", "check_output", "Popen", "getoutput", "getstatusoutput"))
EXEC_V = re.compile(r"^(?:execv|execvp|execve|execvpe|spawnv|spawnvp|spawnve|spawnvpe|posix_spawn|posix_spawnp)$")
EXEC_L = re.compile(r"^(?:execl|execlp|execle|execlpe|spawnl|spawnlp|spawnle|spawnlpe)$")

# `docker [global opts] run` / `docker [global opts] container run` (`docker --host X run img`, `docker -H X run`)
DOCKER_RUN = re.compile(r"\bdocker(?:\s+-\S+(?:\s+[^\s-]\S*)?)*\s+(?:container\s+)?run\b")
DOCKER_VALUE_OPTS = frozenset(("--config", "-c", "--context", "-H", "--host", "-l", "--log-level", "--tlscacert",
                               "--tlscert", "--tlskey"))
# shell-text kinds, ordered; the ssh rule is the generic one, so it is checked LAST
SHELL_KINDS = (
    ("docker-run", DOCKER_RUN),
    ("systemd-run", re.compile(r"(?:^|[\s;|&(`\"'])systemd-run(?:\s|$)")),
    ("kickstart", re.compile(r"\blaunchctl\s+kickstart\b")),
    ("workflow-run", re.compile(r"\bgh\s+workflow\s+run\b")),
    ("runner-mint", re.compile(r"generate-jitconfig|actions/runners/registration-token")),
    ("kanban-dispatch", re.compile(r"\b(?:hermes|hermes)\s+kanban\s+dispatch\b")),
)
SHELL_SSH = re.compile(r"(?:^|[\s;|&(`\"'])(?:sudo\s+)?(?:/usr/bin/)?ssh((?:\s+-\S+(?:\s+[^\s-]\S*)?)*)\s+([^\s;|&)]+)")
# `ssh -G` (print resolved config), `-V` (version), `-Q` (query algorithms) never open a connection (t_dbe07131):
# the pre-push keepalive check `ssh -G git@github.com` is config resolution, not a spawn
SSH_ARG_FLAGS = frozenset("BbcDEeFIiJLlmOoPpRSWw")   # -P <tag> takes an operand too (Prism 33d81aeb3e7c)


def _ssh_noconnect(opts) -> bool:
    """True when ssh's options carry -G/-V/-Q. Only the option prefix counts: the walk stops at the host operand
    (the first token not starting with "-", after skipping the operand of every SSH_ARG_FLAGS option), so a
    remote command's flags (`ssh host ls -G`) never exempt the spawn (Prism a95bfcad2fce). Bundled flags are
    walked up to the first operand-taking letter (`-lG host`: G is -l's operand). A non-literal argv element
    ends the walk (unknown, still a spawn). Shell text fails closed (t_9a579e40): it is split with shell quoting
    (`-i "/tmp/key -G"` is ONE operand, Prism 659d6121556c; an unbalanced quote is unknown), and a token the walk
    reaches that holds `$` or a backtick, flag or operand, may expand to anything (`ssh -i $KEY -G h` with KEY empty
    makes `-G` -i's operand and connects; `-$G`): unknown, still a spawn (Prism aad0e01e377b, 8092b537bd59)."""
    if isinstance(opts, str):
        raw = _sh_words(opts)
        if raw is None:
            return False
        toks = [None if ("$" in w or "`" in w) else shlex.split(w)[0] for w in raw]
    else:
        toks = list(opts)
    i = 0
    while i < len(toks):
        t = toks[i]
        if not isinstance(t, str) or not t.startswith("-") or t == "-" or t.startswith("--"):
            return False
        i += 1
        for j, ch in enumerate(t[1:], 1):
            if ch in "GVQ":
                return True
            if ch in SSH_ARG_FLAGS:
                if j == len(t) - 1:
                    if i < len(toks) and toks[i] is None:
                        return False   # an expandable operand: what follows it is unknown
                    i += 1   # operand is the next token (`-o X`, `-i key`, `-p 22`)
                break
    return False


def _sh_words(text: str) -> list[str] | None:
    """The raw shell words of ``text`` (quotes kept), split on unquoted whitespace; None on an unbalanced quote."""
    out, cur, q, i = [], [], None, 0
    while i < len(text):
        c = text[i]
        if q:
            cur.append(c)
            if c == q:
                q = None
            elif c == "\\" and q == '"' and i + 1 < len(text):
                cur.append(text[i + 1])
                i += 1
        elif c in "'\"":
            q = c
            cur.append(c)
        elif c == "\\" and i + 1 < len(text):
            cur.append(text[i:i + 2])
            i += 1
        elif c.isspace():
            if cur:
                out.append("".join(cur))
                cur = []
        else:
            cur.append(c)
        i += 1
    if q:
        return None
    if cur:
        out.append("".join(cur))
    return out


def _ssh_shell_opts(m) -> str:
    """The option prefix of one SHELL_SSH match: group(1), plus group(2) only when it is itself an option (`ssh -V`
    at end of line). group(2) is otherwise the host, and nothing past it is ssh's (t_dbe07131)."""
    g2 = m.group(2)
    return m.group(1) + (" " + g2 if g2.startswith("-") else "")


SH_NOISE = re.compile(r"^\s*(?:echo|printf|say|log|_log|warn|info|die|err|usage|note|fail)\b")
SH_FUNC = re.compile(r"^(\s*)(?:function\s+)?([A-Za-z_][\w:.-]*)\s*\(\)\s*\{?\s*(?:#.*)?$|^(\s*)function\s+([A-Za-z_][\w:.-]*)\s*\{\s*$")
SH_SUBST = re.compile(r"\$\([^()]*\)|`[^`]*`")
SH_GATE = re.compile(r"ALLOC_RESERVATION=.*\balloc-admit\b")
# t_667c1690: a whole line that REFUSES (exit / return non-zero) when ALLOC_RESERVATION is empty gates the spawns after
# it in the same scope, as an admit does: `[ -n "${ALLOC_RESERVATION:-}" ] || { echo why >&2; return 2; }`
SH_REFUSE = re.compile(r'^\[\[?\s+-n\s+"\$\{ALLOC_RESERVATION(?::-)?\}"\s+\]\]?\s+\|\|\s+\{[^|{}]*;\s*(?:exit|return)\s+'
                       r'[1-9]\d*\s*;\s*\}\s*$')
SINGLETON_PREFIX = "# spawn-site: supervisor-singleton"
SINGLETON_PRAGMA = re.compile(r"# spawn-site: supervisor-singleton ([A-Za-z0-9][A-Za-z0-9_.-]*)")
SINGLETON_KEYS = ("id", "path", "function", "reason", "expires", "fn_sha")
# python literal proof: the reservation is being SET (shell `ALLOC_RESERVATION=<x>` or a dict key), not merely named
ONESHOT_RE = re.compile(r"^\s*#\s*spawn-site-oneshot:(.*)$")
ONESHOT_HEAD_LINES = 20
ONESHOT_MIN_REASON = 10
READPROBE_RE = re.compile(r"^\s*#\s*spawn-site-readprobe:\s*(\S*)\s*(.*)$")   # t_d56918cb: <function> <why>
SCHEDULE_HDR = re.compile(r"^\s*#\s*SCHEDULE:\s*(\S*)")
PY_LITERAL_GATE = re.compile(r"(?<![-\w])ALLOC_RESERVATION\s*[=:]|[\"']ALLOC_RESERVATION[\"']\s*:")


# ---------------------------------------------------------------- file discovery
def scan_files(root: Path, strict: bool = False) -> list[str]:
    try:   # t_d2e13ffa: a release root's .git is dead: ask its home, scan what the release holds
        import fleet_root  # noqa: PLC0415  lazy: a fixture tree that copies only this lint + scan_scope has no copy
        home = fleet_root.release_home(root)
    except ImportError:
        home = None
    try:
        p = subprocess.run(["git", "-C", home or str(root), "ls-files", "-z"], capture_output=True, timeout=120)
        tracked = [f for f in p.stdout.decode("utf-8", "replace").split("\0") if f] if p.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        tracked = None
    if home and tracked is not None:
        tracked = [f for f in tracked if os.path.lexists(root / f)]
    if tracked is None:   # not a git tree (fixtures): walk it
        tracked = [str(Path(dp, n).relative_to(root)) for dp, _, ns in os.walk(root) for n in ns]
    out = []
    for f in sorted(tracked):
        if EXCLUDE.search(f) or not is_live_source(f):
            continue
        if f.endswith(SCAN_EXT):
            out.append(f)
        elif "." not in f.rsplit("/", 1)[-1] and f.split("/", 1)[0] in EXTLESS_DIRS and "/" in f:
            if (root / f).is_dir():   # a gitlink (submodule) is a directory, not a script; never a read error
                continue
            try:
                with open(root / f, "rb") as fh:
                    head = fh.readline(200)
            except OSError:
                if strict:
                    raise
                continue
            if head.startswith(b"#!") and (b"python" in head or b"sh" in head):
                out.append(f)
    return out


def is_python(path: str, text: str) -> bool:
    return path.endswith(".py") or (not path.endswith(SCAN_EXT) and text.startswith("#!") and "python" in text.split("\n", 1)[0])


# ---------------------------------------------------------------- python
def _name(node) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Call):
        return _name(node.func)
    return ""


def _recv(node) -> str:
    return node.value.id if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) else ""


def _literal_text(node) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) and isinstance(v.value, str) else "\x00" for v in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Mod)):
        a, b = _literal_text(node.left), _literal_text(node.right)
        if a is not None or b is not None:
            return (a or "\x00") + (b or "\x00")
    return None


def _all_text(node) -> str:
    """Every string literal under node, joined (for 'docker run' / runner-mint inside a built script)."""
    parts = []
    for n in ast.walk(node):
        if isinstance(n, ast.Constant) and isinstance(n.value, str):
            parts.append(n.value)
    return "\n".join(parts)


def _is_subprocess_call(call: ast.Call, bare: frozenset = frozenset()) -> bool:
    f = call.func
    if isinstance(f, ast.Attribute):
        r = _recv(f)
        if f.attr in SUBP_ATTR and (r in SUBP_MOD or f.attr == "Popen"):
            return True
        if f.attr in OS_ATTR and r == "os":
            return True
        if f.attr in ASYNC_ATTR:
            return True
    if isinstance(f, ast.Name) and (f.id in ("Popen", "check_output", "check_call", "create_subprocess_exec",
                                             "create_subprocess_shell") or f.id in bare):
        return True
    return False


def _is_partial(call) -> bool:
    return isinstance(call, ast.Call) and _name(call.func) == "partial" and bool(call.args)


def _runner_ref(node, bare: frozenset, known: dict) -> list:
    """[(subprocess ref, baked positional args)]: every subprocess callable ``node`` may evaluate to: `subprocess.run`,
    a bare-imported `run`, a name already bound to one (or more) in ``known``, or `functools.partial(<one of those>,
    *args)` (t_c59fff64: `def collect_remote(host, log_dir, run=subprocess.run)` spawned ssh through `run(...)`
    unseen). Empty for anything else. AST only: nothing is evaluated."""
    if isinstance(node, ast.Name) and node.id in known:
        return list(known[node.id])
    if isinstance(node, (ast.Name, ast.Attribute)) and \
            _is_subprocess_call(ast.Call(func=node, args=[], keywords=[]), bare):
        return [(node, [])]
    if _is_partial(node):
        return [(r, [*b, *node.args[1:]]) for r, b in _runner_ref(node.args[0], bare, known)]
    if isinstance(node, ast.Subscript) and isinstance(node.value, (ast.ListComp, ast.GeneratorExp, ast.SetComp)):
        # `[lr for _ in xs][0]`: an element of a comprehension; its own targets shadow (t_8ad18b12)
        own = {t.id for g in node.value.generators for t in ast.walk(g.target) if isinstance(t, ast.Name)}
        return _runner_ref(node.value.elt, bare - own, {k: v for k, v in known.items() if k not in own})
    return []


def _add_alts(known: dict, nm: str, alts: list) -> bool:
    if not alts:   # an assignment with no runner alternative records nothing (an empty entry would mask the
        return False   # bare-import fallback in _runner_ref, Prism b100b2d9f80a)
    cur = known.setdefault(nm, [])
    seen = {(ast.dump(r), tuple(map(ast.dump, b))) for r, b in cur}
    grew = False
    for r, b in alts:
        k = (ast.dump(r), tuple(map(ast.dump, b)))
        if k not in seen:   # no cap: a dropped alternative could be the subprocess one (Prism b68d2fca7e3b)
            seen.add(k)
            cur.append((r, b))
            grew = True
    return grew


_DEFS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)


def _own_assigns(body: list) -> list:
    """[(name, value)] of the plain-name assignments a scope body makes itself (nested def/class bodies excluded)."""
    out = []
    for st in body:
        if isinstance(st, _DEFS):
            continue   # its body is its own scope (_walk_own(st) would yield the def's own statements)
        for n in [st, *_walk_own(st)]:
            if isinstance(n, (ast.Assign, ast.AnnAssign)) and n.value is not None:
                for t in (n.targets if isinstance(n, ast.Assign) else [n.target]):
                    if isinstance(t, ast.Name):
                        out.append((t.id, n.value))
    return out


def _fn_locals(f) -> set:
    """Names local to function ``f``: its parameters and the names it assigns without `global` / `nonlocal`."""
    a = f.args
    params = {x.arg for x in (*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg) if x is not None}
    return params | ({nm for nm, _ in _own_assigns(f.body)} - _declared(f.body, (ast.Global, ast.Nonlocal)))


def _declared(body: list, kind) -> set:
    """Names a scope body declares `global` / `nonlocal` (``kind``: one ast class or a tuple)."""
    return {g for st in body if not isinstance(st, _DEFS) for n in [st, *_walk_own(st)]
            if isinstance(n, kind) for g in n.names}


def _scope_runners(node, body: list, bare: frozenset, inherited: dict, module: dict | None = None) -> dict:
    """name -> [(subprocess ref, baked args)] for the callables a scope reaches subprocess through: a parameter whose
    DEFAULT is one, a local `x = <one>` / `x = partial(<one>, ..)`, or an enclosing scope's binding not shadowed
    here. MAY: every assignment in the scope is one alternative (one branch binding `run = partial(.., ['echo'])`
    leaves the other branch's `run = subprocess.run`, Prism 8fd7ab674141). A name assigned in a function is local
    there, so it never sees the enclosing binding (`runner = fake; invoke = runner` is not subprocess, Prism
    ce17a6dacbd1); at module level an assignment may not run, so the import binding stays an alternative. A
    parameter with no default (or another default) shadows the enclosing binding: a test fake `run` is not a spawn.
    Nested def/class bodies are their own scopes and never bind here (Prism 95af992489bd). ``module``: the module
    environment; names this scope declares `global` resolve there for its body, AFTER its defaults (Prism ca74728a46c7)."""
    known = {k: list(v) for k, v in inherited.items()}
    is_fn = isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))
    params: set[str] = set()
    if is_fn:
        a = node.args
        pos = [*a.posonlyargs, *a.args]
        defaults = [None] * (len(pos) - len(a.defaults)) + list(a.defaults)
        for arg, d in [*zip(pos, defaults), *zip(a.kwonlyargs, a.kw_defaults)]:
            params.add(arg.arg)
            ref = _runner_ref(d, bare, inherited) if d is not None else []   # defaults run in the enclosing scope
            known.pop(arg.arg, None)
            if ref:
                known[arg.arg] = ref
        for x in (a.vararg, a.kwarg):
            if x is not None:
                params.add(x.arg)
                known.pop(x.arg, None)
    if module is not None:   # the body's `global lr` reads the module's lr; the defaults above ran in the enclosing
        for g in _declared(body, ast.Global):   # scope (`def middle(run=lr): global lr`, Prism ca74728a46c7)
            if g in module:
                known[g] = list(module[g])
            else:
                known.pop(g, None)
    assigns = _own_assigns(body)
    own_names = {nm for nm, _ in assigns}   # shadowing is decided by THIS scope's assignments only: a nested def's
    # `nonlocal x` may bind past this function to an outer x, so it never makes x local here (Prism de3afa4559bd)
    # a nested function's assignment to a name it declares `global` (any depth) binds the module's name, and one it
    # declares `nonlocal` binds this function's: both are alternatives HERE (`def install(): global runner;
    # runner = subprocess.run`, Prism f64f05e33ae3). Its own locals never are (Prism 95af992489bd).
    kind = ast.Nonlocal if is_fn else ast.Global
    exports = []   # (def, enclosing functions, names it binds here): the value resolves in the DEFINING scope
    # (Prism 093e422a62c5), i.e. through every function between here and the def (Prism 5434b042f044)
    # ONLY there: the exported right-hand side is never also resolved here, where a name it reads may be bound to
    # something else (`lr = subprocess.run` here, `lr = print` local to the exporter, Prism b7d07f333edc)
    export_names: set[str] = set()
    for d, chain in _walk_chain(node):
        # a class body may declare `global` / `nonlocal` too (`class Install: global runner; runner = ..`): same export
        if d is not node and isinstance(d, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names = _declared(d.body, kind)
            if is_fn:   # `nonlocal x` two defs deep binds HERE unless a function between binds x (t_8ad18b12)
                names -= {nm for f in chain for nm in _fn_locals(f)}
            own = {nm for nm, _ in _own_assigns(d.body) if nm in names}
            export_names |= own
            if own:
                exports.append((d, chain, own))
    if is_fn:
        # `global x` / `nonlocal x` names are not local: the enclosing binding stays reachable (Prism 087ccd93f08c)
        decl = _declared(body, (ast.Global, ast.Nonlocal))
        for nm in own_names - params - decl:
            known.pop(nm, None)   # local throughout the function: the enclosing binding is unreachable
    else:
        decl = set()
    for nm in own_names | export_names if not is_fn else decl:
        if nm not in known:
            plain = _runner_ref(ast.Name(id=nm, ctx=ast.Load()), bare, {})
            if plain:   # `from subprocess import run`, then a `run = ...` that may not run: the import stays an
                known[nm] = plain   # alternative (module level, or a `global run` in a function, Prism b100b2d9f80a)
    # alias chains (`r = run; rr = partial(r, ..)`) resolve in any source order: each round extends every chain by at
    # least one binding, so one round per binding reaches the fixpoint; a fixed count drops long exported chains
    # (five reverse-ordered installers, Prism e694e43ce56f). Still bounded: a `r = partial(r, ..)` cycle stops.
    for _ in range(len(assigns) + sum(len(n) for _d, _c, n in exports) + 1):
        grew = False
        for nm, v in assigns:
            grew = _add_alts(known, nm, _runner_ref(v, bare, known)) or grew
        for d, chain, names in exports:   # `def install(): global runner; lr = subprocess.run; runner = lr`
            enc = known
            mod = None if is_fn else known   # names a step declares `global` resolve in the MODULE, not a shadowing
            # enclosing local, for that step's body and everything nested in it (Prism c6cf4728910b)
            for f in chain:   # `def outer(): lr = subprocess.run; def install(): global runner; runner = lr`
                enc = _scope_runners(f, f.body, bare, enc, mod)
            dk = _scope_runners(d, d.body, bare, enc, mod)
            for nm in names:
                grew = _add_alts(known, nm, dk.get(nm, [])) or grew
        if not grew:
            break
    return {k: v for k, v in known.items() if v}


def _call_argv(call: ast.Call) -> list:
    """The node(s) that hold the spawned argv: positional or `args=`; exec-style calls (os.execl*, spawnl*,
    create_subprocess_exec) pass one token per positional argument, os.execv*/spawnv*/posix_spawn* pass a list."""
    attr = _name(call.func)
    pos = list(call.args)
    if not pos:
        kw = next((k.value for k in call.keywords if k.arg in ("args", "cmd", "command")), None)
        return [kw] if kw is not None else []
    if EXEC_V.match(attr):
        idx = 2 if attr.startswith("spawn") else 1
        return [pos[idx]] if len(pos) > idx else pos[:1]
    if EXEC_L.match(attr):
        return pos[2:] if attr.startswith("spawn") else pos[1:]
    if attr == "create_subprocess_exec":
        return pos
    return pos[:1]


def _argv_head(node, known: dict | None = None, prog: bool = False) -> list:
    """The FULL argv tokens (never truncated: an endpoint can sit after the 4th token): str for a literal, 'SSH' for
    an ssh helper, None for unknown. ``known`` maps a local name to the argv it was bound to (`cmd = [...]`).
    ``prog``: a leading name bound to one token is that token (`[cmd, 'ci-box', ..]`); _heads takes this view AS
    WELL AS the plain one, never instead of it, so a binding the flow cannot prove keeps main's reading (t_8ad18b12)."""
    known = known or {}
    if isinstance(node, ast.Name) and node.id in known:
        return list(known[node.id])
    if _sub_key(node) in known:   # `cmd['a']` with cmd = {'a': ['ssh', ..]} (t_8ad18b12)
        return list(known[_sub_key(node)])
    if isinstance(node, (ast.List, ast.Tuple)):
        out = []
        for e in node.elts:
            t = _literal_text(e)
            b = known.get(e.id) if isinstance(e, ast.Name) else None
            if t is not None and "\x00" not in t:
                out.append(t)
            elif prog and b is not None and len(b) == 1 and isinstance(b[0], str) and not out:
                out.append(b[0])   # `[prog, 'ci-box', 'job']` with prog = '/usr/bin/ssh' (t_8ad18b12)
            elif isinstance(e, ast.Starred):
                sub = _argv_head(e.value, known, prog)
                out += sub if sub else [None]
            elif "ssh" in _name(e).lower() and not isinstance(e, ast.Constant) and not out:
                out.append("SSH")
            else:
                out.append(None)
        return out
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _argv_head(node.left, known, prog) + _argv_head(node.right, known, prog)
    if isinstance(node, (ast.Call, ast.Name, ast.Attribute)) and "ssh" in _name(node).lower():
        dest = _literal_text(node.args[0]) if isinstance(node, ast.Call) and _name(node) == "ssh_cmd" and node.args else None
        # ssh_run.ssh_cmd(<literal destination>, ..) is read as the argv it returns
        return ["ssh", dest] if dest and NON_FLEET.match(dest) else ["SSH"]  # process-helper: ok -- a pattern this lint reads, never run
    t = _literal_text(node)
    if t is not None:
        return [t]   # a shell string: classified as text
    return []


def _sub_key(node) -> str | None:
    """The argv-binding key of `name['k']` (a constant str/int key), or None. A dict literal bound to a name binds
    each such element under this key, so `run(cmd['a'])` sees the argv the dict carried (t_8ad18b12)."""
    if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) and isinstance(node.slice, ast.Constant) \
            and isinstance(node.slice.value, (str, int)):
        return f"{node.value.id}[{node.slice.value!r}]"
    return None


def _docker_globals(head: list) -> tuple[int, bool]:
    """(index of the subcommand of docker argv ``head``, True when a global option names another daemon): the walk skips
    docker's global options and their operands."""
    i, away = 1, False
    while i < len(head) and isinstance(head[i], str) and head[i].startswith("-"):
        away = away or bool(re.match(r"--(?:host|context)(?:=|$)|-[Dv]*[Hc]", head[i]))
        i += 2 if head[i] in DOCKER_VALUE_OPTS else 1
    return i, away


def _classify_argv(head: list) -> str | None:
    if not head:
        return None
    first = head[0]
    if first == "SSH":
        return "ssh"
    if not isinstance(first, str):
        return None
    if len(head) == 1 and (" " in first.strip() or "\n" in first):   # a shell command string
        return _classify_shell_text(first)
    base = os.path.basename(first.strip())
    rest = [h for h in head[1:] if isinstance(h, str)]
    if base == "ssh":
        if _ssh_noconnect(head[1:]):
            return None
        tgt = next((h for h in head[1:] if isinstance(h, str) and not h.startswith("-")), None)
        if tgt is not None and NON_FLEET.match(tgt) and head.index(tgt) == 1:
            return None
        return "ssh"
    if base == "docker":
        i = _docker_globals(head)[0]
        if head[i:i + 1] == ["run"] or head[i:i + 2] == ["container", "run"]:
            return "docker-run"
    if base == "systemd-run":
        return "systemd-run"
    if base == "launchctl" and head[1:2] == ["kickstart"]:
        return "kickstart"
    if base == "gh" and head[1:3] == ["workflow", "run"]:
        return "workflow-run"
    if base in ("hermes", "hermes") and head[1:3] == ["kanban", "dispatch"]:
        return "kanban-dispatch"
    if base == "gh" and any("generate-jitconfig" in h or "runners/registration-token" in h for h in rest):
        return "runner-mint"
    return None


def _classify_shell_text(text: str) -> str | None:
    return _classify_shell_at(text)[0]


def _classify_shell_at(text: str) -> tuple[str | None, int]:
    """(kind, offset of the matched spawn in text): the offset maps a joined continuation back to its physical line."""
    for kind, rx in SHELL_KINDS:
        m = rx.search(text)
        if m:
            return kind, m.start()
    m = next((m for m in SHELL_SSH.finditer(text) if not _ssh_noconnect(_ssh_shell_opts(m))
              and m.group(2).strip("\"'")), None)   # a quote-only host is no target (t_80e00c87)
    if m and not NON_FLEET.match(m.group(2).strip("\"'")):
        return "ssh", m.start()
    return None, 0


class _PyScope:
    def __init__(self, name: str, node, body: list):
        self.name, self.node, self.body = name, node, body


class _St:
    """Abstract state at one program point. MAY facts (a spawn is classified if ANY path could bind it): argv
    (name -> set of possible argv heads), docker, mint. MUST facts (a spawn is gated only if EVERY path binds the
    reservation): admit, env. Joins: may = union, must = intersection."""
    __slots__ = ("argv", "docker", "mint", "admit", "env", "alias")

    def __init__(self, argv=None):
        self.argv: dict[str, set] = {k: set(v) for k, v in (argv or {}).items()}
        self.docker: set[str] = set()
        self.mint: set[str] = set()
        self.admit: set[str] = set()
        self.env: set[str] = set()
        self.alias: set[frozenset] = set()   # MAY: {a, b} may name the same mapping (`alias = env`)

    def copy(self) -> "_St":
        c = _St(self.argv)
        c.docker, c.mint, c.admit, c.env = set(self.docker), set(self.mint), set(self.admit), set(self.env)
        c.alias = set(self.alias)
        return c

    def join(self, o: "_St") -> "_St":
        c = self.copy()
        for k, v in o.argv.items():
            c.argv.setdefault(k, set()).update(v)
        c.docker |= o.docker
        c.mint |= o.mint
        c.admit &= o.admit
        c.env &= o.env
        c.alias |= o.alias
        return c

    def key(self):
        return (tuple(sorted((k, tuple(sorted(map(repr, v)))) for k, v in self.argv.items())),
                tuple(sorted(self.docker)), tuple(sorted(self.mint)), tuple(sorted(self.admit)), tuple(sorted(self.env)),
                tuple(sorted(tuple(sorted(a)) for a in self.alias)))


def _rebound(targets) -> set[str]:
    """Names an assignment REBINDS (a plain name, or one unpacked from a tuple/list); `env[k] = v` / `o.a = v`
    mutate, they do not rebind."""
    out: set[str] = set()
    todo = list(targets)
    while todo:
        t = todo.pop()
        if isinstance(t, ast.Name):
            out.add(t.id)
        elif isinstance(t, (ast.Tuple, ast.List)):
            todo += t.elts
        elif isinstance(t, ast.Starred):
            todo.append(t.value)
    return out


def _whole_names(v) -> set[str]:
    """Names whose whole mapping flows into v: an alias (`e2 = env`), `{**env}`, `dict(env, ...)`, `dict(**env)`,
    `env.copy()`, `copy.copy(env)`, `env | {...}`. A selected key (`{"PATH": env["PATH"]}`) does not."""
    if isinstance(v, ast.Name):
        return {v.id}
    if isinstance(v, ast.Dict):
        return {x.id for k, x in zip(v.keys, v.values) if k is None and isinstance(x, ast.Name)}
    if isinstance(v, ast.BinOp) and isinstance(v.op, ast.BitOr):
        return _whole_names(v.left) | _whole_names(v.right)
    if isinstance(v, ast.Call):
        fn = _name(v.func)
        if fn in ("copy", "deepcopy") and isinstance(v.func, ast.Attribute) and isinstance(v.func.value, ast.Name) \
                and v.func.value.id not in ("copy",):
            return {v.func.value.id}   # env.copy()
        if fn in ("dict", "copy", "deepcopy"):
            return {a.id for a in v.args[:1] if isinstance(a, ast.Name)} | {
                k.value.id for k in v.keywords if k.arg is None and isinstance(k.value, ast.Name)}
    return set()


class _PickArm(ast.NodeTransformer):
    """Replace each `a if c else b` with one arm: bit i of ``bits`` picks the i-th IfExp's orelse (default body)."""

    def __init__(self, bits: tuple):
        self.bits, self.i = bits, 0

    def visit_IfExp(self, n):
        b = self.bits[self.i] if self.i < len(self.bits) else 0
        self.i += 1
        return self.visit(n.orelse if b else n.body)


def _arms(node) -> list:
    """node with every conditional expression resolved each way (MAY alternatives; first 3 IfExps, 8 combos)."""
    k = sum(isinstance(x, ast.IfExp) for x in ast.walk(node))
    if not k:
        return [node]
    return [_PickArm(bits).visit(copy.deepcopy(node)) for bits in itertools.product((0, 1), repeat=min(k, 3))]


def _heads(node, st: _St) -> list:
    """Every argv head node can have: one per conditional arm and per combination of the possible bindings of the
    names it uses (capped)."""
    out, seen = [], set()
    for arm in _arms(node):
        used = sorted({k for x in ast.walk(arm) for k in [x.id if isinstance(x, ast.Name) else _sub_key(x)]
                       if k is not None and st.argv.get(k)})
        views: list[dict] = [{}]
        for nm in used:
            views = [dict(v, **{nm: list(h)}) for v in views for h in st.argv[nm]]
            if len(views) > 32:
                break
        if len(views) > 32:   # truncating: rank EVERY composed view of the arm, then keep 32 (t_540a3e9a). Ranking
            # one name's alternatives against a single view loses a spawn that composes only under a later view
            # of another name (Prism 8ca6f3c667ce, 753c64420f1d). Lazy product, O(32) memory, hash-seed-free key.
            def rank(combo):
                v = dict(zip(used, map(list, combo)))
                return [((not k, not _spawnish(c), repr(c), repr(combo)), v, k)
                        for c in (_argv_head(arm, v), _argv_head(arm, v, True)) for k in [_classify_argv(c)]]
            alts = [sorted(st.argv[nm], key=repr) for nm in used]
            best: dict = {}   # one view per distinct composed head BEFORE the cap (Prism 7f9bc8fca3a7), BOTH
            # views' heads ranked, so a program-name head never hides behind its view's plain head (6772d0283d54)
            kinds: dict = {}  # best view per spawn KIND, reserved before the cap fills: 32 docker-run heads
            # outranked the one ssh head and dropped the ssh kind (Prism c348201f0295)
            for key, v, k in itertools.chain.from_iterable(map(rank, itertools.product(*alts))):
                best[key[2]] = min(best.get(key[2], (key, v)), (key, v), key=lambda kv: kv[0])
                if k:
                    kinds[k] = min(kinds.get(k, (key, v)), (key, v), key=lambda kv: kv[0])
            keep = sorted(kinds.values(), key=lambda kv: kv[0])[:32]
            taken = {kv[0][2] for kv in keep}
            keep += heapq.nsmallest(32 - len(keep), (kv for kv in best.values() if kv[0][2] not in taken),
                                    key=lambda kv: kv[0])
            views = [v for _, v in sorted(keep, key=lambda kv: kv[0])]
        for v in views:
            for h in (_argv_head(arm, v), _argv_head(arm, v, True)):
                if repr(h) not in seen:
                    seen.add(repr(h))
                    out.append(h)
    return out


def _drop(st: _St, names) -> None:
    for nm in names:
        st.argv.pop(nm, None)
        for k in [k for k in st.argv if k.startswith(nm + "[")]:   # its dict-element bindings (`cmd['a']`)
            del st.argv[k]
    st.docker -= names
    st.mint -= names
    st.admit -= names
    st.env -= names
    # rebinding the middle of a chain (`a = env; b = a; a = {}`) leaves env and b naming one mapping: connect the
    # rebound name's neighbours before its edges go (Prism 91c6c5c1db77). Eliminate one name at a time and exclude
    # only that name, so names rebound in the SAME call (`a, b = {}, {}` over env~a~b~c) still bridge env~c
    # (Prism 73953ef77e50)
    for nm in names:
        nb = {o for a in st.alias if nm in a for o in a} - {nm}
        st.alias |= {frozenset((x, y)) for x in nb for y in nb if x < y}
        st.alias = {a for a in st.alias if nm not in a}


def _unreserve(st: _St, names) -> None:
    """The reservation is removed from the mapping these names hold (`del env[K]`, `env.pop(K)`, `env.clear()`):
    every name that MAY alias that mapping loses it too (`alias = env; del env[K]; run(env=alias)`, Prism
    302a431d5e5b)."""
    hit, todo = set(names), list(names)
    while todo:
        nm = todo.pop()
        for a in st.alias:
            if nm in a:
                for o in a - hit:
                    hit.add(o)
                    todo.append(o)
    st.env -= hit


def _grow(st: _St, nm: str, ext, may: bool) -> None:
    """argv[nm] += ext, BOUNDED: an append/`+=` in a loop grows the argv every pass, and only the head decides the
    kind, so ARGV_CAP tokens and 8 alternatives keep the loop fixpoint finite and cheap. A head whose first token
    is unknown can never classify; it is dropped, so a generic `rows = []; rows.append(x)` is not carried."""
    grown = {(tuple(h) + tuple(e))[:ARGV_CAP] for h in st.argv[nm] for e in ext}
    alts = {h for h in ((st.argv[nm] | grown) if may else grown) if not h or isinstance(h[0], str)}
    if alts:
        st.argv[nm] = set(sorted(alts, key=repr)[:8])
    else:
        st.argv.pop(nm, None)


def _apply_assign(st: _St, n) -> None:
    if isinstance(n, ast.AugAssign):   # cmd += [...]
        if isinstance(n.target, ast.Name) and isinstance(n.op, ast.Add) and st.argv.get(n.target.id):
            _grow(st, n.target.id, _heads(n.value, st) or [[]], False)
        if isinstance(n.target, ast.Name):
            nm, txt = n.target.id, _all_text(n.value)
            if DOCKER_RUN.search(txt):
                st.docker.add(nm)
            if re.search(r"generate-jitconfig|runners/registration-token", txt):
                st.mint.add(nm)
        return
    if n.value is None:
        return
    targets = n.targets if isinstance(n, ast.Assign) else [n.target]
    names = {t.id for tg in targets for t in ast.walk(tg) if isinstance(t, ast.Name)}
    v = n.value
    # facts of the VALUE, judged before the rebinding drops the targets' old facts (`env = dict(env, X=1)` keeps it)
    heads = {tuple(h) for h in _heads(v, st) if h}
    if isinstance(v, (ast.List, ast.Tuple)) and not v.elts:
        heads = {()}   # `cmd = []` then cmd.extend([...]) / cmd.append(..) builds the argv
    # `a, cmd = 1, cmd`: element-wise argv bindings, judged before the rebinding (#4330 r5 ba99645724e9)
    pairs = {}
    for tg in targets:
        if isinstance(tg, (ast.Tuple, ast.List)) and isinstance(v, (ast.Tuple, ast.List)) \
                and len(tg.elts) == len(v.elts) and not any(isinstance(e, ast.Starred) for e in (*tg.elts, *v.elts)):
            for t, e in zip(tg.elts, v.elts):
                if isinstance(t, ast.Name):
                    h = {tuple(x) for x in _heads(e, st) if x}
                    if h:
                        pairs[t.id] = h
    elems = {}   # `cmd = {'a': ['ssh', ..]}`: each constant-keyed element binds `cmd['a']` (t_8ad18b12)
    if isinstance(v, ast.Dict):
        for tg in targets:
            if isinstance(tg, ast.Name):
                for k, e in zip(v.keys, v.values):
                    sk = _sub_key(ast.Subscript(value=tg, slice=k)) if k is not None else None
                    h = {tuple(x) for x in _heads(e, st) if x} if sk else set()
                    if h:
                        elems[sk] = h
    vnames = {x.id for x in ast.walk(v) if isinstance(x, ast.Name)}
    is_admit = isinstance(v, ast.Call) and _name(v.func) in ("admit", "alloc_admit") and (
        isinstance(v.func, ast.Name) or bool(re.search(r"alloc|placement|^pl$", _recv(v.func))))
    txt = _all_text(v)
    # the value SETS the reservation (a dict key, an ALLOC_RESERVATION= keyword, an assignment-shaped literal) or
    # carries a whole reservation env; a bare mention in a string value is not proof (Prism 208bec3a985c, #4308)
    carries = (bool(_whole_names(v) & st.env) or bool(PY_LITERAL_GATE.search(txt))
               or any(isinstance(k, ast.keyword) and k.arg == "ALLOC_RESERVATION" for k in ast.walk(v))
               or any(isinstance(d, ast.Dict) and any(isinstance(k, ast.Constant) and k.value == "ALLOC_RESERVATION"
                                                      for k in d.keys) for d in ast.walk(v)))
    # docker/mint script facts flow through any use of the old value (`script = script + " --rm img"`)
    docker = bool(DOCKER_RUN.search(txt) or vnames & st.docker)
    mint = bool(re.search(r"generate-jitconfig|runners/registration-token", txt) or vnames & st.mint)
    rb = _rebound(targets)
    _drop(st, rb)
    for tg in targets:
        if isinstance(tg, ast.Name) and heads:
            st.argv[tg.id] = set(heads)
    st.argv.update(pairs)
    st.argv.update(elems)
    for tg in targets:   # `cmd['a'] = [...]`: ADDS an alternative, never replaces one (Apollo r7 on #6662)
        if _sub_key(tg) and heads:
            st.argv[_sub_key(tg)] = st.argv.get(_sub_key(tg), set()) | heads
    if is_admit:
        st.admit |= names
    if carries:   # a whole binding only: `env['NOTE'] = note` stores a value, it reserves no key (Prism 89766342164e)
        st.env |= rb
    if isinstance(v, ast.Name):   # `alias = env`: one mapping, two names (a mutation through either reaches both)
        st.alias |= {frozenset((t, v.id)) for t in rb if t != v.id}
    if docker:
        st.docker |= names
    if mint:
        st.mint |= names
    for tg in targets:   # env["ALLOC_RESERVATION"] = rid
        if isinstance(tg, ast.Subscript) and "ALLOC_RESERVATION" in _all_text(tg.slice):
            st.env |= {t.id for t in ast.walk(tg.value) if isinstance(t, ast.Name)}


LOOP_ELTS_CAP = 64   # distinct literal elements judged per `for`; past it the target keeps no must fact
SPAWN_WORDS = frozenset({"ssh", "docker", "run", "systemd-run", "launchctl", "kickstart", "gh", "workflow",
                         "hermes", "kanban", "dispatch"})


def _spawnish(head) -> bool:
    """A head that is a spawn argv, or may become one once composed (`['docker'] + cmd` with cmd = ['run', ..]):
    it classifies, or one of its tokens is a word _classify_argv keys on, or a shell string that classifies."""
    if _classify_argv(list(head)):
        return True
    return any(t == "SSH" or isinstance(t, str) and (
        os.path.basename(t.strip()) in SPAWN_WORDS or "generate-jitconfig" in t or "runners/registration-token" in t
        or (" " in t.strip() and _classify_shell_text(t) is not None)) for t in head)


def _elt_spawnish(e, st: _St) -> bool:
    """A loop element past LOOP_ELTS_CAP is still judged when any argv inside it (`(1, ['ssh', ..])`) is spawn-ish."""
    return any(_spawnish(h) for sub in ast.walk(e) if isinstance(sub, ast.expr) for h in _heads(sub, st))


def _loop_bind(target, it, st: _St, cur: _St | None = None):
    """The facts a `for` target can hold on any pass: the join, over the elements of an explicit literal iterable,
    of assigning each element to the target (`for cmd in [cmd]`, `for i, cmd in [(1, ['ssh', ..])]`, Prism
    9660245e676f). None when the elements are not known (a name, a call, a starred element, an empty literal):
    the target is then dropped. The iterable runs once, at entry, so its elements are judged in the entry state
    ``st``, except a bare NAME element: it is a reference to a mapping the body may have mutated on an earlier pass
    (`for e in [env, env]: run(env=e); e.pop(K)`), so it is judged in ``cur``, this pass's state (Prism
    55945507686d). The first LOOP_ELTS_CAP distinct elements are judged; past it the gating (must) facts of the
    target are dropped, never kept from a prefix (Prism 11d54303a061), and only the spawn-ish elements are judged,
    so an ssh list after 70 echo lists still binds the target (t_540a3e9a)."""
    if not isinstance(it, (ast.List, ast.Tuple, ast.Set)) or not it.elts \
            or any(isinstance(e, ast.Starred) for e in it.elts):
        return None
    own = _rebound([target])
    uniq: dict = {}
    for e in it.elts:
        uniq.setdefault(ast.dump(e), e)
    elts = list(uniq.values())
    out = None
    for i, e in enumerate(elts):
        live = cur is not None and isinstance(e, ast.Name) and e.id not in own
        if i >= LOOP_ELTS_CAP and not _elt_spawnish(e, cur if live else st):
            continue
        s2 = (cur if live else st).copy()
        _apply_assign(s2, ast.Assign(targets=[target], value=e))
        out = s2 if out is None else out.join(s2)
    if len(elts) > LOOP_ELTS_CAP:
        out.admit -= own
        out.env -= own
    return out


def _rebind_from(st: _St, names, bound) -> None:
    """Rebind ``names`` to their facts in ``bound`` (a _loop_bind result), or drop them when bound is None."""
    _drop(st, names)
    if bound is None:
        return
    for nm in names:
        for k, v in bound.argv.items():
            if v and (k == nm or k.startswith(nm + "[")):
                st.argv[k] = set(v)
    for fact in ("docker", "mint", "admit", "env"):
        getattr(st, fact).update(names & getattr(bound, fact))
    st.alias |= {a for a in bound.alias if a & names}


def _may_be_key(a) -> bool:
    """A removal key that MAY be ALLOC_RESERVATION: the literal, or any non-literal (`key = 'ALLOC_RESERVATION';
    env.pop(key)` / `del env[key]`): its value is not tracked, so it invalidates the must fact (Prism d26f43b13610)."""
    return not isinstance(a, ast.Constant) or a.value == "ALLOC_RESERVATION"


def _apply_mutation(st: _St, call: ast.Call, may: bool = False) -> None:
    """`env.pop("ALLOC_RESERVATION")` / `env.clear()` remove the reservation; `env.update(ALLOC_RESERVATION=..)` /
    `env.setdefault("ALLOC_RESERVATION", ..)` add it; `cmd.extend([..])` / `cmd.append(x)` grow a bound argv.
    A MAY call (under a short-circuit, a conditional expression, a comprehension) removes facts but never adds a
    must fact: `rid and env.update(ALLOC_RESERVATION=rid)` does not gate a later spawn (#4330 r5)."""
    f = call.func
    if not (isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name)):
        return
    nm = f.value.id

    def is_key(a) -> bool:
        return isinstance(a, ast.Constant) and a.value == "ALLOC_RESERVATION"
    if f.attr in ("extend", "append") and nm in st.argv and call.args:
        ext = _heads(call.args[0], st) or [[]] if f.attr == "extend" else \
            [[t if (t := _literal_text(call.args[0])) is not None and "\x00" not in t else None]]
        # bounded: an append in a loop grows the argv every pass; the head decides the kind, so 32 tokens and 16
        # alternatives keep the fixpoint finite and cheap
        _grow(st, nm, ext, may)
    elif f.attr == "clear" or (f.attr == "pop" and call.args and _may_be_key(call.args[0])):
        _unreserve(st, {nm})
    elif may:
        return
    elif f.attr == "setdefault" and call.args and is_key(call.args[0]):
        st.env.add(nm)
    # update adds the key only when it is an actual KEY: a dict-literal key, a keyword, or a whole reservation env;
    # the string as a VALUE ({'NOTE': 'ALLOC_RESERVATION'}) is a mention (Prism 5583389c6af3)
    elif f.attr == "update" and (any(k.arg == "ALLOC_RESERVATION" for k in call.keywords)
                                 or any(isinstance(a, ast.Dict) and any(map(is_key, a.keys)) for a in call.args)
                                 or any(_whole_names(a) & st.env for a in call.args)):
        st.env.add(nm)


def _walk_own(node):
    """ast.walk that does not descend into nested function/class definitions (they are their own scopes)."""
    stack = list(ast.iter_child_nodes(node))
    while stack:
        n = stack.pop()
        yield n
        if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            stack.extend(ast.iter_child_nodes(n))


def _walk_chain(node, chain=()):
    """(descendant, enclosing functions below ``node``) for every descendant of ``node``; class bodies are not
    enclosing scopes for what they contain (Python's lexical rule), so they never join the chain."""
    for ch in ast.iter_child_nodes(node):
        yield ch, chain
        yield from _walk_chain(ch, chain + (ch,) if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef)) else chain)


_COMPS = (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)


def _def_header(n) -> list:
    """The expressions a def / class / lambda evaluates in the ENCLOSING scope when it is defined."""
    out = list(getattr(n, "decorator_list", []))
    if isinstance(n, ast.ClassDef):
        return out + list(n.bases) + [k.value for k in n.keywords]
    a = n.args
    out += [*a.defaults, *(d for d in a.kw_defaults if d is not None)]
    if not isinstance(n, ast.Lambda):
        out += [x.annotation for x in (*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg)
                if x is not None and x.annotation is not None]
        if n.returns is not None:
            out.append(n.returns)
    return out


def _calls_in(*nodes) -> list:
    """[(call, may)] in EVALUATION order: a call's receiver and arguments run before the call itself
    (`env.update(X=run(.., env=env))` runs the inner spawn first, Prism 6bc087d9b475). `may` marks a call that runs
    on some paths only: a non-first BoolOp operand, a conditional-expression arm, a comprehension body."""
    out: list = []

    def go(n, may: bool) -> None:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            # the body is its own scope; the header (decorators, defaults, annotations, class bases) runs HERE,
            # when the definition executes (`def f(x=subprocess.run([...]))`, Prism 1c99d56b55fc / e4b36576fb93)
            for h in _def_header(n):
                go(h, may)
            return
        if isinstance(n, ast.BoolOp):
            for i, v in enumerate(n.values):
                go(v, may or i > 0)
            return
        if isinstance(n, ast.IfExp):
            go(n.test, may)
            go(n.body, True)
            go(n.orelse, True)
            return
        if isinstance(n, _COMPS):
            go(n.generators[0].iter, may)
            for ch in ast.iter_child_nodes(n):
                if ch is not n.generators[0]:
                    go(ch, True)
            for ch in ast.iter_child_nodes(n.generators[0]):
                if ch is not n.generators[0].iter:
                    go(ch, True)
            return
        for ch in ast.iter_child_nodes(n):
            go(ch, may)
        if isinstance(n, ast.Call):
            out.append((n, may))
    for nd in nodes:
        if nd is not None:
            go(nd, False)
    return out


def _gated(call: ast.Call, st: _St) -> bool:
    # flow rule: the reservation must REACH the spawn on every path (st.admit/st.env are must-facts at this call)
    # an admitted id may appear anywhere in the call (argv text, env value); a reservation ENV must flow in as a
    # whole mapping (env=env, env={**env}, env=dict(env, ..)): a selected key ({'PATH': env['PATH']}) drops it
    # (Prism 6796b1769443)
    names = {n.id for n in ast.walk(call) if isinstance(n, ast.Name)}
    if names & st.admit:
        return True
    if any(_whole_names(v) & st.env for v in (*call.args, *(k.value for k in call.keywords))):
        return True
    if any(k.arg in ("reservation_id", "ALLOC_RESERVATION") for k in call.keywords):
        return True
    # env={"ALLOC_RESERVATION": rid, ...} as a dict literal anywhere in the call
    for n in ast.walk(call):
        if isinstance(n, ast.Dict) and any(isinstance(k, ast.Constant) and k.value == "ALLOC_RESERVATION" for k in n.keys):
            return True
    # A literal is proof only when it ASSIGNS the reservation (`ALLOC_RESERVATION=` / `"ALLOC_RESERVATION": `), the
    # same bar as SH_GATE on the bash side. A bare mention (`env -u ALLOC_RESERVATION ...`, a log line, a comment
    # string) removes or merely names it and must not gate (Prism 10dea09c29d3).
    return bool(PY_LITERAL_GATE.search(_all_text(call)))


def _classify_kinds(n: ast.Call, st: _St, bare: frozenset, runners: dict | None = None,
                    executors: frozenset = frozenset(), argv_execs: dict | None = None) -> set:
    """Every spawn kind a call may be. A call through an injected/aliased runner IS that subprocess call (a partial's
    baked args lead the argv); MAY: the name can hold any of its alternatives, so each is classified and every kind
    is kept, so an allowlisted docker-run alternative never hides an ssh one (Prism 12a2f225f299)."""
    if runners and isinstance(n.func, ast.Name) and n.func.id in runners:
        return {k for ref, baked in runners[n.func.id]
                for k in _classify_call(ast.Call(func=ref, args=[*baked, *n.args], keywords=n.keywords), st, bare)}
    kinds = _classify_call(n, st, bare)
    if not kinds and _hands_to_runner(n, bare, runners or {}, executors) and _ssh_argv_arg(n, st):
        return {"ssh"}
    if argv_execs and not _is_subprocess_call(n, bare) and _hands_argv(n, st, argv_execs):
        return kinds | {"ssh"}   # union: a docker-run reading of an ssh helper never hides the ssh handoff
    return kinds


def _argv_param(node, params) -> str | None:
    """The parameter that supplies the HEAD of an argv expression (`argv`, `list(argv)`, `argv + [..]`, `[*argv, ..]`),
    or None. Only a head-preserving form counts: the caller's argv is what runs."""
    while True:
        if isinstance(node, ast.Starred):
            node = node.value
        if isinstance(node, ast.Name):
            return node.id if node.id in params else None
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            node = node.left
        elif isinstance(node, (ast.List, ast.Tuple)) and node.elts and isinstance(node.elts[0], ast.Starred):
            node = node.elts[0].value
        elif isinstance(node, ast.Call) and _name(node.func) in ("list", "tuple") and len(node.args) == 1 \
                and not node.keywords:
            node = node.args[0]
        else:
            return None


def _bound_args(call: ast.Call, sig) -> list:
    """The argument nodes of ``call`` that land on one of the executor's argv parameters. ``sig``: (positional param
    names, argv param names, is_method). A method called as `self.x(..)` / `cls.x(..)` skips its first parameter;
    a positional after a `*args` cannot be placed and is not guessed."""
    pos, argvp, method = sig
    off = 1 if method and isinstance(call.func, ast.Attribute) else 0
    out = []
    for i, a in enumerate(call.args):
        if isinstance(a, ast.Starred):
            break
        if i + off < len(pos) and pos[i + off] in argvp:
            out.append(a)
    out += [k.value for k in call.keywords if k.arg in argvp]
    return out


def _exec_sigs(call: ast.Call, argv_execs: dict) -> list:
    """The file-local executor signatures a call target may be: a bare name (key: the name), or `self.m` / `cls.m`
    (key: id(call), filled only when `m` is an executor defined in the SAME class body as the calling method; see
    _method_calls). Any other attribute call (`client.run(..)`, `asyncio.run(..)`) is not a file-local helper."""
    f = call.func
    if isinstance(f, ast.Name):
        return [s for s in argv_execs.get(f.id, ()) if not s[2]]
    if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id in ("self", "cls"):
        return argv_execs.get(id(call), [])
    return []


def _hands_argv(n: ast.Call, st: _St, argv_execs: dict) -> bool:
    """HELPER-EXECUTOR (t_836987d2): the call hands an ssh argv to an argv parameter of a file-local executor.
    An inline conditional argv is read arm by arm by _heads (Prism 8c46b1d3ee7e)."""
    for sig in _exec_sigs(n, argv_execs):
        for a in _bound_args(n, sig):
            if isinstance(a, (ast.List, ast.Tuple, ast.Name, ast.BinOp, ast.Subscript, ast.Starred, ast.IfExp)) and \
                    any(len(h) > 1 and _classify_argv(h) == "ssh" for h in _heads(a, st)):
                return True
    return False


def _method_calls(tree) -> list:
    """(call, id(ClassDef)) for every `self.m(..)` / `cls.m(..)` call, paired with the INNERMOST class whose method
    (or a def/lambda nested in it) contains the call; a class nested in a class or a method is its own class."""
    out: list = []

    def visit(node, cls):
        for ch in ast.iter_child_nodes(node):
            visit_one(ch, cls)

    def visit_one(node, cls):
        if isinstance(node, ast.ClassDef):
            for b in node.body:
                visit_one(b, node if isinstance(b, (ast.FunctionDef, ast.AsyncFunctionDef)) else None)
            for d in (*node.decorator_list, *node.bases, *node.keywords):
                visit_one(d, cls)
            return
        if isinstance(node, ast.Call) and cls is not None and isinstance(node.func, ast.Attribute) \
                and isinstance(node.func.value, ast.Name) and node.func.value.id in ("self", "cls"):
            out.append((node, id(cls)))
        visit(node, cls)

    visit(tree, None)
    return out


def _argv_executor_defs(tree, bare: frozenset) -> dict:
    """name -> [(positional params, argv params, is_method)] for every function (or `name = lambda ..`) of this file
    that runs one of its parameters as the argv of a subprocess call (`def _run(argv): return subprocess.run(argv)`),
    directly or through another such function of this file (fixpoint). A call that hands it an ssh argv is a spawn of
    the CALLER (t_836987d2), the same property HANDOFF states for an injected runner."""
    defs = []   # (name, fn node, positional params, all params, is_method)
    for parent in ast.walk(tree):
        for ch in ast.iter_child_nodes(parent):
            fn, nm = None, None
            if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef)):
                fn, nm = ch, ch.name
            elif isinstance(ch, ast.Assign) and isinstance(ch.value, ast.Lambda) and len(ch.targets) == 1 \
                    and isinstance(ch.targets[0], ast.Name):
                fn, nm = ch.value, ch.targets[0].id
            if fn is None:
                continue
            a = fn.args
            pos = [x.arg for x in (*a.posonlyargs, *a.args)]
            allp = set(pos) | {x.arg for x in a.kwonlyargs}
            method = id(parent) if isinstance(parent, ast.ClassDef) and pos and pos[0] in ("self", "cls") else None
            defs.append((nm, fn, pos, allp, method))
    found: dict[int, set] = {}
    mcalls = _method_calls(tree)
    execs: dict = {}
    for _ in range(len(defs) + 1):
        grew = False
        for nm, fn, pos, allp, method in defs:
            mine = found.setdefault(id(fn), set())
            body = [fn.body] if isinstance(fn, ast.Lambda) else fn.body
            for c in (x for b in body for x in ast.walk(b) if isinstance(x, ast.Call)):
                if _is_subprocess_call(c, bare):
                    nodes = _call_argv(c)[:1]
                else:
                    nodes = [a for sig in _exec_sigs(c, execs) for a in _bound_args(c, sig)]
                for node in nodes:
                    p = _argv_param(node, allp)
                    if p and p not in mine:
                        mine.add(p)
                        grew = True
        execs = {}
        for nm, fn, pos, allp, method in defs:
            if found.get(id(fn)):
                execs.setdefault(nm, []).append((pos, frozenset(found[id(fn)]), method))
        for c, owner in mcalls:   # same-class rule: only an executor defined in the caller's own class body
            sigs = [sg for sg in execs.get(c.func.attr, ()) if sg[2] == owner]
            if sigs:
                execs[id(c)] = sigs
        if not grew:
            break
    return execs


def _hands_to_runner(n: ast.Call, bare: frozenset, runners: dict, executors: frozenset) -> bool:
    """HANDOFF (t_72312655): the call hands work to an executor: one of its arguments is a subprocess callable
    (`_send(argv, runner)` with runner=subprocess.run, `go(argv, run=subprocess.run)`), or it calls a function of
    this file that takes one as a parameter default (`def _send(argv, runner=subprocess.run)`)."""
    if _is_subprocess_call(n, bare) or _is_partial(n):   # partial() binds; its call site is the spawn
        return False
    if _name(n.func) in executors:
        return True
    return any(_runner_ref(a.value if isinstance(a, ast.Starred) else a, bare, runners)
               for a in (*n.args, *(k.value for k in n.keywords)))


def _ssh_argv_arg(n: ast.Call, st: _St) -> bool:
    """An argument of the call is an ssh argv (a literal list, or a name bound to one, whose head classifies ssh by
    the same rule a direct subprocess call uses). A shell string is not an argv here: a log line naming ssh is not."""
    for a in (*n.args, *(k.value for k in n.keywords)):
        a = a.value if isinstance(a, ast.Starred) else a
        if not isinstance(a, (ast.List, ast.Tuple, ast.Name, ast.BinOp, ast.Subscript)):
            continue
        for h in _heads(a, st):
            if len(h) > 1 and _classify_argv(h) == "ssh":
                return True
    return False


def _executor_defs(tree, bare: frozenset, module: dict) -> frozenset:
    """Names of the functions in this file that take a subprocess callable as a parameter DEFAULT
    (`def _send(argv, runner=subprocess.run)`): a call to one hands its argv to subprocess (t_72312655)."""
    out = set()
    for f in ast.walk(tree):
        if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)):
            a = f.args
            if any(d is not None and _runner_ref(d, bare, module) for d in (*a.defaults, *a.kw_defaults)):
                out.add(f.name)
    return frozenset(out)


def _classify_call(n: ast.Call, st: _St, bare: frozenset) -> set:
    """Every spawn kind one call's argv may be (a loop target can hold an ssh AND a docker-run list: both are kept,
    so an allowlisted kind never hides another, Prism 12a2f225f299). Empty for a non-spawn."""
    argv = _call_argv(n) if _is_subprocess_call(n, bare) else []
    if argv:
        if len(argv) == 1:
            a0 = argv[0].value if isinstance(argv[0], ast.Starred) else argv[0]
            heads = _heads(a0, st)
        else:
            # one argv across the expansion boundary: ('docker', *ARGS) / (*base, 'run', img) resolve in place
            heads = _heads(ast.List(elts=list(argv), ctx=ast.Load()), st)
        kinds = {k for k in map(_classify_argv, heads) if k}
        if kinds:
            return kinds
        names = {x.id for a in argv for x in ast.walk(a) if isinstance(x, ast.Name)}
        return {"runner-mint"} if names & st.mint else set()
    if "ssh" in _name(n.func).lower() and not isinstance(n.func, ast.Attribute) or \
            (isinstance(n.func, ast.Attribute) and "ssh" in n.func.attr.lower()):
        # a call to an ssh helper: a spawn only when it ships a `docker run` script (the pool's start)
        names = {x.id for a in n.args for x in ast.walk(a) if isinstance(x, ast.Name)}
        if names & st.docker or any(DOCKER_RUN.search(_all_text(a)) for a in n.args):
            return {"docker-run"}
        return set()
    if _name(n.func) in NAMED_SPAWNS:
        return {"named"}
    if _name(n.func) in ("run", "check_output", "gh", "_gh", "gh_api", "api"):
        vals = [*n.args, *(k.value for k in n.keywords)]
        if any(re.search(r"generate-jitconfig|runners/registration-token", _all_text(a)) for a in vals) or \
                {x.id for a in vals for x in ast.walk(a) if isinstance(x, ast.Name)} & st.mint:
            return {"runner-mint"}   # every mint call counts (no per-scope suppression)
    return set()


def _may_suppress(stmts) -> bool:
    """True if a `finally` body can swallow a pending exception: a break/continue that binds to the loop AROUND
    the try (not one inside a nested loop body), or a return (Prism ce7aa4b8a383). Nested scopes do not count."""
    todo = list(stmts)
    while todo:
        n = todo.pop()
        if isinstance(n, (ast.Break, ast.Continue, ast.Return)):
            return True
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        if isinstance(n, (ast.For, ast.AsyncFor, ast.While)):
            # the inner loop's own break/continue bind to it; a return in it, and its orelse, still count
            todo += n.orelse
            todo += [x for b in n.body for x in ast.walk(b) if isinstance(x, ast.Return)]
            continue
        todo += [c for c in ast.iter_child_nodes(n) if isinstance(c, ast.stmt) or hasattr(c, "body")]
    return False


_FIN_SPLIT_DEPTH = 4   # nested finally bodies analyzed per entry state; deeper ones get one joined pass


class _Flow:
    """Statement-level dataflow over one scope: branches join, loops iterate to a fixpoint (a binding made later
    in a loop body reaches an earlier call through the backedge). Each call's verdict is merged over every visit:
    its kind is the union of what any visit saw, it is gated only if EVERY visit saw it gated."""

    def __init__(self, bare: frozenset, runners: dict | None = None, annotations: bool = False,
                 executors: frozenset = frozenset(), argv_execs: dict | None = None):
        self.bare = bare
        self.argv_execs = argv_execs or {}   # this file's functions that run a parameter as argv (t_836987d2)
        self.runners = runners or {}
        self.executors = executors   # this file's functions that take a subprocess callable default (t_72312655)
        self.annotations = annotations    # a module/class-body AnnAssign annotation is evaluated (no __future__)
        self.hits: dict[int, list] = {}   # id(call) -> [call, kinds, gated]
        self.raises: list[list] = []      # one [joined state] per enclosing try body: its potential raise points
        self.fin_split = 0                # enclosing finally bodies being analyzed twice (Prism b17d92ac9166)
        # t_9a579e40 (Prism df2c474d178a): a break/continue leaves from ITS state, not the body's end state. One
        # frame per enclosing loop ["loop", break-join, continue-join] or try-with-finally ["fin", [(kind, st)]]:
        # a jump out of a try body or handler runs the finally first, so the try holds it until then
        self.jumps: list[list] = []

    def _jump(self, kind: str, st: _St) -> None:
        if not self.jumps:
            return   # a break/continue outside any loop is a SyntaxError; nothing to carry
        f = self.jumps[-1]
        if f[0] == "fin":
            f[1].append((kind, st.copy()))
            return
        i = 1 if kind == "break" else 2
        f[i] = st.copy() if f[i] is None else f[i].join(st)

    def _raise_point(self, st: _St) -> None:
        # an exception may leave any enclosing try body HERE: its handlers (and finally) see this state joined in
        for acc in self.raises:
            acc[0] = st.copy() if acc[0] is None else acc[0].join(st)

    def _visit(self, calls, st: _St) -> None:
        for c, may in calls:
            self._raise_point(st)   # a call can raise before its own effects
            ks = _classify_kinds(c, st, self.bare, self.runners, self.executors, self.argv_execs)
            h = self.hits.setdefault(id(c), [c, set(), True])
            if ks:
                h[1] |= ks
                h[2] = h[2] and _gated(c, st)
            _apply_mutation(st, c, may)
            self._raise_point(st)

    def block(self, stmts, st: _St) -> _St:
        for s in stmts:
            st = self.stmt(s, st)
            self._raise_point(st)
        return st

    def stmt(self, s, st: _St) -> _St:
        if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            self._visit(_calls_in(s), st)   # header only: _calls_in never enters the body (its own scope)
            _drop(st, {s.name})
            return st
        if isinstance(s, ast.If):
            self._visit(_calls_in(s.test), st)
            return self.block(s.body, st.copy()).join(self.block(s.orelse, st.copy()))
        if isinstance(s, (ast.Break, ast.Continue)):
            # the code after it in this block is unreachable; walking it anyway only joins in more states
            self._jump("break" if isinstance(s, ast.Break) else "continue", st)
            return st
        if isinstance(s, (ast.For, ast.AsyncFor, ast.While)):
            loop_test = s.test if isinstance(s, ast.While) else None
            self._visit(_calls_in(s.iter if loop_test is None else loop_test), st)
            frame = ["loop", None, None]
            self.jumps.append(frame)
            # the target binds one element per pass (from the iterable as built at entry); calls inside the target
            # (`for out[run([...])] in xs`) run on every pass (Prism 9660245e676f)
            cur = st
            for _ in range(8):   # fixpoint over the backedge
                body_in = cur.copy()
                if loop_test is None:
                    self._visit(_calls_in(s.target), body_in)
                    # rebound per pass: a name element sees the body's mutations from the earlier passes
                    _rebind_from(body_in, _rebound([s.target]), _loop_bind(s.target, s.iter, st, body_in))
                after = self.block(s.body, body_in)
                if frame[2] is not None:    # a continue starts the next pass from its own state
                    after = after.join(frame[2])
                if loop_test is not None:   # a while condition runs again after every pass (Prism cec4be516dc4)
                    self._visit(_calls_in(loop_test), after)
                nxt = st.join(after)
                if nxt.key() == cur.key():
                    break
                cur = nxt
            self.jumps.pop()
            # a break skips the else clause and leaves the loop from its own state
            out = self.block(s.orelse, cur.copy())
            return out if frame[1] is None else out.join(frame[1])
        if isinstance(s, (ast.Try, getattr(ast, "TryStar", ast.Try))):
            frame = ["fin", []]
            if s.finalbody:
                self.jumps.append(frame)
            # a handler is entered from ANY raise point in the body (every call and statement), not only from its
            # start or end: `del env[K]; prepare(); env[K] = rid` raising in prepare() reaches the handler with the
            # reservation gone (Prism 4f3ee8208e67). acc = the join of the entry state and every raise point.
            acc = [st.copy()]
            self.raises.append(acc)
            try:
                body = self.block(s.body, st.copy())
            finally:
                self.raises.pop()
            mid = acc[0]
            outs = [self.block(s.orelse, body.copy())]
            for hd in s.handlers:
                hin = mid.copy()
                # the handler TYPE runs when an exception is matched, before the body (Prism c649f6e76616)
                self._visit(_calls_in(hd.type), hin)
                if hd.name:
                    _drop(hin, {hd.name})
                outs.append(self.block(hd.body, hin))
            res = outs[0]
            for o in outs[1:]:
                res = res.join(o)
            if s.finalbody:
                self.jumps.pop()   # a jump IN the finally binds to the enclosing loop
            for kind, jst in frame[1]:   # a jump out of the body or a handler runs the finally on its way out
                self._jump(kind, self.block(s.finalbody, jst))
            # finally also runs on an exception that no handler caught, from any raise point: its sites are judged
            # in that joined state, but that path re-raises, so the code AFTER the try continues from the normal
            # exits only (Prism a84ed594c82f). A break/continue/return in the finally SUPPRESSES that exception, so
            # then the exceptional state does reach the continuation (Prism ce7aa4b8a383)
            if s.finalbody:
                # Two passes (exceptional entry, normal entry) double the work per nested finally (Prism
                # b17d92ac9166). One pass when both entries are the same state, or once _FIN_SPLIT_DEPTH split
                # levels already enclose this one: the joined entry then feeds the continuation too, which can
                # only turn a gated verdict ungated (a false RED, never a missed site).
                exc_in = res.join(mid)
                if exc_in.key() == res.key() or self.fin_split >= _FIN_SPLIT_DEPTH:
                    return self.block(s.finalbody, exc_in)
                self.fin_split += 1
                try:
                    exc_out = self.block(s.finalbody, exc_in)
                    if _may_suppress(s.finalbody):
                        return self.block(s.finalbody, res).join(exc_out)
                    return self.block(s.finalbody, res)
                finally:
                    self.fin_split -= 1
            return self.block(s.finalbody, res)
        if isinstance(s, (ast.With, ast.AsyncWith)):
            for it in s.items:
                self._visit(_calls_in(it.context_expr), st)
                if it.optional_vars is not None:
                    self._visit(_calls_in(it.optional_vars), st)   # `with cm as out[run([...])]`
                    _drop(st, _rebound([it.optional_vars]))
            # __exit__ may SUPPRESS an exception raised anywhere in the body: the code after the with then goes on
            # from that raise point's state. The continuation is the union of the normal exit and every raise point
            # (Prism 53bb2362809d); a break/continue in the body reaches its loop on its own (t_9a579e40)
            acc = [st.copy()]
            self.raises.append(acc)
            try:
                out = self.block(s.body, st)
            finally:
                self.raises.pop()
            return out.join(acc[0])
        if isinstance(s, getattr(ast, "Match", ())):
            self._visit(_calls_in(s.subject), st)
            res = st
            for case in s.cases:
                cin = st.copy()
                self._visit(_calls_in(case.guard), cin)   # `case 1 if run([...])` (Prism 94d9ca2fbb61)
                res = res.join(self.block(case.body, cin))
            return res
        if isinstance(s, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            self._visit(_calls_in(s.value), st)
            # calls inside a target (`out[run([...])] = v`) run after the value (Prism 9f6c5aaee3d4)
            self._visit(_calls_in(*(s.targets if isinstance(s, ast.Assign) else [s.target])), st)
            _apply_assign(st, s)
            if isinstance(s, ast.AnnAssign) and self.annotations:
                # `x: run([...])` at module/class level runs the annotation (Prism 881328c96622); a function-local
                # one, or any under `from __future__ import annotations`, is never evaluated. It runs AFTER the
                # assignment binds, so it sees the new binding (Prism b17d92ac9166). Visited on a COPY: under
                # PEP 649 (py3.14) the annotation is deferred and may never run, so its spawns are still sites but
                # its mutations (`x: env.update(ALLOC_RESERVATION=...)`) are never credited (Prism 671505a2351e)
                self._visit(_calls_in(s.annotation), st.copy())
            return st
        if isinstance(s, ast.Delete):
            for t in s.targets:
                # a target's subexpressions run before its deletion (`del out[run([...])]`, Prism 2060cd33d39f)
                self._visit(_calls_in(t), st)
                if isinstance(t, ast.Name):
                    _drop(st, {t.id})
                elif isinstance(t, ast.Subscript) and ("ALLOC_RESERVATION" in _all_text(t.slice)
                                                       or _may_be_key(t.slice)):
                    _unreserve(st, {x.id for x in ast.walk(t.value) if isinstance(x, ast.Name)})
            return st
        self._visit(_calls_in(s), st)
        return st


def py_sites(path: str, text: str) -> list[tuple[str, str, int, bool]]:
    """[(scope, kind, line, gated)]"""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            return [("<module>", "unparseable", 1, False)]
    scopes = [_PyScope("<module>", tree, tree.body)]
    # `from subprocess import run` makes a bare run(...) a subprocess call
    bare = frozenset(a.asname or a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)
                     and n.module in ("subprocess", "os", "asyncio") for a in n.names if a.name in BARE_SUBP | OS_ATTR
                     | ASYNC_ATTR)

    runners = {id(tree): _scope_runners(tree, tree.body, bare, {})}
    lazy_ann = any(isinstance(n, ast.ImportFrom) and n.module == "__future__" and any(a.name == "annotations"
                                                                                      for a in n.names)
                   for n in tree.body)

    encl: dict[int, object] = {}   # id(scope node) -> its nearest enclosing FUNCTION node (t_d365f4fd)

    def collect(node, prefix, outer, fn):
        # every function, class body and lambda is its own scope (none inherits another's admission facts).
        # Runner bindings (t_c59fff64) follow Python's lexical rule: a function sees its enclosing functions'
        # names and the module's, never a class body's.
        for ch in ast.iter_child_nodes(node):
            if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                lam = isinstance(ch, ast.Lambda)
                q = (f"{prefix}.<lambda>" if prefix else "<lambda>") if lam else \
                    (f"{prefix}.{ch.name}" if prefix else ch.name)
                body = [ast.Expr(ch.body)] if lam else ch.body
                mine = _scope_runners(ch, body, bare, outer)
                runners[id(ch)] = mine
                encl[id(ch)] = fn
                scopes.append(_PyScope(q, ch, body))
                cls = isinstance(ch, ast.ClassDef)
                collect(ch, q, outer if cls else mine, fn if cls else ch)
            else:
                collect(ch, prefix, outer, fn)
    collect(tree, "", runners[id(tree)], None)
    executors = _executor_defs(tree, bare, runners[id(tree)])
    argv_execs = _argv_executor_defs(tree, bare)
    out = []
    module_argv: dict = {}
    ends: dict[int, dict] = {}   # id(function node) -> its end-state argv (scopes run parent-first)
    for sc in scopes:
        fl = _Flow(bare, runners.get(id(sc.node)),
                   not lazy_ann and isinstance(sc.node, (ast.Module, ast.ClassDef)), executors, argv_execs)
        # t_d365f4fd: a nested scope sees its enclosing function's argv bindings (`argv = ["ssh", ..]` in the outer
        # def, `def once(): run(argv)`), minus the names it binds itself; a class body is never an enclosing scope.
        seed = dict(module_argv)
        parent = encl.get(id(sc.node))
        if parent is not None and id(parent) in ends:
            node = sc.node
            if isinstance(node, ast.Lambda):
                a = node.args
                own = {x.arg for x in (*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg) if x is not None}
            elif isinstance(node, ast.ClassDef):
                own = {nm for nm, _ in _own_assigns(node.body)} | _declared(node.body, ast.Global)
            else:   # params + own assigns; a `global` name reads the module's binding, never the parent's
                own = _fn_locals(node) | _declared(node.body, ast.Global)
            for nm, heads in ends[id(parent)].items():
                if nm.split("[", 1)[0] not in own:   # `cmds['a']` is shadowed by a local `cmds` (Prism 1b2d1523435a)
                    seed[nm] = heads
        end = fl.block(sc.body, _St(seed))
        if isinstance(sc.node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            ends[id(sc.node)] = end.argv
        if sc is scopes[0]:   # module-level argv constants (BASE = ["ssh", ...]) are visible everywhere;
            module_argv = end.argv   # admission facts are never shared between scopes
        for c, kinds, gated in fl.hits.values():
            for k in sorted(kinds):   # one site per kind: an allowlist row covers its own kind only (Prism 12a2f225f299)
                out.append((sc.name, k, c.lineno, gated))
    out.sort(key=lambda r: r[2])
    return out


# ---------------------------------------------------------------- shell
def _sh_commands(s: str) -> list[str]:
    """Split one shell line into its commands on unquoted ; & | (&&, || included). A quoted remote command
    (ssh h 'a; b') stays one command; an unquoted `#` after whitespace starts a comment."""
    out, cur, q, i = [], [], None, 0
    while i < len(s):
        c = s[i]
        if q:
            cur.append(c)
            if c == q:
                q = None
            elif c == "\\" and q == '"' and i + 1 < len(s):
                cur.append(s[i + 1])
                i += 1
        elif c in "'\"":
            q = c
            cur.append(c)
        elif c == "\\" and i + 1 < len(s):
            cur.append(s[i:i + 2])
            i += 1
        elif c in ";&|":
            out.append("".join(cur))
            cur = []
        elif c == "#" and (not cur or cur[-1].isspace()):
            break
        else:
            cur.append(c)
        i += 1
    out.append("".join(cur))
    return [x for x in out if x.strip()]


def _sh_ends_in_comment(s: str) -> bool:
    """True when the end of shell text s sits inside an unquoted `#` comment (bash ends a comment at the newline, so
    a trailing `\\` there is comment text, not a continuation). Same quote/escape/`#` rules as _sh_commands."""
    q, i, prev = None, 0, ""
    while i < len(s):
        c = s[i]
        if q:
            if c == q:
                q = None
            elif c == "\\" and q == '"':
                i += 1
        elif c in "'\"":
            q = c
        elif c == "\\":
            i += 1
        elif c == "#" and (not prev or prev.isspace() or prev in ";&|()"):
            return True
        prev = c
        i += 1
    return False


def _sh_logical_lines(text: str, bodies: dict | None = None):
    """(first physical line number, logical line, breaks): a trailing unquoted backslash continues the command onto
    the next physical line (`docker \\` + `run img` is one `docker run img`), so classification sees the joined
    command; ``breaks`` are the offsets in the logical line where each following physical line starts (a spawn is
    reported on the physical line it sits on, the same line the per-line lint reported).
    Bash semantics for heredoc bodies: a QUOTED heredoc (<<'EOF') body is literal, never folded, so a body line
    ending in `\\` cannot swallow the terminator; an unquoted body folds `\\`-newline like bash does.
    ``bodies`` is filled with {the command that opens a heredoc, its line: [(line, body line)]}."""
    buf, start, heredoc, quoted = [], 0, None, False
    body_of: list = []
    for i, raw in enumerate(text.splitlines(), 1):
        line = raw.rstrip()
        if heredoc and quoted:
            if line.strip() == heredoc:
                heredoc = None
            else:
                body_of.append((i, line))
            yield i, line, []
            continue
        if not buf:
            start = i
        body = raw.rstrip("\r\n")   # bash continues only on `\\` IMMEDIATELY before the newline (`\\ ` does not)
        tail = len(body) - len(body.rstrip("\\"))
        # odd count: an escaped newline, not a literal `\\`; inside an unquoted comment it is comment text (Prism
        # 26f2305413bc/d1f06dc28543); an unquoted heredoc body has no comments
        if tail % 2 == 1 and (heredoc or not _sh_ends_in_comment("".join(buf) + body[:-1])):
            buf.append(body[:-1])
            continue
        buf.append(line)
        # bash deletes `\\`-newline and inserts nothing: `docker ru\\` + `n img` is `docker run img` (Prism 4c22408394e3)
        logical = "".join(buf)
        breaks = list(itertools.accumulate(len(b) for b in buf[:-1]))
        buf = []
        if heredoc:   # unquoted body: the terminator is a whole logical line
            if logical.strip() == heredoc:
                heredoc = None
            else:
                body_of.append((start, logical))
        elif not logical.lstrip().startswith("#"):
            hd = re.search(r"(?<![<\d])<<(?!<)-?\s*(['\"]?)([A-Za-z_]\w*)\1", logical)
            if hd:   # the body starts on the NEXT physical line
                heredoc, quoted = hd.group(2), bool(hd.group(1))
                body_of = []
                if bodies is not None:
                    bodies[(logical, start)] = body_of
        yield start, logical, breaks
    if buf:
        yield start, "".join(buf), list(itertools.accumulate(len(b) for b in buf[:-1]))


# t_7d8de899: `cat >&2 <<EOF` and nothing else on the line: the body goes to stderr, where nothing reads it as a script.
# A `cat <<EOF` to stdout, a file or a pipe is not in here: its text can be run.
SH_PRINT_HEREDOC = re.compile(r"\s*cat\s+(?:1?>&2\s*<<-?\s*(['\"]?)[A-Za-z_]\w*\1|<<-?\s*(['\"]?)[A-Za-z_]\w*\2\s*1?>&2)\s*")


def _sh_printed_lines(text: str) -> set:
    """The first line numbers of the heredoc body lines that are only printed: the opener is SH_PRINT_HEREDOC and the
    body runs nothing (quoted, or no `$(` / backtick in it that is not escaped)."""
    bodies: dict = {}
    for _ in _sh_logical_lines(text, bodies):
        pass
    out: set = set()
    for (opener, _), body in bodies.items():
        m = SH_PRINT_HEREDOC.fullmatch(opener)
        if m and (m.group(1) or m.group(2)
                  or not any(re.search(r"\$\(|`", re.sub(r"\\.", "", ln)) for _, ln in body)):
            out |= {i for i, _ in body}
    return out


def _sh_spawn_offsets(text: str, kind: str, cmd_vars: tuple | None = None, drops: list | None = None) -> list[int]:
    """Every offset in one shell command where a spawn of ``kind`` starts (a command whose quoted arguments carry two
    ssh invocations on two continued lines is a spawn on each line, as the per-line lint saw it).
    cmd_vars (t_667c1690): when given (_sh_ctx of the file), only a program word in COMMAND POSITION counts
    (_sh_cmdpos), and an ssh with no options whose host operand holds `=` is no spawn. ``drops``: (offset, why) of
    every word the command-position rule rejects (the differential arm's reasons)."""
    if kind == "ssh":
        ms = [m for m in SHELL_SSH.finditer(text)
              if m.group(2).strip("\"'") and not NON_FLEET.match(m.group(2).strip("\"'"))   # quote-only host: no
              and not _ssh_noconnect(_ssh_shell_opts(m))]   # target (`<<<"${Q:-a ssh}"`, t_80e00c87)
        if cmd_vars is not None:
            eq = [m for m in ms if not m.group(1).strip() and "=" in m.group(2)]
            if drops is not None:
                drops += [(m.start(2), "an ssh whose host operand holds `=` (code or prose, no target)") for m in eq]
            ms = [m for m in ms if m not in eq]
    else:
        ms = list(dict(SHELL_KINDS)[kind].finditer(text))
    out = []
    for m in ms:   # the executable token, not the delimiter the rx matched before it (Prism 7b5740dbeae1)
        o = m.start()
        while o < m.end() and (text[o].isspace() or text[o] in ";|&(`\"'"):
            o += 1
        while cmd_vars is not None and o > 0 and (text[o - 1].isalnum() or text[o - 1] in "/._-"):
            o -= 1   # `/bin/launchctl`, `/usr/bin/docker`: the word starts at its path
        if cmd_vars is not None and kind != "runner-mint":
            why = _sh_cmdpos_why(text, o, cmd_vars)
            if why:
                if drops is not None:
                    drops.append((o, why))
                continue
        out.append(o)
    return out


# ---------------------------------------------------------------- command position (t_667c1690)
# A shell program word (ssh, systemd-run, launchctl, docker, gh, hermes) is a spawn only in COMMAND POSITION: the
# first word of a command after `;|&()`, a newline, `$(` or a backtick, past assignments, wrapper words (SH_WRAPPERS,
# a `$VAR` word such as "$TIMEOUT_BIN", their options and numbers), or anything after a function THIS file defines
# (`x ssh h job`, `run "why" ssh h job`), after a final `--`, or as the operand of `-e` / `--rsh` (rsync's remote
# shell). Never a `read` / `local` target, a `[ x = ssh ]` operand, an argument of another command (`systemctl reload
# ssh`), or prose inside a message string. Inside a quoted string it counts only when the string is a SCRIPT: the
# operand of a SH_SCRIPT_RUNNERS command (`bash -c '..'`, `ssh h '..'`, `eval ".."`) or of a function this file
# defines (`check "name" "ssh h true"`), of `-e` / `--rsh` / `-c` / a `--*cmd*` option, or the value of an assignment
# whose variable this file runs as a command or a script (`SSH="ssh -o X"; $SSH h job`). A `$( .. )` or backtick
# body runs wherever it sits. The value of GIT_SSH_COMMAND is git's transport (to github), never a fleet spawn. An
# ssh "host" holding `=` (`ssh rc=$rc`, python `ssh = x`, `ssh == y` in a heredoc) is no target.
SH_WRAPPERS = frozenset(("sudo", "doas", "exec", "nohup", "command", "builtin", "time", "nice", "ionice", "env",
                         "timeout", "gtimeout", "stdbuf", "setsid", "caffeinate", "xargs", "unbuffer", "chronic",
                         "perl", "flock", "taskset", "chrt", "if", "then", "else", "elif", "do", "while", "until",
                         "!", "{"))
SH_KEYWORDS = frozenset(("if", "then", "else", "elif", "do", "while", "until", "!", "{"))
SH_WRAP_OPTS = {   # the options of each wrapper that take an operand (`sudo -u user`, `timeout -k 10 60`)
    "sudo": {"-u", "-g", "-C", "-p", "-D", "-h", "-r", "-t", "-U", "--user", "--group"}, "doas": {"-u", "-C"},
    "timeout": {"-k", "-s", "--kill-after", "--signal"}, "gtimeout": {"-k", "-s", "--kill-after", "--signal"},
    "nice": {"-n"}, "ionice": {"-c", "-n", "-p"}, "env": {"-u", "-C", "-S"}, "perl": {"-e"},
    "xargs": {"-n", "-P", "-I", "-L", "-d", "-s", "-E", "-a"}, "stdbuf": {"-i", "-o", "-e"}, "setsid": set(),
    "flock": {"-w", "-E", "--timeout", "--conflict-exit-code"}, "taskset": set(), "chrt": {"-T", "-P", "-D"}}
# wrappers whose command follows ONE positional operand: the duration, the lock file, the cpu mask, the priority
SH_WRAP_OPERAND = frozenset(("timeout", "gtimeout", "flock", "taskset", "chrt"))


def _sh_skip_wrapper(words: list, i: int, w: str) -> int:
    """Index past wrapper ``w``'s options (and their operands) starting at words[i], and past its one positional
    operand (timeout's duration, flock's lock file, taskset's mask, chrt's priority)."""
    if w in SH_KEYWORDS:
        return i
    ops = SH_WRAP_OPTS.get(w, set())
    while i < len(words) and words[i].startswith("-") and len(words[i]) > 1:
        i += 2 if words[i] in ops else 1
    if w in SH_WRAP_OPERAND and i < len(words):
        i += 1
    return i


def _sh_wrapper(w: str) -> str | None:
    """The SH_WRAPPERS name of shell word ``w`` (`/usr/bin/flock` -> flock), or None."""
    if w in SH_WRAPPERS:
        return w
    b = os.path.basename(w.strip("\"'"))
    return b if b in SH_WRAPPERS and b not in SH_KEYWORDS else None
SH_SCRIPT_RUNNERS = frozenset(("bash", "sh", "zsh", "dash", "ksh", "eval", "ssh", "su", "watch", "parallel",
                               "flock"))   # flock -c '..' runs its string
SH_ASSIGN_WORD = re.compile(r"^[A-Za-z_]\w*(?:\[[^]]*\])?\+?=")
SH_GIT_SSH = re.compile(r"^(?:GIT_SSH_COMMAND|GIT_SSH)\+?=")
SH_NUM_WORD = re.compile(r"^\d+(?:\.\d+)?[smhd]?$")
SH_SHELL_OPT = re.compile(r"^(?:-e|--rsh|--[\w-]*(?:cmd|command))=?$")
SH_VAR_AS_CMD = re.compile(r"""(?:^|[;&|({`]|\$\(|\b(?:then|else|do|exec|eval|sudo|timeout\s+\S+)\s)\s*"?\$\{?([A-Za-z_]\w*)"""
                           r"""|(?:\beval|\s-c)\s+["']?\$\{?([A-Za-z_]\w*)""", re.M)
SH_ONE_LINE_FUNC = re.compile(r"^\s*(?:function\s+)?([A-Za-z_][\w:.-]*)\s*\(\)\s*\{(.*)\}\s*(?:#.*)?$", re.S)
SH_ARG_REF = re.compile(r"\$\{?(?:[@*]|[1-9])")


def _sh_lead_at(words: list) -> int:
    """The index of the command word of shell ``words`` (assignments, SH_WRAPPERS and their options skipped)."""
    i = 0
    while i < len(words):
        w = words[i]
        if SH_ASSIGN_WORD.match(w) or re.fullmatch(r"[(){}]+", w) or SH_NUM_WORD.match(w):
            i += 1
            continue
        if _sh_wrapper(w):
            i = _sh_skip_wrapper(words, i + 1, _sh_wrapper(w))
            continue
        break
    return i


def _sh_lead_word(words: list) -> str | None:
    """The command word of shell ``words``; '' when none."""
    at = _sh_lead_at(words)
    return os.path.basename(words[at].strip("\"'")) if at < len(words) else ""


def _sh_word_start(cmd: str, at: int) -> int:
    """Offset where the shell word holding offset ``at`` starts (quotes kept inside one word)."""
    start, q, i = 0, None, 0
    while i < at:
        c = cmd[i]
        if q:
            if c == q:
                q = None
            elif c == "\\" and q == '"':
                i += 1
        elif c in "'\"":
            q = c
        elif c == "\\":
            i += 1
        elif c.isspace():
            start = i + 1
        i += 1
    return start


def _sh_exec_funcs(text: str) -> frozenset:
    """Functions of this shell file that RUN their arguments: an argument reference ($@, $*, $1..) in command
    position (`x() { "$@"; }`, `K() { sudo -u k env H=x "$@"; }`), handed to a script runner or another such
    function (`ssh "$h" "$@"`, `bash -lc "cd /tmp; $1"`, `eval "$2"`, `bounded() { _bounded fg "$@"; }`), or set as
    SSH_ORIGINAL_COMMAND (the worker shell runs it). A message helper (`fatal() { echo "$2"; exit "$1"; }`) is not."""
    bodies: dict = defaultdict(list)
    stack: list = []
    for _, line, _ in _sh_logical_lines(text):
        one = SH_ONE_LINE_FUNC.match(line)
        if one:   # `f() { body; }`, a continued header included
            bodies[one.group(1)].append(one.group(2))
            continue
        m = SH_FUNC.match(line)
        if m:
            stack.append((m.group(2) or m.group(4), m.group(1) or m.group(3) or ""))
            continue
        if stack and re.match(r"^" + re.escape(stack[-1][1]) + r"\}\s*(?:#.*)?$", line):
            stack.pop()
            continue
        if stack:
            bodies[stack[-1][0]].append(line.strip())
    uses: dict = defaultdict(set)   # function -> command words its argument references are handed to
    for name, lines in bodies.items():
        for line in lines:
            if re.search(r"SSH_ORIGINAL_COMMAND=[\"']?[^\"']*\$\{?[\d@*]", line):
                uses[name].add("")
            for cmd in _sh_commands(line):
                for m in SH_ARG_REF.finditer(cmd):
                    at = _sh_word_start(cmd, m.start())
                    words = _sh_words(cmd[:at])
                    if words is None or SH_ASSIGN_WORD.match(cmd[at:]):
                        continue   # unreadable, or the reference is an assignment's value (`x=$1`)
                    uses[name].add(_sh_lead_word(words))
                    if len(words) > 1 and re.fullmatch(r"-\w*c\w*", words[-1]) \
                            and os.path.basename(words[-2].strip("\"'")) in SH_SCRIPT_RUNNERS:
                        uses[name].add("")   # `"$ORB" -m g bash -c "$1"`: the -c script of a runner (t_6e5d04b6)
    execs: set = set()
    grew = True
    while grew:
        grew = False
        for name, ws in uses.items():
            if name not in execs and any(w == "" or w in SH_SCRIPT_RUNNERS or w in execs for w in ws):
                execs.add(name)
                grew = True
    return frozenset(execs)


def _sh_ctx(text: str) -> tuple[frozenset, frozenset]:
    """(variables this shell file runs as a command or a script: `$SSH h job`, `eval "$cmd"`, `bash -c "$cmd"`;
    the functions it defines that run their arguments). An ssh in such a variable's value is a spawn where it is
    assigned."""
    return frozenset(a or b for a, b in SH_VAR_AS_CMD.findall(text)), _sh_exec_funcs(text)


def _sh_expansion_word(w: str) -> bool:
    b = w.strip("\"'")
    return b.startswith("$") or b.endswith("}")


def _sh_prefix_why(prefix: str, funcs: frozenset) -> str | None:
    """None when the words before a program word leave it in command position (see the block comment above), else
    why not: the command word it is an argument of. An unbalanced quote fails closed (still a spawn)."""
    words = _sh_words(prefix)
    if words is None:
        return None
    if words and (words[-1] == "--" or SH_SHELL_OPT.match(words[-1])):
        return None
    i = 0
    while i < len(words):
        w = words[i]
        if SH_ASSIGN_WORD.match(w) or re.fullmatch(r"[(){}]+", w) or SH_NUM_WORD.match(w):
            i += 1
            continue
        if w in funcs:
            return None
        if not _sh_wrapper(w) and not _sh_expansion_word(w):
            return f"an argument of `{os.path.basename(w.strip(chr(34) + chr(39)))}`"
        i = _sh_skip_wrapper(words, i + 1, _sh_wrapper(w) or w)
    return None


def _sh_prefix_ok(prefix: str, funcs: frozenset) -> bool:
    return _sh_prefix_why(prefix, funcs) is None


def _sh_string_why(outer: str, ctx: tuple) -> str | None:
    """None when the quoted string opening right after shell text ``outer`` is run as a script (see above), else
    why it is text."""
    cvars, funcs = ctx
    words = _sh_words(outer[:-1] if outer.endswith("$") else outer)
    if words is None:
        return None   # unreadable: fail closed
    if words and SH_ASSIGN_WORD.match(words[-1]) and words[-1].endswith("="):
        if SH_GIT_SSH.match(words[-1]):
            return "the value of GIT_SSH_COMMAND (git's transport)"
        v = re.match(r"[A-Za-z_]\w*", words[-1]).group()
        return None if v in cvars else f"the value of ${v}, which this file never runs"
    if words and SH_SHELL_OPT.match(words[-1]):
        return None
    i = 0
    while i < len(words):
        w = words[i]
        if SH_ASSIGN_WORD.match(w) or re.fullmatch(r"[(){}]+", w) or SH_NUM_WORD.match(w):
            i += 1
            continue
        if _sh_wrapper(w):
            i = _sh_skip_wrapper(words, i + 1, _sh_wrapper(w))
            continue
        b = os.path.basename(w.strip("\"'"))
        return None if (b in SH_SCRIPT_RUNNERS or w in funcs) else f"quoted text, an argument of `{b}`"
    return "quoted text in a command word"   # one program name, never a script (`print("x (ssh y)")` in a heredoc)


def _sh_string_is_script(outer: str, ctx: tuple) -> bool:
    return _sh_string_why(outer, ctx) is None


def _sh_frames(cmd: str, o: int) -> list:
    """The quoting / substitution frames open at offset ``o`` of one shell command."""
    frames = [["S", 0, 0, 0]]   # [kind, segment start, open offset, paren depth]; kind S = top / $( .. ), ` , ', ", $'
    i = 0
    while i < o:
        c = cmd[i]
        f = frames[-1]
        k = f[0]
        if k in ("S", "`"):
            if c == "\\":
                i += 2
                continue
            if c in "'\"":
                frames.append(["$'" if c == "'" and i and cmd[i - 1] == "$" else c, i + 1, i, 0])
            elif cmd.startswith("$(", i):
                frames.append(["S", i + 2, i, 0])
                i += 2
                continue
            elif c == "`":
                if k == "`":
                    frames.pop()
                else:
                    frames.append(["`", i + 1, i, 0])
            elif c == "(":
                f[3] += 1
                f[1] = i + 1
            elif c == ")":
                if f[3] == 0 and k == "S" and len(frames) > 1:
                    frames.pop()
                else:
                    f[3] = max(0, f[3] - 1)
                    f[1] = i + 1
            elif c in ";|&\n":
                f[1] = i + 1
        elif k == "'":
            if c == "'":
                frames.pop()
            elif c in ";|&(\n":
                f[1] = i + 1
        else:   # double quote or ANSI-C $'..': backslash escapes
            if c == "\\":
                i += 2
                continue
            if c == k[-1]:
                frames.pop()
            elif k == '"' and cmd.startswith("$(", i):
                frames.append(["S", i + 2, i, 0])
                i += 2
                continue
            elif k == '"' and c == "`":
                frames.append(["`", i + 1, i, 0])
            elif c in ";|&(\n":
                f[1] = i + 1
        i += 1
    return frames


def _sh_cmdpos(cmd: str, o: int, ctx: tuple) -> bool:
    """True when offset ``o`` of one shell command is in command position (see the block comment above)."""
    return _sh_cmdpos_why(cmd, o, ctx) is None


def _sh_cmdpos_why(cmd: str, o: int, ctx: tuple) -> str | None:
    """None when offset ``o`` of one shell command is in command position, else why not (the reason the
    differential arm reports for a site the base lint counted and this one drops)."""
    frames = _sh_frames(cmd, o)
    for n in range(len(frames) - 1, 0, -1):   # every string up to the nearest $( .. ) / backtick must be a script
        if frames[n][0] in ("S", "`"):
            break
        why = _sh_string_why(cmd[frames[n - 1][1]:frames[n][2]], ctx)
        if why:
            return why   # text first: inside a message, `(pinned ssh -l u h)` is prose, not an argument of `pinned`
    return _sh_prefix_why(cmd[frames[-1][1]:o], ctx[1])


def _sh_unquoted_subst(s: str):
    """The `$( .. )` / backtick bodies of shell line ``s`` that bash runs: never inside single quotes or `$'..'`, never
    an escaped backtick (t_667c1690: a backtick in a page text is not a command). Same (match) shape as re.finditer."""
    sq: list[tuple[int, int]] = []
    q, i = None, 0
    while i < len(s):
        c = s[i]
        if q is None:
            if c == "\\":
                i += 2
                continue
            if c == "'":
                q, start = ("$'" if i and s[i - 1] == "$" else "'"), i
            elif c == '"':
                q = '"'
        elif q == '"':
            if c == "\\":
                i += 2
                continue
            if c == '"':
                q = None
        else:
            if q == "$'" and c == "\\":
                i += 2
                continue
            if c == "'":
                sq.append((start, i))
                q = None
        i += 1
    if q in ("'", "$'"):
        sq.append((start, len(s)))
    for m in re.finditer(r"(?<!\\)\$\(([^()]*)\)|(?<!\\)`([^`]*)(?<!\\)`", s):
        if not any(a < m.start() < b for a, b in sq):
            yield m


def _sh_blank(m) -> str:
    """`$(body)` -> `$(    )`, `` `body` `` -> `` `    ` ``: same length, so offsets in the command stay valid."""
    g = m.group()
    k = 2 if g.startswith("$(") else 1
    return g[:k] + " " * (len(g) - k - 1) + g[-1]


SH_PARAM_OP = re.compile(r"\$\{(?:[A-Za-z_]\w*(?:\[[^]]*\])?|\d+|[@*#?$!-]):?[-=?+]")
SH_CMD_PREFIX = re.compile(r"^\s*(?:[A-Za-z_]\w*=\S*\s+)*\"?$")   # only assignments before it: the command word
SH_IN_ASSIGN = re.compile(r"""(?:^|[\s;&|(])[A-Za-z_]\w*(?:\[[^]]*\])?\+?=(?:"[^"]*|'[^']*|\S*)$""")   # inside X=..


def _sh_blank_params(cmd: str) -> str:
    """Blank (length-preserving) the word of every `${v:?msg}` / `${v?msg}` expansion: an error message, never run
    (`d=${3:?worker ssh dir}` is no ssh spawn, t_bc499ac6). A `-=+` word is a value that can run wherever the
    expansion sits (`timeout 5 ${SSH:-ssh} h job`): only its `${v:-` and `}` are blanked, so the word reads as the
    text it expands to (t_80e00c87). Inside an assignment (`X="${Y:-ssh}"`) it is a stored value, no spawn at that
    line: blanked whole (ruling t_80e00c87-param-default). An unclosed `${` is left as is (still counted). `$(..)` bodies inside the word
    are scanned on their own by sh_sites."""
    out, i = list(cmd), 0
    while (m := SH_PARAM_OP.search(cmd, i)) is not None:
        i, depth, q = m.end(), 1, None
        while i < len(cmd) and depth:
            c = cmd[i]
            if q:
                if c == "\\" and q == '"':
                    i += 2
                    continue
                q = None if c == q else q
                i += 1
                continue
            if c in "'\"":
                q = c
            elif c == "\\":
                i += 1
            elif cmd.startswith("${", i):
                depth, i = depth + 1, i + 1
            elif c == "}":
                depth -= 1
            i += 1
        if depth:
            break
        probe = cmd[m.end():i - 1].lstrip() + " " + cmd[i:].lstrip('"')   # the text the default runs as
        tracked = any(rx.match(probe) for rx in (SHELL_SSH, *dict(SHELL_KINDS).values()))   # a kind's command
        if m.group().endswith("?") or SH_IN_ASSIGN.search(cmd, 0, m.start()) or not (
                tracked or SH_CMD_PREFIX.match(cmd[:m.start()])):   # an argument (`"${T:-localhost}"`): as on main
            out[m.end():i - 1] = [ch if ch == "\n" else " " for ch in cmd[m.end():i - 1]]
        elif tracked:   # `"${SSH:-ssh}" -o .. h`: the quotes round the expansion are syntax too, or `"` reads as the host
            if 0 < m.start() and cmd[m.start() - 1] == '"' == cmd[i:i + 1]:
                out[m.start() - 1] = out[i] = " "
            out[m.start():m.end()], out[i - 1], i = " " * (m.end() - m.start()), " ", m.end()
    return "".join(out)


def _sh_admit_end(s: str, at: int) -> int:
    """Offset in s where the gating `ALLOC_RESERVATION=<admit>` value ENDS (the command at offset ``at`` carries it):
    the matching `)` of a `$(` value (nested substitutions included), the closing backtick, else the end of the
    `alloc-admit` word. Only a substitution that starts after this offset runs with the reservation set."""
    m = SH_GATE.search(s, at)
    a = s.find("alloc-admit", m.start())
    tok = s.rfind("ALLOC_RESERVATION=", m.start(), a)
    i = tok + len("ALLOC_RESERVATION=")
    if s.startswith('"', i):
        i += 1
    if s.startswith("$(", i):
        depth, q, k = 0, None, i
        while k < len(s):
            c = s[k]
            if q:
                if c == q:
                    q = None
                elif c == "\\" and q == '"':
                    k += 1
            elif c in "'\"" and depth:
                q = c
            elif c == "\\":
                k += 1
            elif c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
                if depth == 0:
                    return k
            k += 1
        return len(s)
    if s.startswith("`", i):
        e = s.find("`", i + 1)
        return e if e >= 0 else len(s)
    return a + len("alloc-admit")


CMDPOS = True   # t_667c1690 command-position rule; differential() turns it off to name the sites it drops on purpose


def sh_sites(text: str, drops: dict | None = None) -> list[tuple[str, str, int, bool]]:
    """Spawn sites of one shell file: [(scope, kind, line, gated)]. ``drops`` (t_667c1690): filled {line: why} for
    every program word the command-position rule rejects."""
    out = []
    stack: list[tuple[str, str]] = []           # (function name, indent)
    gated_in: dict[str, bool] = defaultdict(bool)
    cmd_vars = _sh_ctx(text) if CMDPOS else None
    printed = _sh_printed_lines(text) if CMDPOS else set()

    def substs(t):
        return list(_sh_unquoted_subst(t)) if CMDPOS else list(re.finditer(r"\$\(([^()]*)\)|`([^`]*)`", t))

    def blank(t):
        if not CMDPOS:
            return SH_SUBST.sub(_sh_blank, t)
        b = list(t)
        for m in substs(t):
            b[m.start():m.end()] = _sh_blank(m)
        return "".join(b)
    for i, line, breaks in _sh_logical_lines(text):   # heredoc bodies are still classified (fed to bash/ssh, they run),
        # except one that is only printed (_sh_printed_lines)
        m = SH_FUNC.match(line)
        if m:
            stack.append((m.group(2) or m.group(4), m.group(1) or m.group(3) or ""))
            continue
        if stack and re.match(r"^" + re.escape(stack[-1][1]) + r"\}\s*(?:#.*)?$", line):
            stack.pop()
            continue
        scope = stack[-1][0] if stack else "<top>"
        s = line.lstrip()
        lead = len(line) - len(s)
        if not s or s.startswith("#") or i in printed:
            continue
        cmds = _sh_commands(s)
        # each command's offset in s, by a cursor: two identical commands on one line get their own positions
        # (Prism fecf5ae12966)
        pos, cur = [], 0
        for c in cmds:
            at = s.find(c, cur)
            pos.append(at)
            cur = at + len(c)
        # gate in execution order: the reservation covers commands from the one that sets it ON, never a command
        # before it on the same line (`ssh h job; ALLOC_RESERVATION=$(alloc-admit ..)` is ungated)
        gate_at = min((p for p, c in zip(pos, cmds) if SH_GATE.search(c)), default=None)
        # a substitution runs when its word is expanded: it is gated only AFTER the admit's own value is done, never
        # one before the ALLOC_RESERVATION= token nor one inside the admit's own $(..) argv (#4330 r6, Prism
        # 01a4add5b51b / ad6631a44e67)
        subst_gate = _sh_admit_end(s, gate_at) if gate_at is not None else None
        n_outer = len(cmds)
        for m in substs(s):   # $(...) / `...` run even inside echo/printf (never inside '..', t_667c1690)
            body_at = m.start(1) if m.group(1) is not None else m.start(2)
            body = m.group(1) if m.group(1) is not None else m.group(2)
            cur = 0
            for c in _sh_commands(body):
                at = body.find(c, cur)
                cur = at + len(c)
                cmds.append(c)
                pos.append(body_at + at)
        for j, cmd in enumerate(cmds):   # one site per command (pipeline stages included): `a | ssh h x` per stage
            if SH_NOISE.match(cmd.lstrip()):
                continue
            # a substitution body is its own command (appended above): blank it (length-preserving) in the outer
            # command so `X=$(ssh h job)` counts once, not as the outer command AND the substitution
            view = _sh_blank_params(blank(cmd) if j < n_outer else cmd)
            kind = _classify_shell_text(view)
            if not kind:
                continue
            at: dict = {}
            for k in [k for k, _ in SHELL_KINDS] + ["ssh"]:
                dl: list = []
                for o in _sh_spawn_offsets(view, k, cmd_vars, dl if drops is not None else None):
                    at.setdefault(i + bisect.bisect_right(breaks, lead + pos[j] + o), k)
                for o, why in dl:   # the reason read on the whole line (its quotes), else on the one command
                    if why.startswith("an argument of"):
                        why = _sh_cmdpos_why(s, pos[j] + o, cmd_vars) or why
                    drops.setdefault(i + bisect.bisect_right(breaks, lead + pos[j] + o), why)
            if cmd_vars is not None and not at:
                continue   # every program word of this kind sits outside command position (t_667c1690)
            if j < n_outer:
                g = gated_in[scope] or (gate_at is not None and pos[j] >= gate_at)
            else:
                g = gated_in[scope] or (subst_gate is not None and pos[j] > subst_gate)
            # one site per PHYSICAL line the command's spawns sit on (a continued command reports where each spawn
            # is, never only its first line): discovery stays a superset of the per-line lint
            # each line keeps its own kind, in _classify_shell_at's order: `bash -c 'ssh h job; \\` + `docker run
            # img'` is ssh on line 1 AND docker-run on line 2, as the per-line lint saw it (Prism 08043514ed16)
            for ln, k in sorted(at.items()) or [(i + bisect.bisect_right(breaks, lead + pos[j]), kind)]:
                out.append((scope, k, ln, g))
        if gate_at is not None or (CMDPOS and SH_REFUSE.match(s)):
            gated_in[scope] = True
    return out


# ---------------------------------------------------------------- lint
def _py_header_comments(text: str) -> list[tuple[int, str]]:
    """(line number, physical line) of every whole-line COMMENT token in a Python file's header: before the first
    statement other than the module docstring. Text inside a string or docstring is never a COMMENT token, so a
    marker there does not count (Prism f2e898533a6d). Fails closed: a file tokenize cannot read has no header."""
    out = []
    docstring_ok = True
    try:
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            if tok.type == tokenize.COMMENT:
                if not tok.line[:tok.start[1]].strip():
                    out.append((tok.start[0], tok.line))
            elif tok.type in (tokenize.NL, tokenize.NEWLINE, tokenize.ENCODING):
                if tok.type == tokenize.NEWLINE:
                    docstring_ok = False
            elif tok.type == tokenize.STRING and docstring_ok:
                continue
            else:
                break
    except (tokenize.TokenError, SyntaxError, IndentationError):
        return []
    return out


def _sh_header_comments(text: str) -> list[tuple[int, str]]:
    """(line number, line) of a shell file's leading comment block: after an optional shebang, up to the first
    non-comment, non-blank line. A heredoc or quoted multi-line string always starts on a code line, so its
    body is never in this block (Prism f2e898533a6d)."""
    out = []
    for n, line in enumerate(text.split("\n"), 1):
        s = line.strip()
        if not s:
            continue
        if not s.startswith("#"):
            break
        out.append((n, line))
    return out


def oneshot_marker(text: str, python: bool = False) -> str | None:
    """The operator one-shot marker's reason (stripped; may be '') when a real header comment (see
    _py_header_comments / _sh_header_comments) within the first ONESHOT_HEAD_LINES lines carries one, else None."""
    for n, line in (_py_header_comments(text) if python else _sh_header_comments(text)):
        if n > ONESHOT_HEAD_LINES:
            break
        m = ONESHOT_RE.match(line.rstrip("\r\n"))
        if m:
            return m.group(1).strip()
    return None


def readprobe_markers(text: str, python: bool = False) -> list[tuple[str, str]]:
    """[(function, reason)] of the scheduled read-probe markers (t_d56918cb) in the same header block as the
    one-shot marker."""
    out = []
    for n, line in (_py_header_comments(text) if python else _sh_header_comments(text)):
        if n > ONESHOT_HEAD_LINES:
            break
        m = READPROBE_RE.match(line.rstrip("\r\n"))
        if m:
            out.append((m.group(1), m.group(2).strip()))
    return out


def _def_counts(text: str, python: bool) -> Counter:
    """{scope name: definitions} under the names py_sites / sh_sites give a site's scope (Prism 14fea2365f93): two
    defs of one name share a scope key, so a read-probe marker naming it would exempt both."""
    n: Counter = Counter()
    if not python:
        for _, line, _ in _sh_logical_lines(text):
            m = SH_FUNC.match(line)
            if m:
                n[m.group(2) or m.group(4)] += 1
        return n
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            return n

    def walk(node, prefix):
        for ch in ast.iter_child_nodes(node):
            if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                lam = isinstance(ch, ast.Lambda)
                q = (f"{prefix}.<lambda>" if prefix else "<lambda>") if lam else \
                    (f"{prefix}.{ch.name}" if prefix else ch.name)
                n[q] += 1
                walk(ch, q)
            else:
                walk(ch, prefix)
    walk(tree, "")
    return n


def _scheduled(text: str) -> str | None:
    """The first non-manual `# SCHEDULE:` header value, else None."""
    for line in text.split("\n"):
        m = SCHEDULE_HDR.match(line)
        if m and m.group(1).lower() != "manual":
            return m.group(1) or "?"
    return None


def load_singletons(root: Path, today: dt.date | None = None) -> tuple[dict, dict, list[str]]:
    """({id: row} of the LIVE rows of <root>/fleet/spawn-singletons.json, {id: row} of every row, findings).
    Absent file: no rows. A malformed file or row, or a duplicate id, raises ValueError (blind). An expired row is a
    finding and is not live. ``today`` defaults to the wall clock: expiry is always checked."""
    today = today or dt.date.today()
    p = root / SINGLETONS
    if not p.exists():
        return {}, {}, []
    rows = json.loads(p.read_text(encoding="utf-8")).get("sites")
    if not isinstance(rows, list):
        raise ValueError(f"{SINGLETONS} has no 'sites' list")
    live, every, out = {}, {}, []
    for r in rows:
        if not isinstance(r, dict) or any(not isinstance(r.get(k), str) or not r[k].strip() for k in SINGLETON_KEYS):
            raise ValueError(f"{SINGLETONS} row needs non-empty {', '.join(SINGLETON_KEYS)}: {r}")
        if not SINGLETON_PRAGMA.fullmatch(f"{SINGLETON_PREFIX} {r['id']}"):
            raise ValueError(f"{SINGLETONS} row id {r['id']!r} is not [A-Za-z0-9][A-Za-z0-9_.-]*")
        if not re.fullmatch(r"[0-9a-f]{64}", r["fn_sha"]):
            raise ValueError(f"{SINGLETONS} row {r['id']}: fn_sha must be 64 lowercase hex")
        if r["id"] in every:
            raise ValueError(f"{SINGLETONS}: duplicate row id {r['id']!r}")
        every[r["id"]] = r
        if dt.date.fromisoformat(r["expires"]) < today:
            out.append(f"{r['path']}: {SINGLETONS} row {r['id']} ({r['function']}) EXPIRED {r['expires']}: route "
                       f"the helper through alloc-admit, or renew the row with a reason")
            continue
        live[r["id"]] = r
    return live, every, out


SINGLETON_NEXT_HEADER = re.compile(rb"[A-Za-z_][A-Za-z0-9_]*\(\) \{")   # a top-level function header line, fullmatch


def singleton_function(raw: bytes, function: str) -> tuple[int, int, str] | str:
    """(header line, last span line, fn_sha) of ``function`` in a file's raw bytes, else why not. The header is the
    ONE physical line that is exactly `<function>() {`; the span runs to the line BEFORE the next line that is a
    top-level function header (SINGLETON_NEXT_HEADER), or to EOF (Prism 5ed1b7be03f5: no closing-brace search, so an
    inner column-0 `}` cannot end it early). Trailing comments/blank lines are pinned too: an edit there re-pins.
    fn_sha = sha256 of the span's raw bytes, newlines included: no decoding, stripping or continuation logic. Lines are
    split on b"\\n" only (a file whose decoded text breaks lines elsewhere is refused)."""
    lines = raw.split(b"\n")
    head = f"{function}() {{".encode("utf-8")
    hits = [n for n, ln in enumerate(lines) if ln == head]
    if len(hits) != 1:
        return f"its function header `{function}() {{` is on {len(hits)} lines of this file, not exactly 1"
    nxt = next((n for n in range(hits[0] + 1, len(lines)) if SINGLETON_NEXT_HEADER.fullmatch(lines[n])), None)
    lo = sum(len(ln) + 1 for ln in lines[:hits[0]])
    if nxt is None:
        hi, end = len(raw), len(lines) - 1 - (lines[-1] == b"")   # EOF; a final newline adds no line
    else:
        hi, end = sum(len(ln) + 1 for ln in lines[:nxt]), nxt - 1
    return hits[0] + 1, end + 1, hashlib.sha256(raw[lo:hi]).hexdigest()


def singleton_pragmas(text: str) -> list[tuple[int, str | None]]:
    """(pragma line, row id or None when malformed) for every physical line whose stripped text starts with the
    pragma prefix. Plain text: no shell parsing at all."""
    out = []
    for n, raw in enumerate(text.splitlines(), 1):
        st = raw.strip()
        if st.startswith(SINGLETON_PREFIX):
            m = SINGLETON_PRAGMA.fullmatch(st)
            out.append((n, m.group(1) if m else None))
    return out


def apply_singletons(sites: list, pragmas: list, live: dict, every: dict, raws: dict) -> tuple[list, list[str], set]:
    """Mark the spawn sites inside a validly pinned function gated. pragmas: (path, line, id); raws: {path: raw bytes,
    or None when its line breaks are not plain \\n}. Returns (sites, findings, ids named by any pragma)."""
    uses = Counter(i for _, _, i in pragmas if i)
    named = set(uses)
    out, cover = [], set()
    for p, ln, i in pragmas:
        r = live.get(i)
        span = None
        if i is None:
            why = (f"malformed: the pragma line must be exactly `{SINGLETON_PREFIX} <row-id>`, in a bash file "
                   f"(Python spawns gate through alloc_client)")
        elif r is None:
            why = (f"row {i} is EXPIRED in {SINGLETONS}" if i in every
                   else f"row {i} is not in {SINGLETONS}")
        elif r["path"] != p:
            why = f"row {i} is for {r['path']}, not this file"
        elif uses[i] > 1:
            why = f"row {i} is named by {uses[i]} pragmas in the tree; one row covers ONE function"
        elif raws.get(p) is None:
            why = "the file breaks lines with something other than \\n; the pinned bytes are ambiguous"
        elif isinstance(span := singleton_function(raws[p], r["function"]), str):
            why = f"row {i}: {span}"
        elif not span[0] < ln < span[1]:
            why = f"row {i}: the pragma is not inside {r['function']} (lines {span[0]}-{span[1]})"
        elif span[2] != r["fn_sha"]:
            why = (f"singleton: function changed, re-review and re-pin row {i} "
                   f"({r['function']} lines {span[0]}-{span[1]} fn_sha {span[2]})")
        elif not any(sp == p and span[0] <= sl <= span[1] for sp, _, _, sl, _ in sites):
            why = f"row {i}: {r['function']} holds no spawn"
        else:
            cover.update((p, sl) for sl in range(span[0], span[1] + 1))
            continue
        out.append(f"{p}:{ln}: `{SINGLETON_PREFIX}` does not apply: {why}")
    sites = [(p, sc, k, ln, g or (p, ln) in cover) for p, sc, k, ln, g in sites]
    return sites, out, named


# Door consumption (t_a951b32b, fleet priority P6; Apollo terminal ruling 2026-11-05 13:0x, exact-shape cut round 5
# 17:56). A row of fleet/spawn-allowlist.json or fleet/spawn-singletons.json that carries `"consumes": "door"` names a
# start site that must ask the shared admission door before it starts. Exact facts only; no reading of either language:
#   - the row's fn_sha pins the function bytes (bash: the singleton_function span; Python: the def's lines
#     `lineno..end_lineno`, joined with \n plus a final \n). Any other `consumes` value is red.
#   - Python: the def (qualified name; if/try/with/for/while bodies do not change the prefix) must hold an ast.Call
#     whose func is Name(id='authorize_start') or Attribute(attr='authorize_start'), in the def's OWN scope: nested
#     FunctionDef/AsyncFunctionDef/Lambda/ClassDef bodies are skipped. A `def authorize_start`, a bare reference, a
#     comment or a string is not a Call.
#   - bash (round 6: POSITION, not content; no reading of bash at all): the ONE line that is exactly
#     `<function>() {` must be followed by a closing line that is exactly `}` before the next top-level header or
#     EOF (else red), and the FIRST line after the header, with leading spaces and tabs stripped, must EQUAL
#     DOOR_BASH_LINE. Nothing precedes that line inside the function, so it cannot sit in a quote, heredoc, comment
#     or arithmetic region; what follows it is irrelevant (the call already happened). The unit id is the
#     function's first argument. A wrapper, a sourced helper, or the line in any other position never counts.
#   - bash (round 7, Prism f2343db9607d): besides that one header line, ANY raw line of the file that could define the
#     same name is red: `function <name>` with <name> a whole word, or <name> + optional spaces + `()`, anywhere in the
#     line (an `eval "<name>() {...}"` string, a heredoc decoy, a comment all count). One regex over raw lines, no
#     lexer; it over-approximates on purpose. A plain call `<name> arg` has no `()` and stays green.
# THREAT MODEL (Apollo round 7, 2026-11-05): this rule catches ACCIDENTAL drift at an allowlisted spawn site: someone
# edits the pinned function and the door call goes missing, moves, or gets shadowed by a second definition. It does
# NOT try to catch deliberate obfuscation inside our own repo (a function name built at runtime, sourced or generated
# code, an alias). Spawn-site files are review-gated (Prism plus an operator); review is the control for that. The
# runtime door cannot see a code path that never calls it, so for accidental drift this lint is the only check. A
# finding that needs deliberate obfuscation is answered `by-design door rule threat model`; one an ordinary edit can
# reach is fixed.
DOOR_BASH_LINE = 'ci_door_take "$1" || return 1'   # the ONE canonical bash door call: first line of the pinned function


def _py_door_call(fn) -> bool:
    """An ast.Call to authorize_start in ``fn``'s own scope (nested defs, lambdas and classes skipped)."""
    todo = list(fn.body)
    while todo:
        node = todo.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            continue
        if isinstance(node, ast.Call) and (
                (isinstance(node.func, ast.Name) and node.func.id == "authorize_start")
                or (isinstance(node.func, ast.Attribute) and node.func.attr == "authorize_start")):
            return True
        todo.extend(ast.iter_child_nodes(node))
    return False


def _sh_door_problem(raw: bytes, function: str) -> str | None:
    """None when the first line after the bash function's header is DOOR_BASH_LINE (and it has a closing line)."""
    lines = raw.split(b"\n")
    head = f"{function}() {{".encode("utf-8")
    hits = [n for n, ln in enumerate(lines) if ln == head]
    if len(hits) != 1:
        return f"its function header `{function}() {{` is on {len(hits)} lines of this file, not exactly 1"
    name = re.escape(function.encode("utf-8"))
    redef = re.compile(rb"(?<![A-Za-z0-9_])function\s+" + name + rb"(?![A-Za-z0-9_])"
                       rb"|(?<![A-Za-z0-9_])" + name + rb"\s*\(\s*\)")
    for n, ln in enumerate(lines):
        if n != hits[0] and redef.search(ln):
            return f"line {n + 1} defines `{function}` again (any `function {function}` or `{function}()` outside " \
                   f"the one header line is red)"
    end = None
    for n in range(hits[0] + 1, len(lines)):
        if lines[n] == b"}":
            end = n
            break
        if SINGLETON_NEXT_HEADER.fullmatch(lines[n]):
            break
    if end is None:
        return f"no closing `}}` line for {function} before the next function header or EOF"
    if end == hits[0] + 1 or lines[hits[0] + 1].lstrip(b" \t") != DOOR_BASH_LINE.encode("utf-8"):
        return f"the first line after `{function}() {{` is not exactly `{DOOR_BASH_LINE}`"
    return None


def _py_defs(tree, function: str) -> list:
    """Every non-class def whose qualified name is ``function``; only def/class nesting adds to the prefix."""
    hits = []

    def walk(node, prefix):
        for ch in ast.iter_child_nodes(node):
            if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                q = f"{prefix}.{ch.name}" if prefix else ch.name
                if q == function and not isinstance(ch, ast.ClassDef):
                    hits.append(ch)
                walk(ch, q)
            else:
                walk(ch, prefix)   # if/try/with/for/while bodies keep the prefix (Prism P2 conditional definitions)
    walk(tree, "")
    return hits


def door_span(raw: bytes, function: str, python: bool) -> tuple[bytes, str, str | None] | str:
    """(function bytes, sha256, why the site does not consult the door or None) of ``function`` in ``raw``, else
    why the function cannot be pinned. Python: a dotted qualified def name."""
    if not python:
        span = singleton_function(raw, function)
        if isinstance(span, str):
            return span
        return (b"\n".join(raw.split(b"\n")[span[0] - 1:span[1]]), span[2], _sh_door_problem(raw, function))
    try:
        tree = ast.parse(raw)
    except (SyntaxError, ValueError) as e:
        return f"unparseable ({e.__class__.__name__})"
    hits = _py_defs(tree, function)
    if len(hits) != 1:
        return f"def `{function}` is defined {len(hits)} times in this file, not exactly 1"
    body = b"\n".join(raw.split(b"\n")[hits[0].lineno - 1:hits[0].end_lineno]) + b"\n"
    why = None if _py_door_call(hits[0]) else "the def holds no ast.Call to authorize_start in its own scope"
    return body, hashlib.sha256(body).hexdigest(), why


def door_findings(root: Path, allow_rows: list, singleton_rows: dict) -> list[str]:
    """Red lines for every `consumes` row (see DOOR_BASH_LINE)."""
    out = []
    rows = [(r, r.get("scope")) for r in allow_rows] + [(r, r.get("function")) for r in singleton_rows.values()]
    for r, function in rows:
        if "consumes" not in r:
            continue
        where = f"{r.get('path')}: {function}"
        if r["consumes"] != "door":
            out.append(f"{where}: consumes must be exactly \"door\", got {r['consumes']!r}")
            continue
        try:
            raw = (root / r["path"]).read_bytes()
        except OSError as e:
            out.append(f"{where}: consumes door: file unreadable ({e.__class__.__name__})")
            continue
        python = is_python(r["path"], raw.decode("utf-8", errors="replace"))
        if function in (None, "<top>", "<module>"):
            out.append(f"{where}: consumes door needs a function scope, not top level")
            continue
        span = door_span(raw, function, python)
        if isinstance(span, str):
            out.append(f"{where}: consumes door: {span}")
            continue
        _, sha, why = span
        if not re.fullmatch(r"[0-9a-f]{64}", str(r.get("fn_sha", ""))):
            out.append(f"{where}: consumes door row needs fn_sha (64 lowercase hex); current fn_sha {sha}")
        elif r["fn_sha"] != sha:
            out.append(f"{where}: door: function changed, re-review and re-pin fn_sha {sha}")
        if why is not None:
            out.append(f"{where}: start site does not consult the door: {why}")
    return out


# Door sites (t_e66b68c3, P6 follow-up for P3 Prism t_d5909716). A DOOR SITE is a start boundary that spawns no
# process (Prism's one-per-review authorize_start in prism-router dispatcher.py:_door_authorize hands work to a
# long-lived member session), so a spawn row (count >= 1) cannot express it. fleet/door-sites.json
# {"sites": [{path, function, fn_sha, why}]}: each row gets EXACTLY the Python door rule above (door_span: exact
# qualified-name lookup, fn_sha pin, an ast.Call to authorize_start in the def's own scope) and no spawn-count check.
# Python only: a bash path is refused (the bash consumer, P2, has real spawn sites and uses `consumes: door` rows).
# Missing function / stale fn_sha / no call: red, like a spawn row. Absent file: no rows. Malformed: blind (rc 2).
# Same threat model as door consumption (accidental drift; see the THREAT MODEL above).
DOOR_SITE_KEYS = ("path", "function", "fn_sha", "why")


def load_door_sites(root: Path) -> list[dict]:
    """Rows of <root>/fleet/door-sites.json. Absent: []. A malformed file or row raises ValueError (blind)."""
    p = root / DOOR_SITES
    if not p.exists():
        return []
    rows = json.loads(p.read_text(encoding="utf-8")).get("sites")
    if not isinstance(rows, list):
        raise ValueError(f"{DOOR_SITES} has no 'sites' list")
    for r in rows:
        if not isinstance(r, dict) or any(not isinstance(r.get(k), str) or not r[k].strip() for k in DOOR_SITE_KEYS):
            raise ValueError(f"{DOOR_SITES} row needs non-empty {', '.join(DOOR_SITE_KEYS)}: {r}")
    return rows


def door_site_findings(root: Path, rows: list) -> list[str]:
    """Red lines for every fleet/door-sites.json row (the Python door rule, no spawn count)."""
    out, seen = [], set()
    for r in rows:
        where = f"{r['path']}: {r['function']}"
        if (r["path"], r["function"]) in seen:
            out.append(f"{DOOR_SITES}: duplicate door-site row ({r['path']}, {r['function']})")
            continue
        seen.add((r["path"], r["function"]))
        try:
            raw = (root / r["path"]).read_bytes()
        except OSError as e:
            out.append(f"{where}: door site: file unreadable ({e.__class__.__name__})")
            continue
        if not is_python(r["path"], raw.decode("utf-8", errors="replace")):
            out.append(f"{where}: door site refused: {DOOR_SITES} rows are Python only (a bash start site has a "
                       f"spawn: use a `consumes: door` spawn row)")
            continue
        span = door_span(raw, r["function"], True)
        if isinstance(span, str):
            out.append(f"{where}: door site: {span}")
            continue
        _, sha, why = span
        if not re.fullmatch(r"[0-9a-f]{64}", r["fn_sha"]):
            out.append(f"{where}: door site row needs fn_sha (64 lowercase hex); current fn_sha {sha}")
        elif r["fn_sha"] != sha:
            out.append(f"{where}: door site: function changed, re-review and re-pin fn_sha {sha}")
        if why is not None:
            out.append(f"{where}: door site does not consult the door: {why}")
    return out


def external_link_root(root: Path, f: str, cache: dict) -> str | None:
    """t_0723a402: the external root (config/external-roots.json, scripts/lib/external_roots.py) a tracked SYMLINK <f>
    points under when that root is ABSENT in this checkout (a plain clone of main: skills-shared is its own repo since
    home #11052), else None. Such a link is another repository's file, not home's to scan. The registry is read only
    on the first unreadable file (an unreadable registry raises: never guessed); a root that is present, or any other
    unreadable file, is None and the caller stays strict."""
    p = root / f
    if not os.path.islink(p):
        return None
    if "roots" not in cache:   # by path: a caller (derived-artifacts _load_module) restores sys.path after import
        import importlib.util
        spec = importlib.util.spec_from_file_location("lss_external_roots", Path(__file__).resolve().parent / "lib"
                                                      / "external_roots.py")
        xr = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(xr)
        cache["roots"] = xr.load(root)
    if not cache["roots"]:
        return None
    target = os.path.normpath(os.path.join(os.path.dirname(os.path.join(str(root), f)), os.readlink(p)))
    try:
        rel = Path(target).relative_to(Path(os.path.normpath(str(root)))).as_posix()
    except ValueError:
        return None
    r = next((r for r in cache["roots"] if rel == r or rel.startswith(r + "/")), None)
    return r if r is not None and not os.path.lexists(root / r) else None


def collect_sites(root: Path, strict: bool = False, markers: dict | None = None, singletons: tuple | None = None,
                  findings: list | None = None, skipped: dict | None = None, only: set | None = None,
                  probes: dict | None = None):
    """strict (the seed): a file that cannot be read raises, never shrinks the inventory silently (Prism
    33f6bb1fe4e4: one unreadable file would otherwise delete its rows from a re-seeded allowlist).
    markers: when a dict, filled {path: (reason, non-manual SCHEDULE value or None)} for every file carrying
    the operator one-shot marker (t_9a970a74).
    singletons: (live, every) rows from load_singletons (None: read <root>/fleet/spawn-singletons.json with today's
    date); a bash spawn under a valid supervisor-singleton pragma is gated. findings: when a list, extended with the
    pragma and stale-row findings (t_a93526ab).
    skipped: when a dict, filled {path: root} for every tracked link into an ABSENT external root that strict mode
    skipped instead of raising (t_0723a402); one stderr line per root names the count either way.
    only: when a set, spawn sites are parsed only in those paths (every file is still read, so `read`, `skipped` and
    the pragmas are the same); a caller that reads counts for a known path set (derived-artifacts gen spawn-allowlist)
    gets the same sites for those paths (pragma `findings` are only right for paths in it). Parsing every scanned
    file was ~45 of the heal's CPU-s a run (t_5398e68d).
    probes: when a dict, filled {path: ([(function, reason)], non-manual SCHEDULE value or None, {scope name:
    number of definitions})} for every file carrying a scheduled read-probe marker (t_d56918cb, t_4158c66e)."""
    if singletons is None:
        singletons = load_singletons(root)[:2]
    pragmas, raws = [], {}
    files = scan_files(root, strict)
    read = 0
    sites = []   # (path, scope, kind, line, gated)
    ext_cache, skips = {}, {}
    for f in files:
        try:
            text = (root / f).read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            if strict:
                r = external_link_root(root, f, ext_cache)
                if r is None:
                    if os.path.islink(root / f) and not os.path.exists(root / f):   # t_f5a1f0d6: name link + target
                        raise OSError(e.errno, "tracked link %s -> %s dangles: its target is not in this checkout"
                                      % (f, os.readlink(root / f))) from e
                    raise
                skips[f] = r
            continue
        read += 1
        if markers is not None:
            why = oneshot_marker(text, is_python(f, text))
            if why is not None:
                markers[f] = (why, _scheduled(text))
        if probes is not None and "spawn-site-readprobe" in text:
            rp = readprobe_markers(text, is_python(f, text))
            if rp:
                probes[f] = (rp, _scheduled(text), _def_counts(text, is_python(f, text)))
        py = is_python(f, text)
        if SINGLETON_PREFIX in text:   # a pragma in a Python file never applies (bash only): its id reads as None
            pragmas += [(f, ln, None if py else i) for ln, i in singleton_pragmas(text)]
            try:
                raw = (root / f).read_bytes()
            except OSError:
                if strict:
                    raise
                raw = None
            # the pragma's line number comes from text.splitlines(); the span from raw b"\n" splits: they must agree
            raws[f] = raw if raw is not None and len(text.splitlines()) == raw.count(b"\n") + (
                not raw.endswith(b"\n") and raw != b"") else None
        if not PREFILTER.search(text) or (only is not None and f not in only):
            continue
        rows = py_sites(f, text) if py else sh_sites(text)
        sites += [(f, sc, k, ln, g) for sc, k, ln, g in rows]
    for r in sorted(set(skips.values())):
        n = sum(1 for v in skips.values() if v == r)
        print("spawn-site: skipped %d tracked link(s) into absent external root %r (another repo's files, not scanned)"
              % (n, r), file=sys.stderr)
    if skipped is not None:
        skipped.update(skips)
    live, every = singletons
    sites, out, named = apply_singletons(sites, pragmas, live, every, raws)
    out += [f"{r['path']}: {SINGLETONS} row {i} ({r['function']}) is stale: no pragma names it; delete the row"
            for i, r in sorted(live.items()) if i not in named]
    if findings is not None:
        findings += out
    return read, sites


def allowlist_format_findings(allowlist: Path, name: str = ALLOWLIST) -> list[str]:
    """t_48126606: the committed allowlist must be byte-equal to its canonical dump (json.dumps indent=2, ASCII
    escapes, final newline). A few hand-indented lines made every derive PR (scripts/derived-artifacts.py
    gen spawn-allowlist) a whole-file rewrite that conflicted with every open PR touching the file."""
    text = allowlist.read_text(encoding="utf-8")
    canon = json.dumps(json.loads(text), indent=2) + "\n"
    if text == canon:
        return []
    have, want = text.splitlines(), canon.splitlines()
    for i, (a, b) in enumerate(itertools.zip_longest(have, want), 1):
        if a != b:
            return [f"{name}:{i}: not its canonical dump (json.dumps indent=2 + newline); first off-format line "
                    f"{(a or '<EOF>')[:80]!r}, want {(b or '<EOF>')[:80]!r}"]
    return [f"{name}: not its canonical dump (final newline)"]


def load_allowlist(path: Path) -> list[dict]:
    """Rows of the allowlist. A row carries `expires` (YYYY-MM-DD), or a `class` (ROW_CLASSES) and no expiry
    (t_667c1690); a row with both, or neither, is malformed (blind)."""
    doc = json.loads(path.read_text(encoding="utf-8"))
    rows = doc.get("sites")
    if not isinstance(rows, list):
        raise ValueError("allowlist has no 'sites' list")
    for r in rows:
        for k in ("path", "scope", "kind", "count", "reason"):
            if k not in r:
                raise ValueError(f"allowlist row missing {k!r}: {r}")
        if not isinstance(r["count"], int) or r["count"] < 1:
            raise ValueError(f"allowlist row count must be an int >= 1: {r}")
        if not str(r["reason"]).strip():
            raise ValueError(f"allowlist row has an empty reason: {r}")
        if "class" in r:
            if r["class"] not in ROW_CLASSES:
                raise ValueError(f"allowlist row class must be one of {', '.join(ROW_CLASSES)}: {r}")
            if "expires" in r:
                raise ValueError(f"allowlist row has a class AND an expiry (a classed row never expires): {r}")
            if "\n" in str(r["reason"]):
                raise ValueError(f"allowlist row class reason must be one line: {r}")
            continue
        if "expires" not in r:
            raise ValueError(f"allowlist row missing 'expires' (or a 'class'): {r}")
        dt.date.fromisoformat(r["expires"])
    return rows


# ---------------------------------------------------------------- row classes (t_667c1690)
# A row may carry "class" instead of "expires": a spawn that places no work, so there is nothing to cut over. The
# class must be EARNED at every ungated site of the row (Apollo 13:05 on t_667c1690: a class declared in JSON proves
# nothing); a classed row that does not earn it is a finding, and the stale check still applies (site gone = row
# goes). A row with no class still needs an expiry. What each class checks:
#   readprobe      kind ssh; the function holds no other spawn kind; every site shows a timeout of at most
#                  BOUND_MAX_S on the whole call and a visible remote command with no detach form (site_problems)
#   control        kind ssh or kickstart; the function holds no docker-run, runner-mint or workflow-run, does not
#                  pick its host from the pool (no host_preference / candidates / choose_host / pick_host call, no
#                  placement or alloc helper call), and every ssh site shows a visible remote command whose every
#                  verb is a CONTROL_VERBS verb (site_problems)
#   own-allocator  the file imports a module of OWN_ALLOCATORS: the spawn is gated by that allocator, not allocd
#                  (ci_runner_pool: CI capacity is the per-box CI allocator's, Apollo's ruling on t_6b69ae2c)
#   safety-drill   (Apollo 09:05 on t_667c1690) kind ssh, docker-run or systemd-run; the file is a REGISTERED drill (its
#                  name, or the name of a registered drill file that names it, is in DRILL_REGISTRY) and the function
#                  does not pick its host from the pool (as control): a drill runs on the host it names
#   fixed-host     (t_915772da) kind ssh or systemd-run; the function holds no docker-run, runner-mint or workflow-run
#                  and does not pick its host from the pool (as control); the reason is at least FIXED_HOST_REASON_MIN
#                  characters and no other fixed-host row has it. For a call that can only run on the one machine it
#                  names (that machine's files, screen, service or appliance), so allocd has nothing to choose, and
#                  whose command or bound the lint cannot read. What runs and why there is the reviewed claim of the
#                  reason; a template reason is a claim nobody made, so a repeated one is red.
#   ci-job         (t_b812e37e) kind docker-run; the function holds no other spawn kind and does not pick its host, the
#                  file points docker at no other host, docker is the command itself (nothing such as ssh carries it), and a workflow or action under .github/ runs the script, or runs
#                  a script beside it that names it (any number of such steps). A person may still run it by hand: that
#                  container is on their own machine
ROW_CLASSES = ("readprobe", "control", "own-allocator", "safety-drill", "fixed-host", "ci-job")
ALLOWED_SITES = {
    ("scripts/release.py", "dispatch_desktop_build", "workflow-run"):
        "hermes-agent: starts the Stable Release workflow; GitHub places its jobs, so allocd has no host to choose",
}
DOCKER_ENV = re.compile(r"\bDOCKER_(?:HOST|CONTEXT)\b")
# the words after `docker`, of a shell command and of a python argv list alike (quotes and commas part them)
DOCKER_WORD = re.compile(r"""\bdocker\b(?![\w/.-])["']?""")
ARG_WORD = re.compile(r"""(?:[\s,]|\\\n)*((?:"(?:\\.|[^"\\])*"|'[^']*'|\\.|[^\s"',\\])+)""")
SSH_NAMED = re.compile(r"(?i)(?<!\.)ssh")   # `ssh`, `_ssh(`, `SSH_CMD`; not `~/.ssh`
FIXED_HOST_KINDS = frozenset(("ssh", "systemd-run"))
FIXED_HOST_REASON_MIN = 40
DRILL_REGISTRY = "config/backup-lanes.json"
SAFETY_DRILL_KINDS = frozenset(("ssh", "docker-run", "systemd-run"))
CONTROL_KINDS = frozenset(("ssh", "kickstart"))
CONTROL_NEVER = frozenset(("docker-run", "runner-mint", "workflow-run"))
OWN_ALLOCATORS = {"ci_authority": "the CI per-box allocator's host authority (fleet/ci-hosts.json)"}
HOST_PICK_NAMES = frozenset(("host_preference", "candidates", "choose_host", "pick_host"))
SH_HOST_PICK = re.compile(r"\b(?:host_preference|candidates|choose_host|pick_host|alloc-admit|alloc_admit|alloc_client|"
                          r"placement[._-](?:admit|choose|pick|may_start)\w*)\b")
def _py_scope_nodes(tree) -> dict:
    """{scope name as py_sites gives it: [def nodes]}; '<module>' is the module itself."""
    out: dict = defaultdict(list)
    out["<module>"].append(tree)

    def walk(node, prefix):
        for ch in ast.iter_child_nodes(node):
            if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                q = (f"{prefix}.<lambda>" if prefix else "<lambda>") if isinstance(ch, ast.Lambda) else \
                    (f"{prefix}.{ch.name}" if prefix else ch.name)
                out[q].append(ch)
                walk(ch, q)
            else:
                walk(ch, prefix)
    walk(tree, "")
    return out


def _py_own_nodes(node):
    """Every node of a scope's own body (nested def / class / lambda bodies excluded)."""
    todo = list(ast.iter_child_nodes(node))
    while todo:
        n = todo.pop()
        yield n
        if not isinstance(n, _DEFS):
            todo.extend(ast.iter_child_nodes(n))


def _call_name(call: ast.Call) -> tuple[str, str]:
    """(called name, receiver name or '')."""
    f = call.func
    if isinstance(f, ast.Name):
        return f.id, ""
    if isinstance(f, ast.Attribute):
        return f.attr, (_name(f.value) if isinstance(f.value, (ast.Name, ast.Attribute)) else "")
    return "", ""


def _sh_scope_text(text: str) -> dict:
    """{shell scope name as sh_sites gives it: [(first line, logical line)]}."""
    out: dict = defaultdict(list)
    stack: list = []
    for i, line, breaks in _sh_logical_lines(text):
        m = SH_FUNC.match(line)
        if m:
            stack.append((m.group(2) or m.group(4), m.group(1) or m.group(3) or ""))
            continue
        if stack and re.match(r"^" + re.escape(stack[-1][1]) + r"\}\s*(?:#.*)?$", line):
            stack.pop()
            continue
        out[stack[-1][0] if stack else "<top>"].append((i, line, len(breaks)))
    return out


# ---- earned classes (Apollo 13:05 on t_667c1690): a classed row's sites must SHOW the property its class claims
# The lint reads, at every ungated site of the row's kind in the row's function, the remote command and the bound:
#   readprobe  (a) a hard bound on the WHOLE call of at most BOUND_MAX_S seconds: the timeout command wrapping ssh
#              (`timeout 20 ssh ..`, or a $VAR this file sets to timeout) or a python subprocess `timeout=` (on
#              the call, on a helper of this file the call hands the argv to, or a Popen's .communicate(timeout=)),
#              whose value the lint can read (a number, a module constant, a parameter default). ssh's own
#              ConnectTimeout bounds only the connect, so it never counts.
#              (b) a remote command the lint can see (a literal, not "$cmd" or stdin) with no detach form
#              (DETACH_RE: nohup, setsid, disown, systemd-run, a lone `&`, docker run -d, tmux new, screen -dm)
#   control    the remote command is visible, has no detach form, and every command in it (split on ; && || |)
#              runs a verb of CONTROL_VERBS (docker only with a DOCKER_CONTROL_SUBS subcommand); a kickstart site
#              is launchctl itself
# A site that shows neither keeps a dated row: the classifier (t667_classify.py) runs these checks before it
# writes a class.
BOUND_MAX_S = 300
# t_4bb97725 (Ace, Discord 1587064679996592343): these change nothing on the host, so an ssh site that runs only them
# needs no row (no_row_sites). Never add an interpreter (bash, python3) or a writer (git, rm, install).
NO_ROW_VERBS = frozenset(("test", "true", "id", "sha256sum"))
CONTROL_VERBS = NO_ROW_VERBS | frozenset(("systemctl", "launchctl", "docker", "kill", "pkill", "killall", "reboot",
                                          "shutdown", "journalctl", "fleet-pause", "fleet-reboot"))
DOCKER_CONTROL_SUBS = frozenset(("ps", "inspect", "restart", "stop", "start", "logs", "kill"))
CONTROL_FILTERS = frozenset(("head", "tail", "grep", "wc", "tr", "cut", "true"))   # after a `|` (or `|| true`)
DETACH_RE = re.compile(r"\b(?:nohup|setsid|disown|systemd-run)\b|\btmux\s+new(?:-session)?\b|\bscreen\s+-\w*[dm]"
                       r"|\bdocker\s+(?:container\s+)?run\b[^;|&]*?\s(?:-\w*d\w*|--detach)\b|(?<![&>|])&(?![&>])")
# a command handed to the at / batch queue runs after the ssh returns (t_6e5d04b6): `echo job | at now`, `batch <f`
AT_QUEUE_RE = re.compile(r"(?:^|[;&|(\n])\s*(?:(?:sudo|env|nice|command)\s+(?:-\S+\s+)*)*(?:\S*/)?(?:at|batch)(?=\s|$)")


def _ssh_forks(opts: list) -> bool:
    """True when ssh option words ``opts`` (between ssh and the host) send ssh to the background after auth: `-f`,
    `-f` inside a flag group (`-fN`, `-tf`), or `-o ForkAfterAuthentication=yes` (t_6e5d04b6). A flag that takes an
    operand ends the group (`-p22f` is port 22f, never -f)."""
    i = 0
    while i < len(opts):
        t = opts[i]
        i += 1
        if not isinstance(t, str) or not t.startswith("-") or t.startswith("--"):
            continue
        for j, c in enumerate(t[1:], 2):
            if c == "f":
                return True
            if c in SSH_ARG_FLAGS:
                v = t[j:]
                if not v:   # the operand is the next word
                    v = opts[i] if i < len(opts) and isinstance(opts[i], str) else ""
                    i += 1
                k, _, val = v.replace(" ", "=", 1).partition("=")
                if c == "o" and k.strip().lower() == "forkafterauthentication" \
                        and val.strip().strip("\"'").lower() not in ("no", "false"):
                    return True
                break
    return False
SH_DURATION = re.compile(r"^(\d+(?:\.\d+)?)([smhd]?)$")
_DUR_MULT = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}
SH_REDIR_TOK = frozenset((">", ">>", "<", "<<", "<<<", ">&", "<&", "&>", ">|", "&>>"))


def _secs(v) -> float | None:
    m = SH_DURATION.match(str(v).strip())
    return float(m.group(1)) * _DUR_MULT[m.group(2)] if m else None


def _remote_verbs(cmd: str) -> list | None:
    """The command word of every command in remote shell text ``cmd`` (split on ; && || | and newlines, wrappers
    such as sudo skipped), with docker's subcommand as `docker <sub>`; None when a command word is not a literal."""
    try:
        lex = shlex.shlex(cmd, posix=True, punctuation_chars=";&|()<>")
        lex.whitespace_split = True
        toks = list(lex)
    except ValueError:
        return None
    verbs, seg, after = [], [], [""]

    def close():
        if not seg:
            return True
        words = list(seg)
        j = 0
        while j < len(words) and (SH_ASSIGN_WORD.match(words[j]) or _sh_wrapper(words[j])):
            w = _sh_wrapper(words[j])
            j = _sh_skip_wrapper(words, j + 1, w) if w else j + 1
        if j >= len(words) or "$" in words[j] or "`" in words[j] or "{" in words[j]:
            return False
        v = os.path.basename(words[j])
        if v == "docker":
            rest = [w for w in words[j + 1:] if not w.startswith("-")]
            v = f"docker {rest[0] if rest else ''}"
        verbs.append(f"|{v}" if after[0] in ("|", "||") else v)
        seg.clear()
        return True
    redir = False
    for t in toks:
        if t in (";", "&&", "||", "|", "\n", "(", ")", "&"):
            if not close():
                return None
            after[0] = t
            redir = False
        elif t in SH_REDIR_TOK or (t and set(t) <= set("<>&|") and t not in ("|", "&")):
            redir = True
        elif redir:
            redir = False   # the redirection's target
        else:
            seg.append(t)
    if not close():
        return None
    return verbs


def _verb_ok(v: str) -> bool:
    if v.startswith("|"):
        return v[1:] in CONTROL_FILTERS or _verb_ok(v[1:])
    if v.startswith("docker "):
        return v.split(" ", 1)[1] in DOCKER_CONTROL_SUBS
    return v in CONTROL_VERBS


def _no_row_remote(rem: str) -> bool:
    """True when every command of remote text ``rem`` is a bare NO_ROW_VERBS word and nothing else runs or is written:
    no substitution, comment, escape, wrapper, assignment or path, and no redirection but to /dev/null or another fd."""
    if re.search(r"[`#\\]|[$<>]\(", rem):
        return False
    lex = shlex.shlex(rem.replace("\n", " ; "), posix=True, punctuation_chars=";&|()<>")
    lex.whitespace_split, lex.commenters = True, ""
    verbs, start = [], True
    try:
        for t in lex:
            if t in (";", "&&", "||", "|"):
                start = True
            elif t in (">", ">>", "&>", ">&"):
                to = lex.get_token() or ""
                if to != "/dev/null" and not (t == ">&" and to.isdigit()):
                    return False
            elif t and set(t) <= set(";&|()<>"):
                return False
            elif start:
                verbs.append(t)
                start = False
    except ValueError:
        return False
    return bool(verbs) and NO_ROW_VERBS.issuperset(verbs)


def _ssh_split(toks: list) -> tuple | None:
    """(host index, remote command tokens) of an ssh argv ``toks`` starting AT ssh; None when an option is not a
    literal (a python `*opts` before the host counts as options)."""
    i = 1
    while i < len(toks):
        t = toks[i]
        if t is ...:   # a python *starred options group
            i += 1
            continue
        if t is None:
            break   # a non-literal: the host (`["ssh", host, cmd]`); a non-literal option makes the command unreadable
        if re.match(r"\$\{?\w*(?:OPT|ARGS)\w*(?:\[@\])?", t, re.I):
            i += 1   # "${SSH_OPTS[@]}": an options group
            continue
        if not t.startswith("-") or t == "-":
            break
        i += 1
        if t != "--" and t[-1] in SSH_ARG_FLAGS and not t.startswith("--"):
            i += 1
        if t == "--":
            break
    if i >= len(toks):
        return None
    return i, toks[i + 1:]


_HOLE = "\0"   # a part of a python string the lint cannot read
_LEAD_ASSIGN = re.compile(r"([A-Za-z_]\w*)\+?=")


def _lead_word(cmd: str) -> str | None:
    """The first command word remote text ``cmd`` runs; None when it is not a literal, "" when there is none, "$()" when
    only a `K=$(..)` runs. Leading `K=value` words, comments and wrappers (sudo, timeout ..) are stepped over, so none of
    them hides the word behind it (t_c0c32993). A `$K` set to a literal in front of it is read. Commands after the first
    are not judged."""
    i, known, ran = 0, {}, False
    while True:
        i = re.compile(r"(?:[\s;&|(]|#[^\n]*)*").match(cmd, i).end()
        m = _LEAD_ASSIGN.match(cmd, i)
        end = _sh_word_end(cmd, m.end() if m else i)
        if m:
            val, i = cmd[m.end():end], end
            if re.search(r"(?:\$\(|`)\s*[$`\0]", val):
                return None   # K=$($CMD) runs $CMD
            ran = ran or "$(" in val or "`" in val
            known[m.group(1)] = not re.search(r"[$`\0]", val)
            continue
        word = cmd[i:end].strip("\"'")
        if not word:
            return "$()" if ran else ""
        w = _sh_wrapper(word)
        if w:
            words = cmd[end:].split()
            n = _sh_skip_wrapper(words, 0, w)
            i = end + re.compile(r"(?:\s*\S+){%d}" % n).match(cmd[end:]).end()
            continue
        var = re.match(r"\$\{?(\w+)\}?", word)
        if var and known.get(var.group(1)):
            word = word[var.end():]
        return None if "$" in word or "`" in word or word.startswith(_HOLE) else word


def _lead_hidden(cmd: str) -> bool:
    return not _lead_word(cmd)


# ---- shell
def _sh_word_end(s: str, i: int) -> int:
    """Offset where the shell word starting at ``i`` ends (quotes, $( .. ) and backticks are part of the word)."""
    q, depth = None, 0
    while i < len(s):
        c = s[i]
        if c == "\\" and q != "'":
            i += 2
            continue
        if q:
            q = None if c == q else q
        elif c in "'\"`":
            q = c
        elif s.startswith("$(", i):
            depth += 1
            i += 1
        elif c == "(" and depth:
            depth += 1
        elif c == ")" and depth:
            depth -= 1
        elif not depth and c in " \t\n;&|()<>":
            break
        i += 1
    return min(i, len(s))


def _sh_cmd_end(s: str, i: int) -> int:
    """Offset where the shell command running from ``i`` ends: an unquoted ; | & ) or newline outside $( .. )."""
    q, depth = None, 0
    while i < len(s):
        c = s[i]
        if q:
            if c == "\\" and q == '"':
                i += 2
                continue
            if c == q:
                q = None
        elif c == "\\":
            i += 2
            continue
        elif c in "'\"":
            q = c
        elif s.startswith("$(", i):
            depth += 1
            i += 2
            continue
        elif c == ")" and depth:
            depth -= 1
        elif c in ";|&)\n" and not depth and not (c == "&" and i and s[i - 1] in "<>"):   # `2>&1` ends nothing
            return i
        i += 1
    return i


_SH_QUOTED = re.compile(r"""'[^']*'|"(?:\\.|[^"\\])*"|\\.""", re.S)
_SH_MASK = {ord(c): 0xE000 + i for i, c in enumerate(";&|()<>")}   # a quoted operator is a word handed to the remote
_SH_UNMASK = {v: k for k, v in _SH_MASK.items()}
_SH_SSH_WORD = re.compile(r"(?:^|(?<=[\s;|&(`\"'{]))(?:\S*/)?ssh(?=\s)")


def _sh_quoted_on(phys: list, i: int, line: str) -> str:
    """``line`` with the physical lines after it (``phys[i:]``) that the quotes of its own ssh commands still hold open:
    `ssh h '` + a script + `'` is one command (t_c0c32993). Unchanged when the file ends first."""
    n, whole = len(line), line
    for ln in ["", *phys[i:]]:
        whole += "\n" + ln if whole is not line or ln else ""
        try:
            for m in _SH_SSH_WORD.finditer(whole, 0, n + 1):
                list(shlex.shlex(whole[m.end():_sh_cmd_end(whole, m.end())], posix=True))
            return whole
        except ValueError:
            continue
    return line


def _sh_ssh_calls(line: str, upto: int | None = None) -> list:
    """[(prefix words, remote command text or None, locally backgrounded)] for every ssh word of one logical shell
    line (that starts before ``upto``); the remote command is None when it is not a literal (empty, stdin, a heredoc,
    "$cmd")."""
    out = []
    for m in _SH_SSH_WORD.finditer(line):
        if upto is not None and m.start() >= upto:
            break
        o = m.start()
        cut = max(line.rfind(c, 0, o) for c in ";|&(`{\n")
        pre = _sh_words(line[cut + 1:o]) or []
        try:
            end = _sh_cmd_end(line, m.end())
            cmd = _SH_QUOTED.sub(lambda q: q[0].translate(_SH_MASK), line[m.end():end])
            lex = shlex.shlex(cmd + (" &" if line[end:end + 1] == "&" and line[end + 1:end + 2] != "&" else ""),
                              posix=True, punctuation_chars=";&|()<>")
            lex.whitespace_split = True
            toks = []
            for t in lex:
                toks.append(t)
        except ValueError:
            out.append((pre, None, False))
            continue
        words, bg, target, unread = ["ssh"], False, False, False
        for t in toks:
            if "<(" in t or ">(" in t or (target and t.endswith("$")):
                unread = True   # `< <(x) pwd`, `> $(x) pwd`: the words after the `)` are not in ``cmd``
                break
            if target:
                target = False
            elif t and set(t) <= set(";&|()<>"):
                if not set(t) & set("<>"):
                    bg = t == "&"
                    break
                target = True   # the words after a local redirection still go to the remote
            else:
                words.append(t.translate(_SH_UNMASK))
        sp = _ssh_split(words)
        if unread or target or sp is None or not sp[1]:
            out.append((pre, None, bg))
            continue
        rem = sp[1]
        bg = bg or _ssh_forks(words[1:sp[0]])   # ssh -f: the client backgrounds itself, no timeout bounds it
        if _lead_hidden(" ".join(rem)):
            out.append((pre, None, bg))
            continue
        out.append((pre, " ".join(rem), bg))
    return out


def _sh_bound_s(pre: list, timeout_vars: set) -> float | None:
    """The `timeout N` (or a $VAR this file sets to timeout) bound among the wrapper words before ssh, or None."""
    i, best = 0, None
    while i < len(pre):
        w = pre[i]
        b = os.path.basename(w.strip("\"'"))
        var = re.fullmatch(r"\"?\$\{?([A-Za-z_]\w*)\}?\"?", w)
        if b in ("timeout", "gtimeout") or (var and var.group(1) in timeout_vars):
            j = _sh_skip_wrapper(pre, i + 1, "timeout") - 1
            s = _secs(pre[j].strip("\"'")) if i < j < len(pre) else None
            if s is not None and s <= BOUND_MAX_S:
                best = s
            i = j + 1
            continue
        if SH_ASSIGN_WORD.match(w) or _sh_wrapper(w):
            i = _sh_skip_wrapper(pre, i + 1, _sh_wrapper(w)) if _sh_wrapper(w) else i + 1
            continue
        return None   # some other command word: ssh is its argument, not wrapped by a bound
    return best


def _sh_site_problems(text: str, sc: str, lines: list, cls: str, kind: str) -> list:
    """{line: why} problems of the shell sites ``lines`` of scope ``sc`` under class ``cls``."""
    tvars = set(re.findall(r"^\s*(?:local\s+|readonly\s+|export\s+)?([A-Za-z_]\w*)=[\"']?(?:\S*/)?g?timeout[\"']?\s*$",
                           text, re.M))
    logical, phys = _sh_scope_text(text).get(sc, []), text.splitlines()
    bad = []
    for x in lines:
        lg = [ln for i, ln, n in logical if i <= x <= i + n]
        if not lg:
            bad.append((x, "site not found in its function"))
            continue
        line = lg[0]
        if kind == "kickstart":
            if cls != "control":
                bad.append((x, "not ssh"))
            continue
        if kind != "ssh":
            bad.append((x, f"{kind} is no control verb"))
            continue
        at, more = next((i, n) for i, ln, n in logical if ln is line)
        calls = _sh_ssh_calls(_sh_quoted_on(phys, at + more, line), len(line))
        if not calls:
            bad.append((x, "no ssh call readable"))
        for pre, rem, bg in calls:
            why = _remote_problem(rem, bg, cls)
            if why is None and cls == "readprobe" and _sh_bound_s(pre, tvars) is None:
                why = f"no timeout <= {BOUND_MAX_S}s wraps the ssh"
            if why:
                bad.append((x, why))
                break
    return bad


def _remote_problem(rem: str | None, bg: bool, cls: str) -> str | None:
    if rem is None:
        return "remote command not visible"
    if bg or DETACH_RE.search(rem) or AT_QUEUE_RE.search(rem):
        return "remote command detaches"
    if cls == "control":
        verbs = _remote_verbs(rem)
        if not verbs:
            return "remote command verb not visible"
        off = [v for v in verbs if not _verb_ok(v)]
        if off:
            return f"verb {off[0]!r} is not a control verb"
    if cls == "no-row" and not _no_row_remote(rem):
        return "a command outside NO_ROW_VERBS"
    return None


# ---- python
# What the lint can SEE of an argv, a remote command or a bound (t_c0c32993). A site is judged on what every path in its
# own file can hand it: a name is every value its scope assigns it, a parameter is that argument at EVERY call of the
# function in this file, a file-local helper is every value it returns. One value it cannot read makes the whole thing
# unreadable, never a guess: no caller in the file, the function passed around as a value, a loop / with / import
# binding, a list changed in place, an environment variable (its default is not its value). `%`, .format and .replace
# are filled in, so a field shows its argument or a hole. Limits (stated, not checked): a call from ANOTHER file is not
# seen, and only the FIRST command word of a remote text has to be a literal (`cat /x; $CMD` passes, as it always did).
_VIEW_DEPTH = 12
_VIEW_ALTS = 256
_STR_KEEP = frozenset(("strip", "lstrip", "rstrip", "encode", "dedent", "quote"))
_PCT_FIELD = re.compile(r"(?P<esc>%%)|%(?:\((?P<key>\w+)\))?[-+ #0]*(?:\*|\d+)?(?:\.(?:\*|\d+))?[a-zA-Z]")
_FMT_FIELD = re.compile(r"(?P<esc>\{\{|\}\})|\{(?P<key>[^{}!:]*)[^{}]*\}")
_LIST_MUTATORS = frozenset(("insert", "remove", "pop", "clear"))


class _PyView:
    """Reads expressions of one parsed file: text (every value, joined with ` ; `), argv tokens, seconds."""

    def __init__(self, tree):
        self.tree, self.up, self.busy = tree, {}, set()
        self.defs, self.uses = defaultdict(list), defaultdict(list)
        for n in ast.walk(tree):
            for ch in ast.iter_child_nodes(n):
                self.up[ch] = n
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.defs[n.name].append(n)
            elif isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load):
                self.uses[n.id].append(n)
            elif isinstance(n, ast.Attribute):
                self.uses[n.attr].append(n)

    def scope(self, n):
        """The innermost def / lambda / module around ``n`` (class bodies are skipped, as Python name lookup does)."""
        n = self.up.get(n)
        while n is not None and not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.Module)):
            n = self.up.get(n)
        return n or self.tree

    def _local(self, call):
        """The one function of this file ``call`` calls (by name, or self.m / cls.m), or None."""
        f = call.func
        method = isinstance(f, ast.Attribute)
        if method and _name(f.value) not in ("self", "cls"):
            return None
        d = [x for x in self.defs.get(_call_name(call)[0], []) if isinstance(self.up.get(x), ast.ClassDef) == method]
        return d[0] if len(d) == 1 else None

    def _calls(self, fn) -> list | None:
        """Every call of ``fn`` in this file; None when it has none, or its name is used as a value."""
        method = isinstance(self.up.get(fn), ast.ClassDef)
        if isinstance(fn, ast.Lambda) or sum(isinstance(self.up.get(x), ast.ClassDef) == method
                                             for x in self.defs.get(fn.name, [])) != 1:
            return None
        out = []
        for u in self.uses.get(fn.name, []):
            if isinstance(u, ast.Attribute) != method:
                continue
            c = self.up.get(u)
            if not isinstance(c, ast.Call) or c.func is not u:
                return None
            out.append(c)
        return out or None

    def arg(self, fn, name: str, call) -> ast.AST | None:
        """The expression ``call`` hands parameter ``name`` of ``fn`` (its default when omitted); None: unreadable."""
        a = fn.args
        pos = [x.arg for x in a.posonlyargs + a.args]
        if isinstance(self.up.get(fn), ast.ClassDef):
            pos = pos[1:]
        for k in call.keywords:
            if k.arg == name:
                return k.value
        if any(k.arg is None for k in call.keywords):
            return None
        if name in pos:
            i = pos.index(name)
            if any(isinstance(x, ast.Starred) for x in call.args[:i + 1]):
                return None
            if i < len(call.args):
                return call.args[i]
        dflt = dict(zip([x.arg for x in a.posonlyargs + a.args][::-1], a.defaults[::-1]))
        dflt.update({x.arg: d for x, d in zip(a.kwonlyargs, a.kw_defaults) if d is not None})
        return dflt.get(name)

    def _assigned(self, sc, name: str) -> list:
        """[(kind, value)] ``sc`` itself gives ``name``, in source order: `=`, `+=`, one side of `a, b = x, y`, and
        .append / .extend (a `+=`)."""
        out = []
        for x in sorted((x for x in _py_own_nodes(sc) if hasattr(x, "lineno")), key=lambda x: x.lineno):
            if isinstance(x, ast.Assign):
                for t in x.targets:
                    if isinstance(t, ast.Name) and t.id == name:
                        out.append(("=", x.value))
                    elif isinstance(t, ast.Tuple) and isinstance(x.value, ast.Tuple) and len(t.elts) == len(x.value.elts):
                        out += [("=", v) for e, v in zip(t.elts, x.value.elts) if isinstance(e, ast.Name) and e.id == name]
            elif isinstance(x, (ast.AnnAssign, ast.AugAssign)):
                if isinstance(x.target, ast.Name) and x.target.id == name and x.value is not None:
                    out.append(("+=" if isinstance(x, ast.AugAssign) else "=", x.value))
            elif isinstance(x, ast.Call) and _call_name(x) in (("append", name), ("extend", name)) and x.args:
                out.append(("+=", ast.List([x.args[0]], ast.Load()) if x.func.attr == "append" else x.args[0]))
        return out

    def _bound_other(self, sc, name: str) -> bool:
        """``name`` is bound in ``sc`` by something _assigned does not read, or changed in place another way."""
        for n in _py_own_nodes(sc):
            if isinstance(n, ast.Name) and n.id == name:
                up = self.up.get(n)
                if isinstance(up, ast.Tuple) and isinstance(self.up.get(up), ast.Assign):
                    v = self.up[up].value
                    up = self.up[up] if isinstance(v, ast.Tuple) and len(v.elts) == len(up.elts) else up
                if isinstance(n.ctx, ast.Store) and not isinstance(up, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                    return True
                if isinstance(up, ast.Attribute) and up.attr in _LIST_MUTATORS and isinstance(self.up.get(up), ast.Call):
                    return True
                if isinstance(up, ast.Subscript) and up.value is n and not isinstance(up.ctx, ast.Load):
                    return True   # argv[2] = .. / del argv[2]
            elif isinstance(n, (ast.Global, ast.Nonlocal)) and name in n.names:
                return True
            elif isinstance(n, ast.alias) and (n.asname or n.name) == name:
                return True
        return False

    def values(self, n) -> list | None:
        """[(kind, expression)] a name can hold: kind "=" or "+=" (source order). None: not readable."""
        sc = self.scope(n)
        while sc is not None:
            out = []
            if not isinstance(sc, ast.Module):
                a = sc.args
                if n.id in [x.arg for x in (a.vararg, a.kwarg) if x]:
                    return None
                if n.id in [x.arg for x in a.posonlyargs + a.args + a.kwonlyargs]:
                    vals = [self.arg(sc, n.id, c) for c in self._calls(sc) or [None] if c is not None]
                    if not vals or None in vals:
                        return None
                    out += [("=", v) for v in vals]
            out += self._assigned(sc, n.id)
            if self._bound_other(sc, n.id):
                return None
            if out:
                return out
            sc = None if isinstance(sc, ast.Module) else self.scope(sc)
        return None

    def _each(self, n, depth: int, read) -> list | None:
        """``read`` of every value ``n`` (a name, `a if c else b`, a file-local call) can hold; None: one is unread."""
        if isinstance(n, ast.IfExp):
            vals = [n.body, n.orelse]
        elif isinstance(n, ast.Name):
            vals = self.values(n)
        elif isinstance(n, ast.Subscript):   # TABLE["key"] of a dict literal: every value it holds
            vals = self.values(n.value) if isinstance(n.value, ast.Name) else None
            vals = vals[0][1].values if vals and len(vals) == 1 and isinstance(vals[0][1], ast.Dict) else None
        else:
            f = self._local(n)
            vals = f and [x.value for x in _py_own_nodes(f) if isinstance(x, ast.Return)]
            vals = None if not vals or None in vals else vals
        if not vals or depth > _VIEW_DEPTH:
            return None
        kinds = [v if isinstance(v, tuple) else ("=", v) for v in vals]
        live = [(k, v) for k, v in kinds if v not in self.busy]   # `argv = [.. for a in argv]`: its other values
        out = []
        for k, v in live:
            self.busy.add(v)
            try:
                got = read(v, depth + 1)
            finally:
                self.busy.discard(v)
            if got is None:
                return None
            out.append((k, got))
        return out or None

    # ---- text
    def text(self, n, depth: int = 0) -> str | None:
        """Every text ``n`` can be, joined with ` ; `; None when it is not readable."""
        got = self.texts(n, depth)
        return " ; ".join(got) if got else None

    def _cat(self, parts: list) -> list | None:
        """Every concatenation of ``parts`` (each a list of texts, or None: unread, one _HOLE)."""
        alts = [""]
        for p in parts:
            p = p or [_HOLE]
            if len(alts) * len(p) > _VIEW_ALTS:
                if any(_lead_word(x) in ("", "$()") for x in alts):
                    return None
                p = [" ; ".join(p)]   # every command word is already decided: what follows only has to be seen
            alts = [x + y for x in alts for y in p]
        return alts

    def texts(self, n, depth: int = 0) -> list | None:
        """Every text a string expression can be, each unknown part a _HOLE; None when no literal text is visible."""
        if isinstance(n, ast.Constant):
            v = n.value.decode("utf-8", "replace") if isinstance(n.value, bytes) else n.value
            return [v] if isinstance(v, str) else None
        if isinstance(n, ast.Attribute):
            return ["python3"] if _name(n) == "sys.executable" or (
                n.attr == "executable" and _name(n.value) == "sys") else None
        if isinstance(n, ast.JoinedStr):
            return self._cat([[v.value] if isinstance(v, ast.Constant) else self.texts(v.value, depth + 1)
                              for v in n.values])
        if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Add):
            a, b = self.texts(n.left, depth + 1), self.texts(n.right, depth + 1)
            return None if a is None and b is None else self._cat([a, b])
        if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Mod):
            named = {k.value: v for k, v in zip(n.right.keys, n.right.values) if isinstance(k, ast.Constant)} \
                if isinstance(n.right, ast.Dict) else {}
            return self._fill(n.left, _PCT_FIELD, n.right.elts if isinstance(n.right, ast.Tuple) else [n.right],
                              named, depth)
        if isinstance(n, (ast.Name, ast.IfExp, ast.Subscript)) or (
                isinstance(n, ast.Call) and self._local(n) is not None):
            got = self._each(n, depth, self.texts)
            if not got:
                return None
            alts = [t for k, ts in got if k == "=" for t in ts] or [_HOLE]
            for k, ts in got:
                if k == "+=" and alts:
                    alts = self._cat([alts, ts])
            return alts
        return self._call_texts(n, depth) if isinstance(n, ast.Call) else None

    def _fill(self, tmpl, field: re.Pattern, args: list, named: dict, depth: int) -> list | None:
        """The texts of `tmpl % args` / `tmpl.format(*args, **named)`: each field is its argument's text, or a _HOLE
        when the argument (or which argument it is) cannot be read."""
        out = []
        for t in self.texts(tmpl, depth + 1) or []:
            if field is _FMT_FIELD and re.search(r"[{}]", field.sub("", t)):
                return None   # a nested spec `{c:{w}}`
            fields = [m for m in field.finditer(t) if m.group("esc") is None]
            seen = not any(isinstance(a, ast.Starred) for a in args) and not (
                field is _PCT_FIELD and (any("*" in m.group() for m in fields)
                                         or not named and len(fields) != len(args)))   # `'%s %s' % pair`
            parts, at, auto = [], 0, 0
            for m in field.finditer(t):
                parts.append([t[at:m.start()]])
                at = m.end()
                if m.group("esc") is not None:
                    parts.append([m.group("esc")[0]])
                    continue
                key = m.group("key") or ""
                if not key:
                    key, auto = str(auto), auto + 1
                a = named.get(key) or (args[int(key)] if key.isdigit() and int(key) < len(args) else None)
                parts.append(self.texts(a, depth + 1) if seen and a is not None else None)
            got = self._cat([*parts, [t[at:]]])
            if got is None or len(out) + len(got) > _VIEW_ALTS:
                return None
            out += got
        return out or None

    def _call_texts(self, n, depth: int) -> list | None:
        nm, _ = _call_name(n)
        if nm == "join" and n.args:
            if _name(n.func.value) == "shlex":
                sep = " "
            else:
                sep = self.text(n.func.value, depth + 1)
            if isinstance(n.args[0], ast.GeneratorExp) and self.texts(n.args[0].elt, depth + 1):
                return self.texts(n.args[0].elt, depth + 1)   # every item is this text
            alts = self.argvs(n.args[0], depth + 1) if sep is not None else None
            if not alts or any(not isinstance(t[0], str) for t in alts if t) or not all(alts):
                return None   # the first word is the command: unseen, nothing is visible
            return [sep.join(x if isinstance(x, str) else _HOLE for x in t) for t in alts]
        if nm == "format" and isinstance(n.func, ast.Attribute):
            if any(k.arg is None for k in n.keywords):
                return None
            return self._fill(n.func.value, _FMT_FIELD, n.args, {k.arg: k.value for k in n.keywords}, depth)
        if nm == "replace" and isinstance(n.func, ast.Attribute):
            if len(n.args) != 2 or n.keywords:
                return None
            base, old = self.texts(n.func.value, depth + 1), self.texts(n.args[0], depth + 1)
            new = self.texts(n.args[1], depth + 1) or [_HOLE]
            if not base or not old or any(_HOLE in o for o in old) or len(base) * len(old) * len(new) > _VIEW_ALTS:
                return None
            return [t.replace(o, w) for t in base for o in old for w in new]
        if nm in _STR_KEEP:
            inner = isinstance(n.func, ast.Attribute) and nm not in ("quote", "dedent")
            if inner and n.args and nm != "encode":
                return None   # strip("..") cuts characters off the command word
            return self.texts(n.func.value if inner else n.args[0], depth + 1) if inner or n.args else None
        return None   # os.environ.get too: its value is the environment's, never only the default

    # ---- argv
    def argvs(self, n, depth: int = 0) -> list | None:
        """Every token list ``n`` can be. A token is str, None (one unknown word) or ... (unknown words)."""
        if depth > _VIEW_DEPTH:
            return None
        if isinstance(n, (ast.List, ast.Tuple)):
            alts = [[]]
            for e in n.elts:
                star = isinstance(e, ast.Starred)
                add = self._star(e.value, depth) if star else [[t] for t in self.texts(e, depth + 1) or [None]]
                alts = [x + y for x in alts for y in add]
                if len(alts) > _VIEW_ALTS:
                    return None
            return alts
        if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Add):
            if self.text(n, depth + 1) is not None:
                return None   # a string, not an argv
            alts = [x + y for x in self._star(n.left, depth) for y in self._star(n.right, depth)]
            return alts if len(alts) <= _VIEW_ALTS else None
        if isinstance(n, ast.GeneratorExp) and len(n.generators) == 1 and not n.generators[0].ifs:
            e = n.elt.args[0] if isinstance(n.elt, ast.Call) and _call_name(n.elt)[0] in ("quote", "str") \
                and n.elt.args else n.elt
            same = isinstance(e, ast.Name) and isinstance(n.generators[0].target, ast.Name) \
                and e.id == n.generators[0].target.id
            return self.argvs(n.generators[0].iter, depth + 1) if same else None
        if isinstance(n, ast.Call) and _call_name(n)[0] == "ssh_cmd" and self._local(n) is None:
            return self._ssh_cmd(n, depth)
        if isinstance(n, (ast.Name, ast.IfExp)) or (isinstance(n, ast.Call) and self._local(n) is not None):
            got = self._each(n, depth, self.argvs)
            if not got:
                return None
            alts = [t for k, ts in got if k == "=" for t in ts]
            for k, ts in got:   # `argv += [..]` may or may not have run
                if k == "+=":
                    alts = [x + y for x in alts for y in ts] if len(alts) * len(ts) <= _VIEW_ALTS else None
                if alts is None:
                    return None
            return alts or None
        return None

    def _star(self, v, depth: int) -> list:
        """The token lists of `*v` (or one side of a list `+`); an unread one is [...]. `*shlex.split(host["ssh"])` is
        the ssh target with its options, so it is ONE unknown word: the host. A `*SSH` base it cannot open (another
        module's) is the ssh word and its options."""
        got = self.argvs(v, depth + 1)
        if got:
            return got
        if isinstance(v, ast.Call) and _call_name(v)[0] == "split":
            return [[None]]
        nm = v.id if isinstance(v, ast.Name) else v.attr if isinstance(v, ast.Attribute) else \
            _call_name(v)[0] if isinstance(v, ast.Call) else ""
        return [["ssh", ...]] if re.fullmatch(r"_?ssh(?:_cmd|_argv)?", nm, re.I) else [[...]]  # process-helper: ok -- a pattern this lint reads, never run

    def _ssh_cmd(self, n, depth: int) -> list:
        """ssh_run.ssh_cmd(dest, command=None, *, connect_timeout, opts=()) as tokens."""
        kw = {k.arg: k.value for k in n.keywords}
        cmd = n.args[1] if len(n.args) > 1 else kw.get("command")
        opts = self.argvs(kw["opts"], depth + 1) or [[...]] if "opts" in kw else [[]]
        return [["ssh", *o, None, *([] if cmd is None else [t])] for o in opts
                for t in ([None] if cmd is None else self.texts(cmd, depth + 1) or [None])]  # process-helper: ok -- a pattern this lint reads, never run

    # ---- seconds
    def secs(self, n, env: dict | None = None, depth: int = 0) -> float | None:
        """The most seconds ``n`` can be, or None. ``env``: {parameter: seconds} of one call being read."""
        if depth > _VIEW_DEPTH or n is None:
            return None
        if isinstance(n, ast.Constant):
            ok = isinstance(n.value, (int, float)) and not isinstance(n.value, bool)
            return float(n.value) if ok else None
        if isinstance(n, ast.Name):
            if env is not None and n.id in env:
                return env[n.id]
            got = self._each(n, depth, lambda v, d: self.secs(v, env, d))
            return max(s for _, s in got) if got and all(k == "=" for k, _ in got) else None
        if isinstance(n, ast.IfExp):
            a, b = self.secs(n.body, env, depth + 1), self.secs(n.orelse, env, depth + 1)
            return None if a is None or b is None else max(a, b)
        if isinstance(n, ast.BinOp) and isinstance(n.op, (ast.Mult, ast.Add)):
            a, b = self.secs(n.left, env, depth + 1), self.secs(n.right, env, depth + 1)
            return None if a is None or b is None else a * b if isinstance(n.op, ast.Mult) else a + b
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in ("min", "max") and len(n.args) > 1:
            vals = [self.secs(x, env, depth + 1) for x in n.args]
            seen = [v for v in vals if v is not None]
            if n.func.id == "min":
                return min(seen) if seen else None   # min(300, <unread>) is at most 300
            return max(seen) if len(seen) == len(vals) else None
        return None

    def bound(self, call, env: dict | None = None, depth: int = 0) -> float | None:
        """The bound of a call that runs an argv: its own timeout=, or the one the file-local helper it calls puts on
        its subprocess (read with the arguments of THIS call)."""
        for k in call.keywords:
            if k.arg == "timeout" and self._local(call) is None:
                return self.secs(k.value, env)
        f = self._local(call)
        if f is None or depth > 3:
            return None
        names = [x.arg for x in f.args.posonlyargs + f.args.args + f.args.kwonlyargs]
        sub = {x: self.secs(self.arg(f, x, call), env) for x in names}
        runs = [n for n in _py_own_nodes(f) if isinstance(n, ast.Call) and (
            _call_name(n)[0] in SUBP_ATTR | {"communicate"} or any(k.arg == "timeout" for k in n.keywords))]
        vals = [self.bound(n, sub, depth + 1) for n in runs]
        if "communicate" in {_call_name(n)[0] for n in runs}:   # Popen(..) then communicate(timeout=)
            vals = [v for n, v in zip(runs, vals) if _call_name(n)[0] != "Popen"]
        return max(vals) if vals and None not in vals else None

    def ssh_calls(self, st) -> list:
        """[(call, tokens from ssh on)] of every ssh argv a call inside statement ``st`` is handed."""
        out = []
        for c in (c for c in ast.walk(st) if isinstance(c, ast.Call)):
            if _call_name(c)[0] == "ssh_cmd":
                continue
            for a in [*c.args, *(k.value for k in c.keywords if k.arg in ("args", "argv", "cmd"))]:
                if isinstance(a, ast.Starred) or not isinstance(a, (ast.List, ast.Tuple, ast.BinOp, ast.Name, ast.Call,
                                                                    ast.IfExp)):
                    continue
                for t in self.argvs(a) or []:
                    at = next((i for i, x in enumerate(t) if x in ("ssh", "/usr/bin/ssh")), None)  # process-helper: ok -- a pattern this lint reads, never run
                    if at is None and len(t) > 2 and t[0] in (None, ...) and isinstance(t[1], str) and t[1][:1] == "-":
                        at = 0   # `[ssh_bin(), "-o", ..]`: the program is a name; the site rule already called it ssh
                    if at is not None:
                        out.append((c, ["ssh"] + t[at + 1:]))  # process-helper: ok -- a pattern this lint reads, never run
                    elif t and not isinstance(t[0], str) and c.args and a is c.args[0]:
                        out.append((c, ["ssh"]))  # process-helper: ok -- never run; one value of the argv starts with an unread program: unread
        return out


def _py_remote(toks: list) -> tuple:
    """(remote command text or None, ssh backgrounds itself) of the argv ``toks``."""
    sp = _ssh_split(toks)
    if sp is not None and not sp[1] and isinstance(toks[-1], str) and " " in toks[-1].strip():
        sp = (sp[0], toks[-1:])   # the options of an imported `SSH` base hold the host: a host has no blank in it
    if sp is None or not sp[1]:
        return None, False
    cmd = " ".join(t if isinstance(t, str) else _HOLE for t in sp[1])
    return None if _lead_hidden(cmd) else cmd.replace(_HOLE, "{}"), _ssh_forks(toks[1:sp[0]])


def _py_popen_bound(view: _PyView, st) -> float | None:
    """The communicate(timeout=) bound of a Popen statement's own function."""
    if not any(isinstance(n, ast.Call) and _call_name(n)[0] == "Popen" for n in ast.walk(st)):
        return None
    sc = view.scope(st)
    bs = [view.secs(k.value) for n in _py_own_nodes(sc) if isinstance(n, ast.Call)
          and _call_name(n)[0] == "communicate" for k in n.keywords if k.arg == "timeout"]
    return max(bs) if bs and None not in bs else None


def _py_stmt_problem(view: _PyView, st, cls: str) -> str | None:
    """Why the ssh of statement ``st`` does not show class ``cls``, or None."""
    calls = view.ssh_calls(st)
    if not calls:
        return "remote command not visible"
    for call, toks in calls:
        why = _remote_problem(*_py_remote(toks), cls)
        if why is None and cls == "readprobe":
            b = view.bound(call)
            b = _py_popen_bound(view, st) if b is None else b
            if b is None or b > BOUND_MAX_S:
                why = f"no timeout <= {BOUND_MAX_S}s on the call"
        if why:
            return why
    return None


def _py_site_problems(text: str, lines: list, cls: str, kind: str) -> list:
    if kind == "kickstart":
        return [(x, "not ssh") for x in lines if cls != "control"]
    if kind != "ssh":
        return [(x, f"{kind} is no control verb") for x in lines]
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return [(x, "file does not parse") for x in lines]
    view = _PyView(tree)
    stmts = [n for n in ast.walk(tree) if isinstance(n, ast.stmt) and not isinstance(n, _DEFS)]
    bad = []
    for x in lines:
        cover = [n for n in stmts if n.lineno <= x <= (n.end_lineno or n.lineno)]
        why = "site not found" if not cover else _py_stmt_problem(
            view, min(cover, key=lambda n: (n.end_lineno or n.lineno) - n.lineno), cls)
        if why:
            bad.append((x, why))
    return bad


def site_problems(p: str, text: str, sc: str, lines: list, cls: str, kind: str) -> list:
    """[(line, why)] for the sites of a readprobe / control row that do not show their class (see above)."""
    if is_python(p, text):
        return _py_site_problems(text, lines, cls, kind)
    return _sh_site_problems(text, sc, lines, cls, kind)


def no_row_sites(root: Path, sites: list) -> set:
    """The ungated ssh sites (of collect_sites) that need no row: every ssh there runs only NO_ROW_VERBS."""
    at = defaultdict(set)
    for p, sc, k, ln, g in sites:
        if k == "ssh" and not g:
            at[(p, sc)].add(ln)
    out, texts = set(), {}
    for (p, sc), lines in at.items():
        if p not in texts:
            texts[p] = (root / p).read_text(encoding="utf-8", errors="replace")
        bad = {x for x, _ in site_problems(p, texts[p], sc, sorted(lines), "no-row", "ssh")}
        out |= {(p, sc, "ssh", ln, False) for ln in lines - bad}
    return out


def _readprobe_check(head: str, p: str, sc: str, k: str, text: str, kinds: set, lines: list) -> list[str]:
    if k != "ssh":
        return [f"{head}: a readprobe row is kind ssh only"]
    out = []
    other = sorted(kinds - {"ssh"})
    if other:
        out.append(f"{head}: {sc} also holds {', '.join(other)}: a read probe holds no other spawn kind")
    bad = site_problems(p, text, sc, lines, "readprobe", k)
    if bad:
        out.append(f"{p}:{','.join(str(x) for x, _ in bad[:5])}: {sc} ssh: class readprobe not shown at the site "
                   f"({bad[0][1]}): needs a timeout <= {BOUND_MAX_S}s on the whole call and a visible remote command "
                   f"that does not detach, else a dated row")
    return out


def _py_host_picks(text: str, sc: str) -> list[str]:
    try:
        nodes = _py_scope_nodes(ast.parse(text)).get(sc, [])
    except (SyntaxError, ValueError):
        return []
    picks = []
    for n in (n for nd in nodes for n in _py_own_nodes(nd) if isinstance(n, ast.Call)):
        nm, rv = _call_name(n)
        if nm in HOST_PICK_NAMES or re.search(r"alloc|placement", f"{rv}.{nm}") or any(
                kw.arg == "candidates" for kw in n.keywords):
            picks.append(f"{rv + '.' if rv else ''}{nm}")
    return picks


def _control_check(head: str, p: str, sc: str, k: str, text: str, kinds: set, lines: list) -> list[str]:
    if k not in CONTROL_KINDS:
        return [f"{head}: a control row is kind {', '.join(sorted(CONTROL_KINDS))} only"]
    out = []
    never = sorted(kinds & CONTROL_NEVER)
    if never:
        out.append(f"{head}: {sc} also holds {', '.join(never)}: a control action places no work")
    picks = _host_picks(p, sc, text)
    if picks:
        out.append(f"{head}: {sc} picks its host ({', '.join(sorted(set(picks))[:3])}): a control action names its "
                   f"target; pool placement goes through alloc_client")
    bad = site_problems(p, text, sc, lines, "control", k)
    if bad:
        out.append(f"{p}:{','.join(str(x) for x, _ in bad[:5])}: {sc} {k}: class control not shown at the site "
                   f"({bad[0][1]}): needs a visible remote command whose every verb is a control verb "
                   f"({', '.join(sorted(CONTROL_VERBS))}), else a dated row")
    return out


def _own_allocator_check(head: str, p: str, text: str) -> list[str]:
    mods = set()
    if is_python(p, text):
        try:
            for n in ast.walk(ast.parse(text)):
                if isinstance(n, ast.Import):
                    mods |= {a.name.split(".")[0] for a in n.names}
                elif isinstance(n, ast.ImportFrom) and n.module:
                    mods.add(n.module.split(".")[0])
        except (SyntaxError, ValueError):
            pass
    if mods & set(OWN_ALLOCATORS):
        return []
    return [f"{head}: the file imports none of {', '.join(sorted(OWN_ALLOCATORS))}: an own-allocator row names a "
            f"spawn its allocator gates"]


def _host_picks(p: str, sc: str, text: str) -> list[str]:
    if is_python(p, text):
        return _py_host_picks(text, sc)
    return [m.group() for _, ln, _ in _sh_scope_text(text).get(sc, []) if not ln.lstrip().startswith("#")
            for m in SH_HOST_PICK.finditer(ln)]


def _safety_drill_check(root: Path, head: str, p: str, sc: str, k: str, text: str) -> list[str]:
    if k not in SAFETY_DRILL_KINDS:
        return [f"{head}: a safety-drill row is kind {', '.join(sorted(SAFETY_DRILL_KINDS))} only"]
    out = []
    try:
        reg = (root / DRILL_REGISTRY).read_text(encoding="utf-8", errors="replace")
    except OSError:
        reg = ""
    name = os.path.basename(p)

    def listed(stem):
        return re.search(r"(?<![\w-])" + re.escape(stem) + r"(?![\w-])", reg) is not None
    d = root / os.path.dirname(p)
    hop = listed(Path(name).stem) or any(
        sib.name != name and sib.suffix in (".py", ".sh") and listed(sib.stem)
        and name in sib.read_text(encoding="utf-8", errors="replace") for sib in (d.iterdir() if d.is_dir() else []))
    if not hop:
        out.append(f"{head}: {name} is not a registered drill ({DRILL_REGISTRY} names neither it nor a drill that "
                   f"runs it)")
    picks = _host_picks(p, sc, text)
    if picks:
        out.append(f"{head}: {sc} picks its host ({', '.join(sorted(set(picks))[:3])}): a drill names its host")
    return out


def _fixed_host_check(head: str, p: str, sc: str, k: str, text: str, kinds: set, reason: str, same: int) -> list[str]:
    if k not in FIXED_HOST_KINDS:
        return [f"{head}: a fixed-host row is kind {', '.join(sorted(FIXED_HOST_KINDS))} only"]
    out = []
    never = sorted(kinds & CONTROL_NEVER)
    if never:
        out.append(f"{head}: {sc} also holds {', '.join(never)}: that places work, go through alloc_client")
    picks = _host_picks(p, sc, text)
    if picks:
        out.append(f"{head}: {sc} picks its host ({', '.join(sorted(set(picks))[:3])}): a fixed-host call has no host "
                   f"to pick; pool placement goes through alloc_client")
    if len(reason) < FIXED_HOST_REASON_MIN or same > 1:
        out.append(f"{head}: the reason must say what runs and why only that machine can run it, in "
                   f">= {FIXED_HOST_REASON_MIN} characters no other fixed-host row repeats")
    return out


def _code_lines(p: Path) -> str:
    """The file without its comment lines ('' when it cannot be read)."""
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))


YAML_KEY = re.compile(r"""(["']?)([\w./-]+)\1\s*:(?:\s+(.*))?$""")


def _run_steps(p: Path) -> str:
    """The shell text of the `run:` steps of a workflow (jobs.<id>.steps) or an action (runs.steps), without `${{ }}`
    expressions. A `run:` key anywhere else (env, with, defaults) is no step. A folded or plain value is one line."""
    out: list = []
    at: list = []   # the open keys, outermost first: (column, key); a list item is the key "-"
    text = None     # (column of the key, its lines or None when it is no step, folded) while a value is being read
    for ln in re.sub(r"\$\{\{.*?\}\}", "x", _code_lines(p)).splitlines() + ["end:"]:
        col, rest = len(ln) - len(ln.lstrip()), ln.strip()
        if text and (not rest or col > text[0]):
            if text[1] is not None:
                text[1].append(rest if text[2] else ln)
            continue
        if text and text[1]:
            out.append((" " if text[2] else "\n").join(text[1]))
        text = None
        while re.match(r"-(?:\s|$)", rest):
            at = [k for k in at if k[0] < col or (k[0] == col and k[1] != "-")] + [(col, "-")]
            col, rest = col + len(rest) - len(rest[1:].lstrip()), rest[1:].lstrip()
        m = YAML_KEY.match(rest)
        if not m:
            continue
        at = [k for k in at if k[0] < col] + [(col, m.group(2))]
        keys, v = [k for _, k in at], m.group(3) or ""
        step = keys[-3:] == ["steps", "-", "run"] and (keys[0] == "jobs" and len(keys) == 5 or keys[0] == "runs" and len(keys) == 4)
        if re.match(r"[|>][-+\d]*\s*(?:#.*)?$", v):
            text = (col, [] if step else None, v[0] == ">")
        elif v and v[0] not in "#&!":
            v = v[1:v.rfind(v[0])] if v[0] in "\"'" else re.sub(r"\s#.*", "", v)
            text = (col, [v] if step else None, True)
    return "\n".join(out)


def _sh_runs(text: str, p: str) -> bool:
    """A command of shell ``text`` is script ``p``, or an interpreter whose script is ``p`` (comments, heredoc bodies and
    the arguments of another command do not count, nor does a syntax check, `bash -n`)."""
    bodies: dict = {}
    lines = list(_sh_logical_lines(text, bodies))
    fed = {i for body in bodies.values() for i, _ in body}
    for cmd in (c for i, ln, _ in lines if i not in fed
                for t in (ln, *(m.group(1) or m.group(2) or "" for m in _sh_unquoted_subst(ln))) for c in _sh_commands(t)):
        words = [w.strip("\"'").removeprefix("./") for w in _sh_words(cmd) or []]
        words = words[_sh_lead_at(words):]
        if words and re.fullmatch(r"bash|sh|python3?|source|\.", os.path.basename(words[0]) or words[0]):
            words = list(itertools.dropwhile(lambda w: re.fullmatch(r"-[^\Wcnmo]+", w), words[1:]))
        if words[:1] == [p]:
            return True
    return False


def _ci_runs(root: Path, p: str, seen: frozenset = frozenset()) -> bool:
    """A step of a workflow or action runs script ``p`` (_sh_runs), or runs a script of the same directory that names it."""
    gh = root / ".github"
    if any(_sh_runs(_run_steps(y), p) for d in ("workflows", "actions") for y in sorted((gh / d).rglob("*.y*ml"))):
        return True
    name, here = os.path.basename(p), os.path.dirname(p)
    named = re.compile(r"(?<![\w.-])" + re.escape(name) + r"(?![\w-])")
    seen = seen | {name}
    return any(sib.suffix in (".py", ".sh") and sib.name not in seen and named.search(_code_lines(sib))
               and _ci_runs(root, f"{here}/{sib.name}", seen) for sib in sorted((root / here).iterdir()))


def _docker_away(p: str, text: str) -> bool:
    """The file points docker at another daemon: DOCKER_HOST / DOCKER_CONTEXT, `docker context`, or a global option."""
    argvs = [["docker", *(m.group(1).replace('"', "").replace("'", "") for m in _words_from(text, d.end()))]
             for d in DOCKER_WORD.finditer(text)]
    if is_python(p, text):
        argvs += [h for n in ast.walk(ast.parse(text)) if isinstance(n, (ast.List, ast.Tuple)) for h in [_argv_head(n)]
                  if h and isinstance(h[0], str) and os.path.basename(h[0]) == "docker"]
    return bool(DOCKER_ENV.search(text)) or any(away or a[i:i + 1] == ["context"] for a in argvs for i, away in [_docker_globals(a)])


def _words_from(text: str, at: int, most: int = 24):
    """The next argument words of ``text`` from offset ``at`` (matches of ARG_WORD)."""
    while most and (m := ARG_WORD.match(text, at)):
        yield m
        at, most = m.end(), most - 1


def _docker_carried(p: str, sc: str, text: str) -> str:
    """What may carry the docker run of scope ``sc`` to another machine, '' when docker is the command itself. Python: any
    ssh the file names. Shell: the command word in front of docker, or the heredoc its line sits in."""
    if is_python(p, text):
        tree = ast.parse(text)
        docs = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Expr)}
        for n in ast.walk(tree):
            nm = {ast.Name: "id", ast.Attribute: "attr", ast.alias: "name", ast.Constant: "value"}.get(type(n))
            if nm and id(n) not in docs and SSH_NAMED.search(str(getattr(n, nm))):
                return f"line {getattr(n, 'lineno', 0)} names ssh"
        return ""
    bodies: dict = {}
    list(_sh_logical_lines(text, bodies))
    fed = {i for body in bodies.values() for i, _ in body} - _sh_printed_lines(text)
    ctx = _sh_ctx(text)
    for i, ln, _ in _sh_scope_text(text).get(sc, []):
        if ln.lstrip().startswith("#"):
            continue
        subs = list(_sh_unquoted_subst(ln))
        outer = ln
        for m in subs:
            outer = outer[:m.start()] + _sh_blank(m) + outer[m.end():]
        for cmd in (c for t in (outer, *(m.group(1) or m.group(2) or "" for m in subs)) for c in _sh_commands(t)):
            for o in [] if SH_NOISE.match(cmd) else _sh_spawn_offsets(cmd, "docker-run", ctx):
                words = _sh_words(cmd[:o])   # None: docker sits inside a quoted string
                lead = "a quoted string" if words is None else _sh_lead_word([*words, "docker"])
                if i in fed or lead != "docker":
                    return f"line {i}: in " + ("a heredoc body" if i in fed else lead)
    return ""


def _ci_job_check(root: Path, head: str, p: str, sc: str, k: str, text: str, kinds: set) -> list[str]:
    if k != "docker-run":
        return [f"{head}: a ci-job row is kind docker-run only"]
    out = []
    if kinds - {"docker-run"}:
        out.append(f"{head}: {sc} also holds {', '.join(sorted(kinds - {'docker-run'}))}: that leaves the CI job")
    picks = _host_picks(p, sc, text)
    if picks or _docker_away(p, text):
        out.append(f"{head}: {p} chooses where docker runs ({(picks or ['DOCKER_HOST / --host'])[0]}): a ci-job container "
                   f"runs on the job's own runner")
    carried = _docker_carried(p, sc, text)
    if carried:
        out.append(f"{head}: docker is not the command itself ({carried}): what runs it may be another machine")
    if not _ci_runs(root, p):
        out.append(f"{head}: no workflow or action under .github/ runs {p} (nor a script beside it that names it)")
    return out


def class_findings(root: Path, rows: list, sites: list) -> list[str]:
    """Findings for classed rows that fail their class check (ROW_CLASSES)."""
    out = []
    kinds = defaultdict(set)
    site_lines = defaultdict(set)
    for p, sc, k, ln, g in sites:
        kinds[(p, sc)].add(k)
        if not g:
            site_lines[(p, sc, k)].add(ln)
    texts: dict = {}
    said = Counter(" ".join(str(r["reason"]).split()) for r in rows if r.get("class") == "fixed-host")
    for r in (r for r in rows if r.get("class") is not None):
        cls, p, sc, k = r["class"], r["path"], r["scope"], r["kind"]
        if p not in texts:
            try:
                texts[p] = (root / p).read_text(encoding="utf-8", errors="replace")
            except OSError:
                texts[p] = None
        if texts[p] is None:
            continue   # the stale check names a row whose file is gone
        head = f"{p}: {sc} {k}: class {cls}"
        if cls == "readprobe":
            out += _readprobe_check(head, p, sc, k, texts[p], kinds[(p, sc)], sorted(site_lines[(p, sc, k)]))
        elif cls == "control":
            out += _control_check(head, p, sc, k, texts[p], kinds[(p, sc)], sorted(site_lines[(p, sc, k)]))
        elif cls == "safety-drill":
            out += _safety_drill_check(root, head, p, sc, k, texts[p])
        elif cls == "ci-job":
            out += _ci_job_check(root, head, p, sc, k, texts[p], kinds[(p, sc)])
        elif cls == "fixed-host":
            why = " ".join(str(r["reason"]).split())
            out += _fixed_host_check(head, p, sc, k, texts[p], kinds[(p, sc)], why, said[why])
        else:
            out += _own_allocator_check(head, p, texts[p])
    return out


def _row_keys(rows: list) -> list:
    return [(r.get("path"), r.get("scope"), r.get("kind")) for r in rows if isinstance(r, dict)]


def _allowlist_at(root: Path, ref: str, rel: str = ALLOWLIST) -> list:
    """The allowlist rows at a git ref of root. OSError/ValueError on a ref git cannot read, and on a ``rel`` that ref
    does not hold as a regular file (Prism 04d87dca150c: an absent/symlinked/unreadable historical read is blind,
    never an empty list). ``rel``: the SELECTED allowlist's repo-relative REAL path (check_allowlist resolves it), so
    base and main are read under the same policy file as this tree (Prism 446d49e90065)."""
    p = subprocess.run(["git", "-C", str(root), "cat-file", "-e", f"{ref}^{{commit}}"], capture_output=True,
                       timeout=60)
    if p.returncode != 0:
        raise ValueError(f"ref {ref!r} is not a commit in {root}")
    p = subprocess.run(["git", "-C", str(root), "ls-tree", ref, "--", rel], capture_output=True, timeout=60)
    mode = p.stdout.split(b" ", 1)[0] if p.returncode == 0 else b""
    if mode not in (b"100644", b"100755"):
        raise ValueError(f"{ref}:{rel} is not a regular file at that ref (ls-tree mode {mode.decode() or 'absent'}); "
                         f"cannot grade the allowlist against it")
    p = subprocess.run(["git", "-C", str(root), "show", f"{ref}:{rel}"], capture_output=True, timeout=60)
    if p.returncode != 0:
        raise ValueError(f"git show {ref}:{rel} failed: {p.stderr.decode(errors='replace').strip()}")
    rows = json.loads(p.stdout.decode("utf-8")).get("sites")
    if not isinstance(rows, list):
        raise ValueError(f"{ref}:{rel} has no 'sites' list")
    return rows


def check_allowlist(root: Path, allowlist: Path, base: str, main_ref: str) -> list[str]:
    """t_262713ff: rows this tree adds (vs base) that main already carries, and keys twice in this tree's file. When
    main is an ancestor of HEAD (the PR already contains main) a row main has is main's own, not a second copy.
    Base, main and this tree all read the SELECTED --allowlist path (Prism 446d49e90065), resolved to its REAL path
    relative to the repo (Prism 04d87dca150c: `git show` does not follow a committed symlink); one whose real path is
    outside the repo has no base/main revision: ValueError (blind, rc 2), never a comparison against the default file."""
    real_root = Path(os.path.realpath(root))
    real = Path(os.path.realpath(allowlist))
    try:
        rel = real.relative_to(real_root).as_posix()
    except ValueError:
        raise ValueError(f"--allowlist {allowlist} resolves to {real}, outside {real_root}: base and main cannot "
                         f"supply it") from None
    mine = _row_keys(load_allowlist(real))
    out = [f"{rel}: duplicate row {k} ({n}x in this tree)" for k, n in sorted(Counter(mine).items()) if n > 1]
    before = set(_row_keys(_allowlist_at(root, base, rel)))
    on_main = Counter(_row_keys(_allowlist_at(root, main_ref, rel)))
    if subprocess.run(["git", "-C", str(root), "merge-base", "--is-ancestor", main_ref, "HEAD"],
                      capture_output=True, timeout=60).returncode == 0:
        return out
    for k in sorted(set(mine) - before):
        if on_main[k]:
            out.append(f"{rel}: row {'::'.join(map(str, k))} is ADDED by this change but main ({main_ref[:12]}) "
                       f"already has it: another PR fixed the same red first. Drop the row (rebase on main), or close "
                       f"this PR as a duplicate")
    return out


def trigger_findings(root: Path) -> list[str]:
    """The CI trigger and the autocommit gate must cover the scan surface (else a change the lint would flag never
    runs it). Checked only when the files exist (fixture trees have neither)."""
    out = []
    s = root / ".github/ci/suites.json"
    if s.exists():
        doc = json.loads(s.read_text(encoding="utf-8"))
        paths = (doc.get("suites") or doc).get("lf_spawn_site_lint", {}).get("paths", [])
        miss = [g for g in TRIGGER_GLOBS if g not in paths]
        if miss:
            out.append(f".github/ci/suites.json: lf_spawn_site_lint paths miss {miss} (the scan surface)")
    m = root / "scripts/lib/main-gate-set.json"
    if m.exists():
        g = next((g for g in json.loads(m.read_text(encoding="utf-8")).get("gates", [])
                  if g.get("id") == "spawn-site-lint#2"), None)
        miss = [x for x in TRIGGER_GLOBS if g is None or x not in g.get("paths", [])]
        if miss:
            out.append(f"scripts/lib/main-gate-set.json: spawn-site-lint#2 paths miss {miss} (the scan surface)")
    return out


def _oneshot_ok(markers: dict) -> tuple[set, list[str]]:
    """(files whose marker is honored, findings for markers that are not)."""
    ok, out = set(), []
    for f, (why, sched) in sorted(markers.items()):
        if len(why.replace(" ", "")) < ONESHOT_MIN_REASON:
            out.append(f"{f}: spawn-site-oneshot marker needs a reason (>= {ONESHOT_MIN_REASON} chars): say why "
                       f"this is a hand-run one-shot")
        elif sched is not None:
            out.append(f"{f}: spawn-site-oneshot marker on a scheduled script (# SCHEDULE: {sched}): a scheduled "
                       f"job is not a one-shot; gate its spawns via alloc_client")
        else:
            ok.add(f)
    return ok, out


_PINNED_BODY_RE = re.compile(r"\$\(<\s*([^)\s]+)\s*\)")


def _sha_pinned_step_bodies(root: Path) -> set:
    """t_667c1690: files a workflow reads with `$(<path)` and checks against a sha256 pin on the same line. Their
    bytes cannot change without re-pinning every job, so a oneshot marker the command-position rule left with no
    ssh site is tolerated there instead of reported stale (the marker still documents the git transport)."""
    out = set()
    for wf in sorted((root / ".github" / "workflows").glob("*.y*ml")):
        try:
            text = wf.read_text(errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            if "sha256sum" in line:
                out.update(m.group(1) for m in _PINNED_BODY_RE.finditer(line))
    return out


def _readprobe_ok(probes: dict, sites: list) -> tuple[set, list[str]]:
    """({(path, function)} whose ssh sites are exempt, findings for read-probe markers that are not honored)."""
    ok, out = set(), []
    ssh_scopes = {(p, s) for p, s, k, _, _ in sites if k == "ssh"}
    for f, (marks, sched, defs) in sorted(probes.items()):
        for fn, why in marks:
            if defs[fn] > 1:
                out.append(f"{f}: spawn-site-readprobe marker names {fn}, defined {defs[fn]} times in this file: the "
                           f"exemption is keyed by name, so rename until it names ONE function")
            elif len(why.replace(" ", "")) < ONESHOT_MIN_REASON:
                out.append(f"{f}: spawn-site-readprobe marker needs `<function> <reason>` (reason >= "
                           f"{ONESHOT_MIN_REASON} chars): say why this ssh is a fixed read-only probe")
            elif sched is None:
                out.append(f"{f}: spawn-site-readprobe marker on an unscheduled script: a hand-run script uses "
                           f"spawn-site-oneshot")
            elif (f, fn) not in ssh_scopes:
                out.append(f"{f}: spawn-site-readprobe marker is stale ({fn} has no ssh site): delete the marker")
            else:
                ok.add((f, fn))
    return ok, out


def lint(root: Path, allowlist: Path, today: dt.date, only: set | None = None) -> list[str]:
    """only (t_6ba9f9f3): parse spawn sites in these paths alone (pr_scan_set) and drop every finding owned by a
    scanned file or row path outside them; a finding with any other owner (a policy file, no path) is kept."""
    markers: dict = {}
    live, every, single_findings = load_singletons(root, today)
    probes: dict = {}
    read, sites = collect_sites(root, markers=markers, singletons=(live, every), findings=single_findings, only=only,
                                probes=probes)
    if read == 0:
        return [f"lint-spawn-site: scanned 0 files under {root}: a lint that scans nothing is red (S6)"]
    rows = load_allowlist(allowlist)
    oneshot, marker_findings = _oneshot_ok(markers)
    has_ssh = {p for p, _, k, _, _ in sites if k == "ssh"}
    marker_findings += [f"{f}: spawn-site-oneshot marker is stale (no ssh site left): delete the marker"
                        for f in sorted(oneshot - has_ssh - _sha_pinned_step_bodies(root))]
    sites = [x for x in sites if not (x[2] == "ssh" and x[0] in oneshot)]
    readprobe, probe_findings = _readprobe_ok(probes, sites)
    marker_findings += probe_findings
    sites = [x for x in sites if not (x[2] == "ssh" and (x[0], x[1]) in readprobe)]
    no_row = no_row_sites(root, sites)
    sites = [x for x in sites if x not in no_row and x[:3] not in ALLOWED_SITES]
    # Prism 64813682c743: findings about the allowlist name the SELECTED file (repo-relative), never the constant
    # default: the owner split attributes a duplicate-row finding to its path, and --allowlist may pick another file.
    try:
        allow_name = Path(os.path.abspath(allowlist)).relative_to(Path(os.path.abspath(root))).as_posix()
    except ValueError:
        allow_name = ALLOWLIST
    ungated = Counter((p, s, k) for p, s, k, _, g in sites if not g)
    lines = defaultdict(list)
    for p, s, k, ln, g in sites:
        if not g:
            lines[(p, s, k)].append(ln)
    allowed = {}
    findings = trigger_findings(root) + marker_findings + single_findings
    if os.path.realpath(allowlist) == os.path.realpath(DEFAULT_ROOT / ALLOWLIST):   # this checkout's own file only
        findings += allowlist_format_findings(allowlist, allow_name)
    for r in rows:
        key = (r["path"], r["scope"], r["kind"])
        if key in allowed:
            findings.append(f"{allow_name}: duplicate row {key}")
        allowed[key] = r
        if "expires" in r and dt.date.fromisoformat(r["expires"]) < today:
            findings.append(f"{r['path']}: {r['scope']} {r['kind']}: allowlist row EXPIRED {r['expires']} "
                            f"(route it through alloc_client, or renew the row with a reason)")
    for key, n in sorted(ungated.items()):
        p, s, k = key
        r = allowed.get(key)
        at = ",".join(map(str, lines[key][:5]))
        if r is None:
            findings.append(f"{p}:{at}: {s}: ungated {k} spawn ({n}x) not via alloc_client/placement.admit and "
                            f"not in {ALLOWLIST}")
        elif n > r["count"]:
            findings.append(f"{p}:{at}: {s}: {n} ungated {k} spawns > allowlisted {r['count']} (a NEW site)")
    for key, r in allowed.items():
        n = ungated.get(key, 0)
        if n < r["count"]:
            findings.append(f"{r['path']}: {r['scope']} {r['kind']}: allowlist row is stale (count {r['count']}, "
                            f"{n} ungated now): lower the count or delete the row (the list only shrinks)")
    findings += class_findings(root, rows, sites)
    door_rows = load_door_sites(root)
    findings += door_findings(root, rows, every)
    findings += door_site_findings(root, door_rows)
    if only is not None:
        known = set(scan_files(root)) | {r["path"] for r in rows} | {r["path"] for r in every.values()} \
            | {r["path"] for r in door_rows}
        findings = [f for f in findings if not ((o := f.split(":", 1)[0]) in known and o not in only)]
    return findings


# t_6ba9f9f3: on a pull_request run lint_scope fails only findings in the PR's own files, yet the head was parsed whole
# (187 s mean on PR runs, all of it py_sites). A finding on path p depends on p's bytes, p's allowlist/door rows, the
# singleton rows and every pragma, the lint code and its helpers, and the date. With all of those unchanged except
# p's rows and p's bytes, p's findings at head equal base's, so lint_scope prints them as INFO: parsing p cannot
# change the verdict. pr_scan_set is the set that CAN: the PR's changed paths (lint_scope adds the paths whose
# allowlist rows changed), every tracked symlink (its target may have changed; rule S then grades the run full),
# every path that is not plain (RULE P fails its findings even when pre-existing). It answers None (whole tree,
# today's scan) when a helper that decides WHAT is scanned changes, or when a changed file carries a singleton pragma
# at head or base (a pragma's row and its use count are read across files). The lint file, lint_scope.py, the
# singletons and door-sites files are lint_scope inputs: a change there is already full mode.
PR_SCAN_HELPERS = ("scripts/lib/scan_scope.py", "scripts/lib/fleet_root.py", "scripts/lib/external_roots.py",
                   "config/external-roots.json")
PR_SCAN_ENV = "SPAWN_SITE_PR_SCAN"          # =full: the whole-tree PR scan again (the off switch)
PR_ONLY_ENV = "SPAWN_SITE_SCAN_ONLY_FILE"   # internal: the scan set handed to lint_scope's base run (NUL-separated)


def _scannable_name(f: str) -> bool:
    """scan_files' path test without reading the file (an extensionless path counts): a superset, so it only widens."""
    if EXCLUDE.search(f) or not is_live_source(f):
        return False
    return f.endswith(SCAN_EXT) or (f.split("/", 1)[0] in EXTLESS_DIRS and "/" in f
                                    and "." not in f.rsplit("/", 1)[-1])


def pr_scan_set(root: Path, sc, row_paths=()) -> tuple[set | None, str]:
    """(the paths to parse on a PR run, why) or (None, why) for the whole tree. sc: the lint_scope.Scope (pr mode)."""
    if os.environ.get(PR_SCAN_ENV, "").strip().lower() == "full":
        return None, f"{PR_SCAN_ENV}=full"
    changed, base = set(sc.changed), sc.base
    helpers = sorted(changed.intersection(PR_SCAN_HELPERS))
    if helpers:
        return None, f"this PR changes scan-set helper(s) {', '.join(helpers)}"
    for rev in (base, "HEAD"):
        p = subprocess.run(["git", "-C", str(root), "grep", "--threads=4", "-l", "-z", "-F", "-e", SINGLETON_PREFIX, rev],
                           capture_output=True, timeout=300)
        if p.returncode not in (0, 1):
            return None, f"git grep {rev[:12]} rc {p.returncode}"
        hits = {n.split(":", 1)[1] for n in p.stdout.decode("utf-8", "surrogateescape").split("\0") if ":" in n}
        hit = sorted(f for f in hits & changed if _scannable_name(f))
        if hit:
            return None, f"this PR changes a file carrying a singleton pragma ({hit[0]})"
    import lint_scope
    files, tracked = scan_files(root), sc.tracked()
    only = changed | {f for f in (*files, *row_paths) if f not in tracked or not lint_scope.plain(f)
                      or lint_scope.symlink_hazard(root, f, changed)}
    return only, f"{len(changed)} changed path(s), {len(only)} parsed"


def seed(root: Path, allowlist: Path) -> int:
    try:
        skipped = {}
        read, sites = collect_sites(root, strict=True, skipped=skipped)
    except OSError as e:
        print(f"lint-spawn-site: read error during seed ({e}); refusing to write {allowlist}", file=sys.stderr)
        return 2
    if read == 0:   # never overwrite an inventory from a scan that read nothing
        print(f"lint-spawn-site: scanned 0 files under {root}; refusing to write {allowlist}", file=sys.stderr)
        return 1
    old = {}
    if allowlist.exists():
        old = {(r["path"], r["scope"], r["kind"]): r for r in json.loads(allowlist.read_text(encoding="utf-8"))["sites"]}
    no_row = no_row_sites(root, sites)
    c = Counter(x[:3] for x in sites if not x[4] and x not in no_row)
    rows = []
    for (p, s, k), n in sorted(c.items()):
        o = old.get((p, s, k), {})
        row = {"path": p, "scope": s, "kind": k, "count": n, "reason": o.get("reason", SEED_REASON)}
        row.update({"class": o["class"]} if "class" in o else {"expires": o.get("expires", SEED_EXPIRES)})
        rows.append(row)
    # t_0723a402: a link into an absent external root was not read; its rows stay as they are, never dropped
    rows = sorted(rows + [r for k, r in old.items() if k[0] in skipped and k not in c],
                  key=lambda r: (r["path"], r["scope"], r["kind"]))
    doc = {"_doc": ("Spawn-site allowlist for scripts/lint-spawn-site.py (Router Core spec v5 §7.1, card t_3ca3dbc6). "
                    "Each row grandfathers up to `count` spawns of (path, scope, kind) that do not go through "
                    "alloc_client / placement.admit, until `expires`. The seeded rows are the Card B cutover "
                    "inventory. Never add a row for new code; the lint fails a stale row, so the list only shrinks."),
           "schema": 1, "sites": rows}
    allowlist.parent.mkdir(parents=True, exist_ok=True)
    allowlist.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")   # canonical (allowlist_format_findings)
    print(f"seeded {len(rows)} rows ({sum(c.values())} spawns) -> {allowlist}")
    return 0


def differential(roots, base_ref: str, git_root: Path | None = None) -> tuple[str, list]:
    """The ratchet's own invariant: this lint finds every spawn site the BASE lint finds (distinct (path, line,
    kind)) under each root: the real tree AND the selftest fixture corpus, so a shape class the tree happens not to
    contain is still measured (#4330 r5, r7 c649f6e76616). Returns (status, missing): status is 'skip: ...' when
    the base lint cannot be read or is this file byte for byte."""
    roots = [roots] if isinstance(roots, Path) else list(roots)
    root = git_root or roots[0]
    try:
        p = subprocess.run(["git", "-C", str(root), "show", f"{base_ref}:scripts/lint-spawn-site.py"],
                           capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"skip: git show {base_ref}: {e}", []
    if p.returncode != 0:
        return f"skip: {base_ref}:scripts/lint-spawn-site.py not readable", []
    if p.stdout == Path(__file__).read_bytes():
        return f"skip: base lint at {base_ref} is this file", []
    mod = type(sys)("lint_spawn_site_base")
    mod.__dict__["__file__"] = __file__
    exec(compile(p.stdout, f"{base_ref}:scripts/lint-spawn-site.py", "exec"), mod.__dict__)
    missing: set = set()
    dropped: list = []
    DIFF_COUNTS[:] = [0, 0]
    for r in roots:
        _, base = mod.collect_sites(r)
        _, mine = collect_sites(r)
        have = {(f, ln, k) for f, _, k, ln, _ in mine}
        DIFF_COUNTS[0] += len({(f, ln, k) for f, _, k, ln, _ in base})
        DIFF_COUNTS[1] += len(have)
        lost = {(f, ln, k) for f, _, k, ln, _ in base if (f, ln, k) not in have and not _noconnect_line(r, f, ln, k)}
        whys: dict = {}
        for f, ln, k in sorted(lost):   # t_667c1690: a site the command-position rule drops must say why
            if f not in whys:
                whys[f] = _drop_reasons(r, f)
            why = whys[f].get(ln)
            if why:
                dropped.append((f if r == root else f"{r.name}/{f}", ln, k, why))
                lost.discard((f, ln, k))
        missing |= lost
    DIFF_DROPS[:] = dropped
    return f"ran ({len(dropped)} dropped by the command-position rule, each with its reason)", sorted(missing)


DIFF_DROPS: list = []   # (file, line, kind, why) of the last differential() run
DIFF_COUNTS: list = [0, 0]   # distinct (path, line, kind) sites: [base lint, this lint] of the last run
# Drops the automatic reasons cannot name, each read at its site by a person (t_667c1690): {path: {sha256[:12] of the
# stripped line: why}}. A changed line no longer matches, so its drop is missing again until someone re-reads it.
DROP_REVIEWED = {
    # t_6e5d04b6: quoted text whose command is neither in DROP_ARG_OK nor a quiet file function, read at the site
    "fleet/claude-cli-forwarder.sh": {
        "0a7f14a70db6": "a python print(f\"..\") message inside a heredoc (`connect_via: ssh` is a config value)"},
    "fleet/greenbone/install.sh": {"aa6c6272fa97": "the ufw rule's comment text ('greenbone self-scan ssh')"},
    "scripts/ace-ai-ops-drift-nightly.sh": {
        "9aa383736d41": "the reason argument of the run contract's `blind` verb (`ssh 255 to ..` is prose)"},
    "scripts/boost-exit-check.sh": {"97967342651e": "the $NOTIFY --send page text (`Kill it: ssh ..` is advice)"},
    "scripts/cliproxy-lineage-probe.sh": {
        "2f1cebfd0a88": "the argument of note_issue, which appends it to probe_issues (a page text)"},
    "fleet/dgx-spark/serve/glm-serve-config.sh": {
        "cd7582fbefa1": "an echo message after the multi-line remote script closes (`ssh failed` is prose)"},
    "fleet/dgx-spark/serve/glm-serve-mtp.sh": {
        "ae8e5ea83312": "an echo message after the multi-line remote script closes (`ssh failed` is prose)"},
    "scripts/fleet-drift-watch.sh": {
        "f97f5b65b510": "a row of the multi-line HOSTS='..' data string (`deploy with: ssh ..` is a hint text)"},
    "scripts/owner-worker-setup.sh": {
        "2956a32b4684": "the <desc> argument of write_if_differs: a label act prints",
        "3d965afe9dca": "the <desc> argument of write_if_differs: a label act prints",
        "0830e7f5ba7e": "the <desc> argument of write_if_differs: a label act prints",
        "0d948d6b5b8f": "the <desc> argument of write_if_differs: a label act prints",
        "3e122ff51304": "the <name> argument of check (shifted off before \"$@\" runs): a label it prints",
        "9e3e1ab4998e": "a sed s/// replacement (`note: worker ssh routes:` is a label prefix)",
        "edb89a5f75ca": "a sed s/// replacement (`note: worker ssh routes:` is a label prefix)"},
    "scripts/parakeet-asr-watchdog.sh": {
        "25e1c08ba85f": "a line of the multi-line _pk_dbody page text (`Fix: ssh the host` is advice)"},
}
# an argument of these commands is text, a name or an operand, never a command the base lint should have counted
DROP_ARG_OK = frozenset(("echo", "printf", "print", "say", "log", "_log", "warn", "info", "die", "err", "error",
                         "usage", "note", "fail", "fatal", "read", "local", "declare", "typeset", "export", "readonly",
                         "[", "[[", "test", "case", "for", "systemctl", "grep"))
SH_SQ_SUBST = re.compile(r"'[^']*(?:\$\(|`)[^']*'")
SH_ESC_SUBST = re.compile(r"\\\$\(|\\`")


def _drop_reasons(root: Path, f: str) -> dict:
    """{line: why} for the program words of shell file ``f`` the command-position rule drops WITH a reason a
    reviewer accepts: text (a message, a quoted command word), a name or test operand, a bare or quoted argument of a
    command in DROP_ARG_OK or of a function of this file that does not run its arguments, git's transport, an ssh `host` holding
    `=`, or a $( .. ) inside single quotes or escaped. Any other drop (an argument of an unknown command: it may be a wrapper the
    rule does not know) gets no reason, so the differential counts it missing."""
    try:
        text = (root / f).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    if is_python(f, text):
        return {}
    drops: dict = {}
    sh_sites(text, drops)
    defined = {m.group(2) or m.group(4) for m in map(SH_FUNC.match, text.split("\n")) if m} | {
        m.group(1) for m in map(SH_ONE_LINE_FUNC.match, text.split("\n")) if m}
    quiet = defined - _sh_exec_funcs(text)
    out = {}
    for ln, why in drops.items():
        # a bare or a QUOTED argument (t_6e5d04b6: `in_guest "ssh h job"` runs its quoted text) names its command
        w = why.split("`")[1] if why.startswith(("an argument of `", "quoted text, an argument of `")) else None
        if w is None or w in DROP_ARG_OK or w in quiet:
            out[ln] = why + (", a function of this file that does not run its arguments" if w in quiet else "")
    lines = text.split("\n")
    for i, line in enumerate(lines, 1):
        rev = DROP_REVIEWED.get(f, {}).get(hashlib.sha256(line.strip().encode()).hexdigest()[:12])
        if i in drops and i not in out and rev:
            out[i] = f"reviewed: {rev}"
        if i not in out and i not in drops and SH_SQ_SUBST.search(line):
            out[i] = "a $( .. ) or backtick inside single quotes (text, never run)"
        if i not in out and i not in drops and SH_ESC_SUBST.search(line):
            out[i] = "an escaped \\$( .. ) or backtick (text, never run)"
    return out


PY_SSH_NOCONNECT = re.compile(r"""["'](?:/usr/bin/)?ssh["']((?:\s*,\s*["'][^"']*["'])+)""")
PY_STR = re.compile(r"""["']([^"']*)["']""")


def _noconnect_line(root: Path, f: str, ln: int, k: str) -> bool:
    """A base-lint ssh site this lint drops on purpose: the line runs `ssh -G/-V/-Q` (t_dbe07131)."""
    if k != "ssh":
        return False
    try:
        line = (Path(root) / f).read_text(encoding="utf-8", errors="replace").split("\n")[ln - 1]
    except (OSError, IndexError):
        return False
    pm = PY_SSH_NOCONNECT.search(line)
    if pm and _ssh_noconnect(PY_STR.findall(pm.group(1))):
        return True
    ms = list(SHELL_SSH.finditer(line))   # every ssh on the line must be no-connect, or the site still counts
    return bool(ms) and all(_ssh_noconnect(_ssh_shell_opts(m)) for m in ms)


# ---------------------------------------------------------------- selftest
UNGATED_DOCKER = "#!/usr/bin/env bash\nstart() {\n  ssh ci-box 'docker run -d --rm runner:latest'\n}\n"
GATED_DOCKER = ("#!/usr/bin/env bash\nstart() {\n  ALLOC_RESERVATION=$(alloc-admit --consumer ci --job \"$1\")\n"
                "  ssh ci-box \"ALLOC_RESERVATION=$ALLOC_RESERVATION docker run -d --rm runner:latest\"\n}\n")
UNGATED_PY_SSH = "import subprocess\n\ndef go(h):\n    subprocess.run(['ssh', '-o', 'BatchMode=yes', h, 'make test'])\n"
ONESHOT_WHY = "operator runs this by hand to enroll one fixed appliance"
ONESHOT_SH = f"#!/bin/bash\n# spawn-site-oneshot: {ONESHOT_WHY}\nssh -o BatchMode=yes root@192.168.1.5 'ha info'\n"
ONESHOT_PY = (f"#!/usr/bin/env python3\n# spawn-site-oneshot: {ONESHOT_WHY}\nimport subprocess\n"
              "subprocess.run(['ssh', '-o', 'BatchMode=yes', 'root@192.168.1.5', 'ha info'])\n")
READPROBE_WHY = "scheduled monitor reads SMART counters with a fixed read-only script; places no work"
READPROBE_PY = (f"#!/usr/bin/env python3\n# SCHEDULE: cron */15 * * * *\n# spawn-site-readprobe: _read {READPROBE_WHY}\n"
                "import subprocess\n\ndef _read(h, script):\n"
                "    subprocess.run(['ssh', '-o', 'BatchMode=yes', h, 'bash -s'], input=script)\n")
READPROBE_SH = (f"#!/bin/bash\n# SCHEDULE: every 15m\n# spawn-site-readprobe: read_host {READPROBE_WHY}\n"
                "read_host() {\n  ssh -o BatchMode=yes \"$1\" 'cat /proc/loadavg'\n}\n")
# Prism 10dea09c29d3: a bare MENTION of the reservation (here: removing it) is not proof of gating
PR2_ENV_U_MENTION = "import subprocess\n\ndef go(h):\n    subprocess.run(['ssh', h, 'env -u ALLOC_RESERVATION docker run image'])\n"
PR2_DICT_ENV = ("import subprocess\nimport alloc_client\n\ndef go(job):\n    d, rid = alloc_client.admit('x', job_id=job)\n"
               "    subprocess.run(['docker', 'run', 'img'], env={'ALLOC_RESERVATION': rid})\n")
# Prism r3 208bec3a985c: a string VALUE naming the reservation does not make the dict a reservation env
PR3_NOTE_DICT = "import subprocess\n\ndef go(h):\n    env = {'NOTE': 'ALLOC_RESERVATION'}\n    subprocess.run(['ssh', h, 'job'], env=env)\n"
# Prism r3 d65c1a6e74e9: an admit AFTER the spawn on the same line does not gate it
PR3_LATE_ADMIT_SH = "#!/usr/bin/env bash\nssh fleet-box job; ALLOC_RESERVATION=$(alloc-admit --consumer ci --job x)\n"
PR3_PREFIX_ADMIT_SH = "#!/usr/bin/env bash\nALLOC_RESERVATION=$(alloc-admit --consumer ci --job x) ssh fleet-box job\n"
GATED_PY = ("import os, subprocess\nimport alloc_client\n\ndef go(job):\n"
            "    d, rid = alloc_client.admit('test-gate', job_id=job)\n"
            "    env = dict(os.environ, ALLOC_RESERVATION=rid)\n"
            "    subprocess.run(['ssh', d.host, 'make test'], env=env)\n")
ADMIT_ELSEWHERE = ("import subprocess, placement\n\ndef pick():\n    d, rid = placement.admit(None, 'x', {}, ttl_s=60)\n"
                   "    return d\n\ndef go(h):\n    subprocess.run(['ssh', h, 'make'])\n")
POOL_SHAPE = ("import subprocess\n\ndef ssh(alias, script):\n    return run_it(alias, script)\n\n"
              "class Pool:\n    def start(self, host, name):\n"
              "        script = f\"docker run -d --rm --name {name} img\"\n        ssh(host, script)\n")
HELPER_SSH = ("import subprocess\nSSH_OPTS=['-o','BatchMode=yes']\n\ndef _ssh_cmd():\n    return ['ssh'] + SSH_OPTS\n\n"
              "def go(h, r):\n    subprocess.Popen(_ssh_cmd() + [h, r])\n")
NOT_SPAWNS = ("#!/usr/bin/env bash\n# ssh ci-box 'docker run x'\necho \"run: ssh ci-box uptime\"\n"
              "git push git@github.com:o/r.git\nssh -T git@github.com\nssh-keygen -t ed25519\n"
              "_ka=\"$(ssh -G git@github.com 2>/dev/null | awk '{print $2}')\"\nssh -G ci-box\nssh -V\n")
RUNNER_MINT = ("class Gh:\n    def jit(self, name):\n"
               "        args = ['-X', 'POST', f'orgs/{self.org}/actions/runners/generate-jitconfig', '-f', name]\n"
               "        return self._gh(args)\n")
# Prism round 1 (#4308) false negatives, one fixture each
PR1_KW_ARGS = "import subprocess\n\ndef go(h):\n    subprocess.run(args=['ssh', h, 'make test'])\n"
PR1_LATE_ENDPOINT = ("import subprocess\n\ndef go():\n    subprocess.run(['gh', 'api', '--method', 'POST', "
                     "'orgs/acme/actions/runners/registration-token'])\n")
PR1_TWO_MINTS = ("class Gh:\n    def jit(self, a, b):\n"
                 "        self._gh(['-X', 'POST', 'orgs/o/actions/runners/generate-jitconfig', a])\n"
                 "        self._gh(['-X', 'POST', 'orgs/o/actions/runners/generate-jitconfig', b])\n")
PR1_CLASS_BODY = "import subprocess\n\nclass Worker:\n    process = subprocess.Popen(['ssh', 'ci-box', 'job'])\n"
PR1_LAMBDA = "import subprocess\n\ndef mk(h):\n    return lambda: subprocess.run(['ssh', h, 'job'])\n"
PR1_TWO_ON_LINE = "#!/usr/bin/env bash\nstart() {\n  docker run image; docker run another-image\n}\n"
PR1_LOCAL_ARGV = ("import subprocess\n\ndef go(box):\n    cmd = ['ssh', '-o', 'BatchMode=yes', box, 'uptime']\n"
                  "    subprocess.run(cmd, capture_output=True)\n")
PR1_BARE_RUN = "from subprocess import run\n\ndef go(h):\n    run(['ssh', h, 'job'])\n"
PR1_EXEC_STYLE = ("import asyncio, os\n\nasync def go():\n    await asyncio.create_subprocess_exec('docker', 'run', 'img')\n\n"
                  "def go2(h):\n    os.execvp('ssh', ['ssh', h, 'job'])\n")
PR1_STARRED = "import subprocess\nBASE = ['ssh', 'ci-box']\n\ndef go():\n    subprocess.run([*BASE, 'job'])\n"
# Prism round 2 (#4308)
PR2_LATE_ENV = ("import os, subprocess\n\ndef go(h, rid):\n    env = dict(os.environ)\n"
                "    subprocess.run(['ssh', h, 'start'], env=env)\n    env['ALLOC_RESERVATION'] = rid\n")
PR2_ASYNC = "import asyncio\n\nasync def go():\n    await asyncio.create_subprocess_exec('docker', 'run', 'img')\n"
PR2_PRINTF_PIPE = "#!/usr/bin/env bash\nmint() {\n  printf '%s' \"$JIT\" | ssh ci-box 'docker run --rm runner:latest'\n}\n"
PR2_ECHO_SUBST = "#!/usr/bin/env bash\necho \"up: $(ssh ci-box uptime)\"\n"
# t_ed9b147b: #4308 Prism r3/r4 residue, one fixture each (RED on the #4308 lint, GREEN-as-RED after)
PR3_LATE_ARGV = ("import subprocess\n\ndef go():\n    cmd = ['ssh', 'ci-box', 'job']\n    subprocess.run(cmd)\n"
                 "    cmd = ['echo', 'done']\n")
PR3_ENV_OVERWRITE = ("import os, subprocess\n\ndef go(h, rid):\n    env = dict(os.environ, ALLOC_RESERVATION=rid)\n"
                     "    env = {}\n    subprocess.run(['ssh', h, 'job'], env=env)\n")
PR3_ENV_DICT_OVERWRITE = ("import subprocess\n\ndef go(h, rid):\n    env = {'ALLOC_RESERVATION': rid}\n    env = {}\n"
                          "    subprocess.run(['ssh', h, 'job'], env=env)\n")
PR3_ENV_COPY_GATED = ("import os, subprocess\nimport alloc_client\n\ndef go(job):\n"
                      "    d, rid = alloc_client.admit('test-gate', job_id=job)\n"
                      "    env = dict(os.environ, ALLOC_RESERVATION=rid)\n    env = dict(env, TERM='dumb')\n"
                      "    subprocess.run(['ssh', d.host, 'make test'], env=env)\n")
PR3_CONTINUATION = "#!/usr/bin/env bash\nstart() {\n  docker \\\n    run --rm runner:latest\n}\n"
PR3_GATE_AFTER = "#!/usr/bin/env bash\nstart() {\n  ssh ci-box job; ALLOC_RESERVATION=$(alloc-admit --consumer ci)\n}\n"
PR3_GATE_BEFORE = ("#!/usr/bin/env bash\nstart() {\n  ALLOC_RESERVATION=$(alloc-admit --consumer ci); "
                   "ssh ci-box \"ALLOC_RESERVATION=$ALLOC_RESERVATION job\"\n}\n")
PR3_DOCKER_GLOBAL_PY = ("import subprocess\n\ndef go():\n"
                        "    subprocess.run(['docker', '--host', 'unix:///var/run/docker.sock', 'run', 'image'])\n")
PR3_DOCKER_GLOBAL_SH = "#!/usr/bin/env bash\nstart() {\n  docker --host ssh://ci-box run image\n}\n"
# #4330 Prism r1
PR5_SELECTIVE_COPY = ("import os, subprocess\n\ndef go(h, rid):\n    env = dict(os.environ, ALLOC_RESERVATION=rid)\n"
                      "    child_env = {'PATH': env['PATH']}\n    subprocess.run(['ssh', h, 'job'], env=child_env)\n")
PR5_SPREAD_COPY_GATED = ("import os, subprocess\n\ndef go(h, rid):\n    env = dict(os.environ, ALLOC_RESERVATION=rid)\n"
                         "    child_env = {**env, 'TERM': 'dumb'}\n    subprocess.run(['ssh', h, 'job'], env=child_env)\n")
PR5_SELF_CONCAT = ("def go(client):\n    script = 'docker run'\n    script = script + ' --rm image'\n"
                   "    client.ssh(script)\n")
PR5_HEREDOC_TAIL = "#!/usr/bin/env bash\ncat <<'EOF'\nliteral \\\nEOF\nssh ci-box job\n"
PR5_HEREDOC_UNQUOTED = "#!/usr/bin/env bash\nssh ci-box bash <<EOF\ndocker \\\n  run --rm img\nEOF\n"
# #4330 Prism r2
PR6_POP = ("import os, subprocess\n\ndef go(h, rid):\n    env = dict(os.environ, ALLOC_RESERVATION=rid)\n"
           "    child_env = env.copy()\n    child_env.pop('ALLOC_RESERVATION', None)\n"
           "    subprocess.run(['ssh', h, 'job'], env=child_env)\n")
PR6_BS_SPACE = "#!/usr/bin/env bash\necho ready \\ \nssh ci-box job\n"
PR6_LOOP_DOCKER = ("def go(client):\n    script = 'echo ready'\n    for _ in range(2):\n        client.ssh(script)\n"
                   "        script = 'docker run img'\n")
PR6_LOOP_ARGV = ("import subprocess\n\ndef go():\n    cmd = ['echo', 'ready']\n    for _ in range(2):\n"
                 "        subprocess.run(cmd)\n        cmd = ['ssh', 'ci-box', 'job']\n")
PR6_SUBST_ONCE = "#!/usr/bin/env bash\nOUT=$(ssh -o BatchMode=yes \\\n  ci-box uptime)\n"
PR6_COND_REBIND = ("def go(client, dry_run):\n    script = 'docker run image'\n    if dry_run:\n"
                   "        script = 'echo skipped'\n    client.ssh(script)\n")
PR6_COND_GATE = ("import os, subprocess\nimport alloc_client\n\ndef go(h, fast):\n    env = dict(os.environ)\n"
                 "    if not fast:\n        d, rid = alloc_client.admit('x', job_id='j')\n"
                 "        env = dict(os.environ, ALLOC_RESERVATION=rid)\n    subprocess.run(['ssh', h, 'job'], env=env)\n")
# #4330 Apollo r4 (Prism 36dce92f8a82 2f094bae65c8 0419f8ff71c3 5583389c6af3 6796b1769443 26f2305413bc d1f06dc28543
# fecf5ae12966 4c22408394e3)
PR7_STAR_TAIL = ("import asyncio\nARGS = ['run', 'img']\n\nasync def go():\n"
                 "    await asyncio.create_subprocess_exec('docker', *ARGS)\n")
PR7_STAR_HEAD = ("import asyncio\n\nasync def go():\n    base = ['docker']\n"
                 "    await asyncio.create_subprocess_exec(*base, 'run', 'image')\n")
PR7_IFEXP = "import subprocess\n\ndef go(h, remote):\n    cmd = ['ssh', h, 'job'] if remote else ['true']\n    subprocess.run(cmd)\n"
PR7_IFEXP_INLINE = "import subprocess\n\ndef go(h, remote):\n    subprocess.run(['ssh', h, 'job'] if remote else ['true'])\n"
PR7_UPDATE_NOTE = ("import subprocess\n\ndef go(h):\n    env = {}\n    env.update({'NOTE': 'ALLOC_RESERVATION'})\n"
                   "    subprocess.run(['ssh', h, 'job'], env=env)\n")
PR7_UPDATE_GATED = ("import os, subprocess\n\ndef go(h, rid):\n    env = dict(os.environ)\n"
                    "    env.update({'ALLOC_RESERVATION': rid})\n    subprocess.run(['ssh', h, 'job'], env=env)\n")
PR7_INLINE_SELECT = ("import os, subprocess\n\ndef go(rid):\n    env = dict(os.environ, ALLOC_RESERVATION=rid)\n"
                     "    subprocess.run(['docker', 'run', 'img'], env={'PATH': env['PATH']})\n")
PR7_COMMENT_BS = "#!/usr/bin/env bash\nls  # see foo \\\nssh ci-box job\n"
PR7_QUOTED_HASH_BS = "#!/usr/bin/env bash\ndocker --config \"/tmp/#c\" \\\nrun img\n"
PR7_REPEAT_CMD = "#!/usr/bin/env bash\nssh ci-box job;ALLOC_RESERVATION=$(alloc-admit --consumer ci);ssh ci-box job\n"
PR7_TOKEN_JOIN = "#!/usr/bin/env bash\ndocker ru\\\nn --rm image\n"
# #4330 Apollo r5: discovery must be a superset of main's (every ast.Call is a candidate); MAY facts never gate
PR8_TARGET_CALL = "import subprocess\n\ndef go(outputs):\n    outputs[subprocess.check_output(['ssh', 'ci-box', 'job'])] = True\n"
PR8_MATCH_GUARD = ("import subprocess\n\ndef go(a):\n    match a:\n        case 1 if subprocess.run(['ssh', 'ci-box', 'job']):\n"
                   "            pass\n")
PR8_UNPACK = "import subprocess\n\ndef go():\n    cmd = ['ssh', 'ci-box', 'job']\n    a, cmd = 1, cmd\n    subprocess.run(cmd)\n"
PR8_SHORT_CIRCUIT = ("import os, subprocess\n\ndef go(rid):\n    env = dict(os.environ)\n"
                     "    rid and env.update(ALLOC_RESERVATION=rid)\n    subprocess.run(['ssh', 'ci-box', 'job'], env=env)\n")
PR8_IFEXP_MUT = ("import os, subprocess\n\ndef go(rid):\n    env = dict(os.environ)\n"
                 "    env.update(ALLOC_RESERVATION=rid) if rid else None\n    subprocess.run(['ssh', 'ci-box', 'job'], env=env)\n")
PR8_EVAL_ORDER = ("import subprocess\n\ndef go():\n    env = {}\n"
                  "    env.update(ALLOC_RESERVATION=subprocess.check_output(['ssh', 'ci-box', 'job'], env=env))\n")
PR8_WHILE_TEST = ("import subprocess\n\ndef go():\n    cmd = ['echo', 'ready']\n    while subprocess.call(cmd) == 0:\n"
                  "        cmd = ['ssh', 'ci-box', 'job']\n")
PR8_DEFAULT_ARG = "import subprocess\n\ndef launch(proc=subprocess.Popen(['ssh', 'ci-box', 'job'])):\n    return proc\n"
PR8_DECORATOR = "import subprocess\n\n@register(subprocess.run(['docker', 'run', 'img']))\ndef go():\n    pass\n"
PR8_EXTEND = "import subprocess\n\ndef go():\n    cmd = []\n    cmd.extend(['ssh', 'ci-box', 'job'])\n    subprocess.run(cmd)\n"
PR8_STAR_ECHO = "import asyncio\n\nasync def go():\n    await asyncio.create_subprocess_exec('echo', *['ssh', 'ci-box', 'job'])\n"
PR9_SUBST_BEFORE_ADMIT = ("#!/usr/bin/env bash\nX=$(ssh fleet-box pre) ALLOC_RESERVATION=$(alloc-admit --consumer ci --job x) "
                          "ssh fleet-box work\n")
PR9_SUBST_IN_ADMIT = ("#!/usr/bin/env bash\nALLOC_RESERVATION=$(alloc-admit --consumer ci --job $(ssh fleet-box getjob)) "
                      "ssh fleet-box work\n")
PR9_SUBST_AFTER_ADMIT = ("#!/usr/bin/env bash\nALLOC_RESERVATION=$(alloc-admit --consumer ci --job x) Y=$(ssh fleet-box post) "
                         "ssh fleet-box work\n")
PR9_ALIAS_DEL = ("import os, subprocess\n\ndef go(rid):\n    env = dict(os.environ, ALLOC_RESERVATION=rid)\n    alias = env\n"
                 "    del env['ALLOC_RESERVATION']\n    subprocess.run(['ssh', 'ci-box', 'job'], env=alias)\n")
PR9_ALIAS_KEPT = ("import os, subprocess\n\ndef go(rid):\n    env = dict(os.environ, ALLOC_RESERVATION=rid)\n    alias = env\n"
                  "    subprocess.run(['ssh', 'ci-box', 'job'], env=alias)\n")
# #4330 Apollo r7: an except-handler TYPE runs at match time (c649f6e76616); a handler is entered from any raise point
# in the body, so a reservation deleted before a raise and re-set after it is NOT present there (4f3ee8208e67)
PR10_HANDLER_TYPE = ("import subprocess\n\ndef go():\n    try:\n        raise ValueError\n"
                     "    except (subprocess.run(['ssh', 'ci-box', 'error-type']) or Exception):\n        pass\n")
PR10_HANDLER_MIDRAISE = ("import os, subprocess\n\ndef go(rid):\n    env = dict(os.environ, ALLOC_RESERVATION=rid)\n"
                         "    try:\n        del env['ALLOC_RESERVATION']\n        prepare()\n"
                         "        env['ALLOC_RESERVATION'] = rid\n    except Exception:\n"
                         "        subprocess.run(['ssh', 'ci-box', 'job'], env=env)\n")
PR10_HANDLER_KEPT = ("import os, subprocess\n\ndef go(rid):\n    env = dict(os.environ, ALLOC_RESERVATION=rid)\n"
                     "    try:\n        prepare()\n    except Exception:\n"
                     "        subprocess.run(['ssh', 'ci-box', 'job'], env=env)\n")
PR10_FINALLY_MIDRAISE = ("import os, subprocess\n\ndef go(rid):\n    env = dict(os.environ, ALLOC_RESERVATION=rid)\n"
                         "    try:\n        env.pop('ALLOC_RESERVATION')\n        prepare()\n"
                         "        env['ALLOC_RESERVATION'] = rid\n    finally:\n"
                         "        subprocess.run(['ssh', 'ci-box', 'job'], env=env)\n")
# t_0548c81c: calls inside del/for/with targets run (Prism 2060cd33d39f); a for target binds the elements of an
# explicit iterable (Prism 9660245e676f)
PR11_DEL_TARGET = "import subprocess\n\ndef go(outputs):\n    del outputs[subprocess.check_output(['ssh', 'ci-box', 'job'])]\n"
PR11_FOR_TARGET = ("import subprocess\n\ndef go(out, xs):\n"
                   "    for out[subprocess.check_output(['ssh', 'ci-box', 'job'])] in xs:\n        pass\n")
PR11_WITH_TARGET = ("import subprocess\n\ndef go(out, cm):\n"
                    "    with cm as out[subprocess.check_output(['ssh', 'ci-box', 'job'])]:\n        pass\n")
PR11_FOR_REUSE = "import subprocess\ncmd = ['ssh', 'ci-box', 'job']\nfor cmd in [cmd]:\n    subprocess.run(cmd)\n"
PR11_FOR_TUPLE = ("import subprocess\n\ndef go():\n    for i, cmd in [(1, ['echo']), (2, ['ssh', 'ci-box', 'job'])]:\n"
                  "        subprocess.run(cmd)\n")
PR11_FOR_ECHO = "import subprocess\n\ndef go():\n    for cmd in [['echo', 'a'], ['true']]:\n        subprocess.run(cmd)\n"
PR11_FOR_GATED_ONE = ("import os, subprocess\n\ndef go(rid):\n"
                      "    for env in [dict(os.environ, ALLOC_RESERVATION=rid), dict(os.environ)]:\n"
                      "        subprocess.run(['ssh', 'ci-box', 'job'], env=env)\n")
PR8_SH_CONT_LINE = ("#!/usr/bin/env bash\ntick \\\n  --feed-cmd \"ssh ci-box 'cat log'\" \\\n"
                    "  --alerts-cmd \"ssh ci-box 'cscli alerts'\"\n")
# t_c59fff64: a spawn through an INJECTED runner (`run=subprocess.run` test seam) is that subprocess call
INJ_DEFAULT = ("import subprocess\n\ndef collect_remote(host, run=subprocess.run):\n    def attempt(*extra):\n"
               "        return run(['ssh', '-o', 'BatchMode=yes', *extra, host, 'job'], check=True)\n"
               "    return attempt()\n")
INJ_DEFAULT_DIRECT = "import subprocess\n\ndef go(h, runner=subprocess.check_output):\n    runner(['ssh', h, 'job'])\n"
INJ_KWONLY_POPEN = "import subprocess\n\ndef go(h, *, spawn=subprocess.Popen):\n    spawn(['docker', 'run', 'img'])\n"
INJ_PARTIAL = ("import functools, subprocess\n\ndef go(h):\n    run = functools.partial(subprocess.run, check=True)\n"
               "    run(['ssh', h, 'job'])\n")
INJ_PARTIAL_ARGV = ("import subprocess\nfrom functools import partial\nSSH = partial(subprocess.call, ['ssh', 'ci-box', 'job'])\n"
                    "\ndef go():\n    SSH()\n")
INJ_LOCAL_ALIAS = "import subprocess\n\ndef go(h):\n    r = subprocess.run\n    r(['ssh', h, 'job'])\n"
INJ_FAKE_NO_DEFAULT = "def go(h, run):\n    run(['ssh', h, 'job'])\n"
INJ_FAKE_OTHER_DEFAULT = "def fake(*a, **k):\n    return 0\n\ndef go(h, run=fake):\n    run(['ssh', h, 'job'])\n"
INJ_SHADOWED = ("import subprocess\n\ndef outer(h, run=subprocess.run):\n    def inner(run):\n"
                "        run(['ssh', h, 'job'])\n    return inner\n")
INJ_ECHO = "import subprocess\n\ndef go(run=subprocess.run):\n    run(['echo', 'ssh'])\n"
# t_72312655: an ssh argv HANDED to an executor is a spawn of the function that built it (nas-bmc-sampler shape)
HAND_RUNNER_ARG = ("import subprocess\n\ndef _send(argv, runner):\n    return runner(argv, capture_output=True)\n\n"
                   "def reset(*, runner=subprocess.run):\n"
                   "    argv = ['/usr/bin/ssh', '-n', 'apollo@10.37.10.159', 'sudo -n ipmitool mc reset cold']\n"
                   "    return _send(argv, runner)\n")
HAND_EXEC_DEFAULT = ("import subprocess\n\ndef _go(argv, run=subprocess.run):\n    return run(argv)\n\n"
                     "def reset():\n    return _go(['ssh', 'nas', 'reboot'])\n")
HAND_LOGGED = ("import logging, subprocess\nlog = logging.getLogger()\n\n"
               "def show(runner=subprocess.run):\n    argv = ['ssh', 'nas', 'reboot']\n"
               "    log.info('would run %s', argv)\n    print(argv)\n    return argv == ['ssh', 'nas', 'reboot']\n")
HAND_ECHO = ("import subprocess\n\ndef _send(argv, runner):\n    return runner(argv)\n\n"
             "def go(runner=subprocess.run):\n    return _send(['echo', 'ssh', 'nas'], runner)\n")
# t_836987d2: an ssh argv handed to a file-local helper that runs ITS PARAMETER through subprocess (no runner default)
EXEC_DIRECT = ("import subprocess\n\ndef _run(argv, timeout=30):\n"
               "    return subprocess.run(argv, capture_output=True, timeout=timeout)\n\n"
               "def reset():\n    return _run(['ssh', 'nas', 'reboot'], timeout=60)\n")
EXEC_METHOD = ("import subprocess\nSSH = ['ssh', '-o', 'BatchMode=yes']\n\nclass Nas:\n"
               "    def _ssh(self, script):\n        return run(SSH + ['nas', script])\n\n"
               "def run(cmd, data=None):\n    return subprocess.run(list(cmd), input=data)\n")
EXEC_SELF = ("import subprocess\n\nclass Box:\n    def _x(self, argv):\n        return subprocess.run(argv)\n\n"
             "    def go(self):\n        return self._x(['ssh', 'h', 'uptime'])\n")
EXEC_CHAIN = ("import subprocess\nSSH = ['ssh', '-n']\n\ndef _run(argv):\n    return subprocess.run(argv)\n\n"
              "def _go(cmd, t=5):\n    return _run(cmd + ['--'])\n\ndef reset():\n    return _go(SSH + ['nas', 'reboot'])\n")
EXEC_LAMBDA = ("import subprocess\nrun = lambda a: subprocess.run(a)\n\n"
               "def reset():\n    return run(['ssh', 'nas', 'reboot'])\n")
EXEC_DOCKER = ("import subprocess\n\ndef _ssh(argv):\n    return subprocess.run(argv)\n\n"
               "def start():\n    return _ssh(['ssh', 'nas', 'docker run img'])\n")
EXEC_NEG = ("import subprocess, logging\nlog = logging.getLogger()\n\n"
            "def _run(argv, label=None):\n    log.info('%s', label)\n    return subprocess.run(argv)\n\n"
            "def note(msg):\n    log.info('%s', msg)\n\n"
            "def show(client):\n    _run(['ls', '-l'], label=['ssh', 'nas', 'reboot'])\n"
            "    _run(['echo', 'ssh', 'nas'])\n    note(['ssh', 'nas', 'reboot'])\n"
            "    client._run(['ssh', 'nas', 'reboot'])\n")
# t_836987d2 same-class rule: `self.run(..)` is a handoff only when run is an executor of the caller's own class
EXEC_CLS_COLLIDE = ("import subprocess\n\nclass Worker:\n    def run(self, argv):\n        return subprocess.run(argv)\n\n"
                    "class Preview:\n    def run(self, argv):\n        print(argv)\n\n"
                    "    def show(self):\n        self.run(['ssh', 'nas', 'uptime'])\n")
# ACCEPTED LIMIT (operator cut, t_836987d2): an executor inherited from a base is not counted, so this reads GREEN
EXEC_CLS_INHERIT = ("import subprocess\n\nclass Base:\n    def run(self, argv):\n        return subprocess.run(argv)\n\n"
                    "class Child(Base):\n    def go(self):\n        self.run(['ssh', 'nas', 'reboot'])\n")
EXEC_CLS_NESTED = ("import subprocess\n\nclass Outer:\n    class Inner:\n        def run(self, argv):\n"
                   "            return subprocess.run(argv)\n\n        def go(self):\n"
                   "            self.run(['ssh', 'nas', 'reboot'])\n")
EXEC_CLS_OUTER = ("import subprocess\n\nclass Outer:\n    def run(self, argv):\n        return subprocess.run(argv)\n\n"
                  "    class Inner:\n        def go(self):\n            self.run(['ssh', 'nas', 'reboot'])\n")
# Prism 8c46b1d3ee7e: an inline conditional argv handed to a helper keeps its ssh arm
EXEC_IFEXP = ("import subprocess\n\ndef _run(argv):\n    return subprocess.run(argv)\n\n"
              "def go(h, remote):\n    _run(['ssh', h, 'job'] if remote else ['true'])\n")
# t_f7b70a42: the 10 Prism findings of the router-core re-pin wave (hermes-agent#2259, prism-router#683,
# fleet-ops-scripts#285), each fixture verbatim from the reader repro (var/oneshot/desk-t_6b4d3881/repro.py)
RP_DEF_BODY_LEAK = ("import subprocess\nfrom functools import partial\nfrom subprocess import run\ndef unused():\n"
                    "    run = partial(subprocess.run, ['echo'])\ndef go():\n    run(['ssh', 'ci-box', 'job'])\n")
RP_SUBSCRIPT_KEY = ("import subprocess\ndef go():\n    note = 'ALLOC_RESERVATION=rid'\n    env = {}\n"
                    "    env['NOTE'] = note\n    subprocess.run(['ssh', 'ci-box', 'job'], env=env)\n")
RP_SURVIVING_ALIAS = ("import subprocess\ndef go():\n    env = {'ALLOC_RESERVATION': 'rid'}\n    a = env\n    b = a\n"
                      "    a = {}\n    env.pop('ALLOC_RESERVATION')\n    subprocess.run(['ssh', 'ci-box', 'job'], env=b)\n")
# Prism 73953ef77e50: two adjacent middle names rebound in ONE call (tuple / multi-name for-target) must still
# reconnect env~c through the chain as it stood before the call
RP_TUPLE_MID_REBIND = ("import os, subprocess\ndef go(rid):\n    env = dict(os.environ, ALLOC_RESERVATION=rid)\n"
                       "    a = env\n    b = a\n    c = b\n    a, b = {}, {}\n    env.pop('ALLOC_RESERVATION')\n"
                       "    subprocess.run(['ssh', 'ci-box', 'job'], env=c)\n")
RP_FOR_MID_REBIND = ("import os, subprocess\ndef go(rid, pairs):\n    env = dict(os.environ, ALLOC_RESERVATION=rid)\n"
                     "    a = env\n    b = a\n    c = b\n    for a, b in pairs:\n        env.pop('ALLOC_RESERVATION')\n"
                     "        subprocess.run(['ssh', 'ci-box', 'job'], env=c)\n")
# the Prism repro as a function is UnboundLocalError on both branches (`run` is local); the same text at module
# scope runs, and the function shape that runs binds `run` on both branches
RP_BRANCH_RUNNER = ("from functools import partial\nfrom subprocess import run\nif flag:\n"
                    "    run = partial(run, ['echo'])\n    run()\nelse:\n    run(['ssh', 'ci-box', 'job'])\n")
RP_BRANCH_RUNNER_FN = ("import subprocess\nfrom functools import partial\ndef go(flag):\n    if flag:\n"
                       "        run = partial(subprocess.run, ['echo'])\n    else:\n        run = subprocess.run\n"
                       "    run(['ssh', 'ci-box', 'job'])\n")
RP_LOOP_STALE = ("import os, subprocess\ndef go(rid):\n    env = dict(os.environ, ALLOC_RESERVATION=rid)\n"
                 "    for e in [env, env]:\n        subprocess.run(['ssh', 'ci-box', 'job'], env=e)\n"
                 "        e.pop('ALLOC_RESERVATION', None)\n")
RP_LOOP_KEPT = ("import os, subprocess\ndef go(rid):\n    env = dict(os.environ, ALLOC_RESERVATION=rid)\n"
                "    for e in [env, env]:\n        subprocess.run(['ssh', 'ci-box', 'job'], env=e)\n")
RP_TRUNCATED = ("import os, subprocess\ndef go(rid):\n    g = dict(os.environ, ALLOC_RESERVATION=rid)\n"
                "    for env in [" + "g, " * 16 + "{}]:\n        subprocess.run(['ssh', 'ci-box', 'job'], env=env)\n")
RP_TRUNCATED_ARGV = ("import subprocess\ndef go():\n    for cmd in [" + "['echo'], " * 16 + "['ssh', 'ci-box', 'job']]:\n"
                     "        subprocess.run(cmd)\n")
RP_SHADOWED_ALIAS = ("import subprocess\nrunner = subprocess.run\ndef fake(*a, **k):\n    pass\ndef go():\n"
                     "    runner = fake\n    invoke = runner\n    invoke(['ssh', 'ci-box', 'job'])\n")
RP_LOCAL_ALIAS_CHAIN = ("import subprocess\ndef go():\n    runner = subprocess.run\n    invoke = runner\n"
                        "    invoke(['ssh', 'ci-box', 'job'])\n")
PY_NOT = ("import subprocess\nsubprocess.run(['ssh-keygen', '-t', 'ed25519'])\nsubprocess.run(['git', 'push'])\n"
          "subprocess.run(['ssh', '-G', 'ci-box'], capture_output=True)\n"
          "subprocess.run(ssh_run.ssh_cmd('remi@100.84.24.94', 'job'), timeout=9)\n")
SSH_CMD_FLEET = ("import subprocess\nh = '100.84.24.94'\nsubprocess.run(ssh_run.ssh_cmd('ace@ci-box', 'job'), timeout=9)\n"
                 "subprocess.run(ssh_run.ssh_cmd(h, 'job'), timeout=9)\nsubprocess.run(ssh_run.ssh_cmd('100.84.24.94x', 'job'))\n")
# t_dbe07131: a G inside an option operand (`-oGSSAPIAuthentication=no`, `-i G`) is not -G; still a spawn
SSH_G_OPERAND = ("#!/usr/bin/env bash\nssh -oGSSAPIAuthentication=no ci-box uptime\n")
# Prism a95bfcad2fce: only ssh's option prefix (up to the host) can exempt; a remote command's -G/-V is still a spawn
SSH_REMOTE_FLAG_SH = "#!/usr/bin/env bash\nssh ci-box ls -G\n"
SSH_REMOTE_FLAG_SH2 = "#!/usr/bin/env bash\nssh -t ci-box sort -V /tmp/x\n"
SSH_REMOTE_FLAG_PY = "import subprocess\nsubprocess.run(['ssh', 'ci-box', 'sort', '-V'])\n"
SSH_BUNDLED_OPERAND = "#!/usr/bin/env bash\nssh -lG ci-box uptime\n"
SSH_BUNDLED_OPERAND_PY = "import subprocess\nsubprocess.run(['ssh', '-lG', 'ci-box', 'uptime'])\n"
SSH_OPT_THEN_G = ("#!/usr/bin/env bash\nssh -o StrictHostKeyChecking=no -G ci-box\n")
SSH_OPT_THEN_G_PY = "import subprocess\nsubprocess.run(['ssh', '-o', 'StrictHostKeyChecking=no', '-G', 'ci-box'])\n"
# t_9a579e40: the no-connect walk fails closed on shell text it cannot read literally
SSH_EXPANDED_OPERAND = "#!/usr/bin/env bash\nssh -i $KEY -G ci-box\n"            # aad0e01e377b: KEY='' -> host -G
SSH_EXPANDED_FLAGS = ("G=t; ssh -$G ci-box uptime", "ssh -${G} ci-box uptime", 'ssh -"$G" ci-box uptime',
                      "ssh -t$G ci-box uptime")   # 8092b537bd59: each alone, each a spawn
SSH_QUOTED_OPERAND = '#!/usr/bin/env bash\nssh -i "/tmp/key -G" ci-box uptime\n'  # 659d6121556c: one operand
SSH_TAG_OPERAND = "#!/usr/bin/env bash\nssh -PG ci-box uptime\n"                 # 33d81aeb3e7c: G is -P's tag
SSH_TAG_OPERAND_PY = "import subprocess\nsubprocess.run(['ssh', '-P', '-G', 'ci-box', 'uptime'])\n"
SSH_QUOTED_OPT_THEN_G = '#!/usr/bin/env bash\nssh -o "ConnectTimeout=5" -G ci-box\n'
# the -G is literal and the host operand after it may expand: still config resolution (mem0-offhost-watchdog.sh)
SSH_G_EXPANDED_HOST = '#!/usr/bin/env bash\nip="$(ssh -G "$HOST" 2>/dev/null | awk \'$1=="hostname"{print $2}\')"\n'
# t_bc499ac6: the two fleetw-provision.sh lines that read as ssh spawns on #14467 (generic shell ssh rule)
SH_PARAM_MSG = ("#!/bin/bash\nx() { cat <<'ALIAS'\nset -eu\nn=$1; ip=$2; d=${3:?worker ssh dir}\nALIAS\n}\n"
                "item=$1; hn=$2; d=${3:?worker ssh dir}; tok=${4:?op token}\n")


# Prism round 1 on #6512
RP_GLOBAL_RUNNER = ("import subprocess\nfrom functools import partial\nrunner = subprocess.run\ndef go():\n"
                    "    global runner\n    runner = partial(runner, ['ssh', 'ci-box', 'job'])\n    runner()\n")
RP_TWO_KINDS = ("import subprocess\nfrom functools import partial\ndef go(flag):\n    if flag:\n"
                "        run = partial(subprocess.run, ['ssh', 'ci-box', 'job'])\n    else:\n"
                "        run = partial(subprocess.run, ['docker', 'run', 'image'])\n    run()\n")
RP_NINE_ALTS = ("import subprocess\nfrom functools import partial\n"
                + "".join(f"r = partial(subprocess.run, ['echo', '{i}'])\n" for i in range(8))
                + "def go(run=r):\n    run = subprocess.run\n    run(['ssh', 'ci-box', 'job'])\n")


# Prism round 2 on #6512
RP_GLOBAL_INSTALL = ("import subprocess\ndef install():\n    global runner\n    runner = subprocess.run\ninstall()\n"
                     "runner(['ssh', 'ci-box', 'job'])\n")
RP_GLOBAL_IMPORT_KEPT = ("from subprocess import run\ndef fake(*a, **k):\n    pass\ndef go(flag):\n    global run\n"
                         "    if flag:\n        run = fake\n    invoke = run\n    invoke(['ssh', 'ci-box', 'job'])\n")
RP_NONLOCAL_INSTALL = ("import subprocess\ndef outer():\n    runner = None\n    def install():\n        nonlocal runner\n"
                       "        runner = subprocess.run\n    install()\n    runner(['ssh', 'ci-box', 'job'])\n")


# desk read r1 on #6512 (t_f7b70a42): an export through a local alias resolves in the defining scope; a loop target
# holding ssh AND docker-run lists keeps both kinds
RP_GLOBAL_EXPORT_VIA_LOCAL = ("import subprocess\ndef install():\n    global runner\n    local_run = subprocess.run\n"
                              "    runner = local_run\ninstall()\nrunner(['ssh', 'ci-box', 'job'])\n")
RP_NONLOCAL_EXPORT_VIA_LOCAL = ("import subprocess\ndef outer():\n    runner = print\n    def inner():\n"
                                "        nonlocal runner\n        lr = subprocess.run\n        runner = lr\n    inner()\n"
                                "    runner(['ssh', 'h', 'j'])\n")
RP_LOOP_TWO_KINDS = ("import subprocess\n\n\ndef go():\n    for cmd in ["
                     + ", ".join(["['ssh', 'ci-box', 'job']"] * 16 + ["['docker', 'run', 'image']"])
                     + "]:\n        subprocess.run(cmd)\n")
# desk r4 (093e422a62c5 re-opened): a class body exporting through `global` / `nonlocal` reaches the enclosing scope
RP_GLOBAL_CLASS_INSTALL = ("import subprocess\nclass Install:\n    global runner\n    runner = subprocess.run\n"
                           "runner(['ssh', 'ci-box', 'job'])\n")
RP_NONLOCAL_CLASS_INSTALL = ("import subprocess\ndef outer():\n    runner = print\n    class Install:\n"
                             "        nonlocal runner\n        runner = subprocess.run\n    runner(['ssh', 'ci-box', 'job'])\n")
RP_NONLOCAL_PAST_MIDDLE = ("import subprocess\ndef outer():\n    runner = subprocess.run\n    def middle(flag):\n"
                           "        if flag:\n            def inner():\n                nonlocal runner\n"
                           "                runner = print\n        invoke = runner\n        invoke(['ssh', 'h', 'job'])\n"
                           "    middle(False)\n")
RP_NONLOCAL_PARTIAL_DIRECT = ("import subprocess\nfrom functools import partial\ndef outer():\n"
                              "    runner = subprocess.run\n    def mid():\n        def inner():\n"
                              "            nonlocal runner\n            runner = partial(subprocess.run, ['echo'])\n"
                              "        runner(['ssh', 'ci-box', 'job'])\n    mid()\n")
# t_540a3e9a: elements past LOOP_ELTS_CAP are classified when spawn-ish (desk probe P3c on #6512)
RP_LOOP_PAST_CAP = ("import subprocess\ndef go():\n    for cmd in ["
                    + ", ".join([f"['echo', '{i}']" for i in range(70)] + ["['ssh', 'h', 'j']"])
                    + "]:\n        subprocess.run(cmd)\n")
RP_LOOP_PAST_CAP_TUPLE = ("import subprocess\ndef go():\n    for i, cmd in ["
                          + ", ".join([f"({i}, ['echo', '{i}'])" for i in range(70)] + ["(70, ['docker', 'run', 'img'])"])
                          + "]:\n        subprocess.run(cmd)\n")
RP_LOOP_PAST_CAP_NONE = ("import subprocess\ndef go():\n    for cmd in ["
                         + ", ".join(f"['echo', '{i}']" for i in range(71)) + "]:\n        subprocess.run(cmd)\n")
# Prism 723aa276d5fc: a spawn head outranks heads that only carry a spawn word ('run') when _heads truncates
RP_LOOP_SPAWNWORD_33 = ("import subprocess\ndef go():\n    for cmd in [['ssh', 'h', 'j'], "
                        + ", ".join(f"['echo', 'run', '{i}']" for i in range(32)) + "]:\n        subprocess.run(cmd)\n")
# Prism 8ca6f3c667ce: the _heads cap ranks the COMPOSED head: ['run','img'] spawns only under ['docker'] + cmd
RP_LOOP_COMPOSED_DOCKER = ("import subprocess\ndef go():\n    for cmd in ["
                           + ", ".join(f"['ssh', 'h', '{i}']" for i in range(32))
                           + ", ['run', 'img']]:\n        subprocess.run(['docker'] + cmd)\n")
# Prism 5434b042f044: a nested `global` exporter resolves in its DEFINING scope (outer()'s local_run), not the module's
RP_GLOBAL_EXPORT_NESTED = ("import subprocess\ndef outer():\n    local_run = subprocess.run\n    def install():\n"
                           "        global runner\n        runner = local_run\n    install()\nouter()\n"
                           "runner(['ssh', 'ci-box', 'job'])\n")
# Prism 4433291449e8: a name the exporter declares `global` resolves in the MODULE, never in a shadowing outer() local
RP_GLOBAL_EXPORT_SHADOWED = ("import subprocess\nlr = subprocess.run\ndef outer():\n    lr = print\n    def install():\n"
                             "        global runner, lr\n        x = lr\n        runner = x\n    install()\nouter()\n"
                             "runner(['ssh', 'ci-box', 'job'])\n")
# Prism c6cf4728910b: a `global lr` on an INTERMEDIATE chain function resolves in the module for its descendants too
RP_GLOBAL_CHAIN_MIDDLE = ("import subprocess\nlr = subprocess.run\ndef outer():\n    lr = print\n    def middle():\n"
                          "        global lr\n        def install():\n            global runner\n            runner = lr\n"
                          "        install()\n    middle()\nouter()\nrunner(['ssh', 'ci-box', 'job'])\n")
# Prism ca74728a46c7: an intermediate function's DEFAULT runs in the enclosing scope, before its `global lr` applies
RP_GLOBAL_CHAIN_DEFAULT = ("import subprocess\nlr = print\ndef outer():\n    lr = subprocess.run\n"
                           "    def middle(run=lr):\n        global lr\n        def install():\n            global runner\n"
                           "            runner = run\n        install()\n    middle()\nouter()\n"
                           "runner(['ssh', 'ci-box', 'job'])\n")
# Prism b7d07f333edc: an exported RHS resolves ONLY in the exporter's scope; install()'s local `lr = print` is what
# `runner = lr` binds, never the module's `lr = subprocess.run`
RP_EXPORT_RHS_LOCAL = ("import subprocess\nlr = subprocess.run\nrunner = print\ndef outer():\n    def install():\n"
                       "        global runner\n        lr = print\n        runner = lr\n    install()\nouter()\n"
                       "runner(['ssh', 'h', 'j'])\n")
RP_EXPORT_RHS_LOCAL_NONLOCAL = ("import subprocess\ndef outer():\n    lr = subprocess.run\n    runner = print\n"
                                "    def install():\n        nonlocal runner\n        lr = print\n        runner = lr\n"
                                "    install()\n    runner(['ssh', 'h', 'j'])\n")
# control: with no exporter-local `lr`, the exporter's `lr` IS the module's subprocess.run
RP_EXPORT_RHS_MODULE = ("import subprocess\nlr = subprocess.run\nrunner = print\ndef outer():\n    def install():\n"
                        "        global runner\n        runner = lr\n    install()\nouter()\nrunner(['ssh', 'h', 'j'])\n")
# Prism e694e43ce56f: five exporters defined in reverse dependency order need five rounds; the alias loop runs to a
# fixpoint, never a fixed round count
RP_EXPORT_CHAIN_REVERSED = ("import subprocess\n"
                            "def install5(): global runner; runner = r4\ndef install4(): global r4; r4 = r3\n"
                            "def install3(): global r3; r3 = r2\ndef install2(): global r2; r2 = r1\n"
                            "def install1(): global r1; r1 = subprocess.run\n"
                            "install1(); install2(); install3(); install4(); install5()\n"
                            "runner(['ssh', 'h', 'job'])\n")

# t_8ad18b12: four pre-existing misses (desk-t_e3dbf19f a4/a5, desk-t_540a3e9a C4/C5), each with a GREEN control
RP_EXPORT_COMP = ("import subprocess\ndef outer():\n    lr = subprocess.run\n    def install():\n        global runner\n"
                  "        runner = [lr for _ in range(1)][0]\n    install()\nouter()\nrunner(['ssh', 'ci-box', 'job'])\n")
RP_EXPORT_COMP_SHADOW = ("import subprocess\ndef outer():\n    lr = subprocess.run\n    def install():\n"
                         "        global runner\n        runner = [lr for lr in [print]][0]\n    install()\nouter()\n"
                         "runner(['ssh', 'ci-box', 'job'])\n")
RP_NONLOCAL_TWO_DEEP = ("import subprocess\ndef outer():\n    runner = print\n    def mid():\n        lr = subprocess.run\n"
                        "        def install():\n            nonlocal runner\n            runner = lr\n        install()\n"
                        "    mid()\n    runner(['ssh', 'ci-box', 'job'])\nouter()\n")
RP_NONLOCAL_TWO_DEEP_MID = ("import subprocess\ndef outer():\n    runner = print\n    def mid():\n        runner = print\n"
                            "        lr = subprocess.run\n        def install():\n            nonlocal runner\n"
                            "            runner = lr\n        install()\n    mid()\n    runner(['ssh', 'ci-box', 'job'])\n"
                            "outer()\n")
RP_LOOP_PROG_NAME = ("import subprocess\ndef go():\n    for cmd in [" + ", ".join(f"'echo{i}'" for i in range(70))
                     + ", '/usr/bin/ssh']:\n        subprocess.run([cmd, 'ci-box', 'job'])\n")
RP_LOOP_PROG_NAME_NONE = ("import subprocess\ndef go():\n    for cmd in [" + ", ".join(f"'echo{i}'" for i in range(70))
                          + "]:\n        subprocess.run([cmd, 'ci-box', 'job'])\n")
RP_LOOP_DICT_ARGV = ("import subprocess\ndef go():\n    for cmd in [" + ", ".join(f"{{'a': ['echo', '{i}']}}" for i in range(70))
                     + ", {'a': ['ssh', 'h', 'j']}]:\n        subprocess.run(cmd['a'])\n")
RP_COMP_SHADOW_BARE = ("from subprocess import run\nrunner = [run for run in [print]][0]\nrunner(['ssh', 'h', 'job'])\n")
RP_PROG_PARAM_SHADOW = ("import subprocess\nssh_prog = 'echo'\ndef go(ssh_prog):\n    subprocess.run([ssh_prog, 'ci-box', 'job'])\n"
                        "go('ssh')\n")
RP_DICT_ELEM_STORE = ("import subprocess\ncmd = {}\ncmd['a'] = ['ssh', 'h', 'job']\nsubprocess.run(cmd['a'])\n")
RP_DICT_ELEM_REBOUND = ("import subprocess\ncmd = {'a': ['docker', 'run', 'img']}\ncmd['a'] = ['echo', 'hi']\n"
                        "subprocess.run(cmd['a'])\n")
RP_LOOP_DICT_OTHER_KEY = ("import subprocess\ndef go():\n    for cmd in [{'a': ['echo', '0']}, {'b': ['ssh', 'h', 'j']}]:\n"
                          "        subprocess.run(cmd['a'])\n")


# fixtures where the BASE lint reports a site that is not a spawn, fixed on purpose (each is a GREEN case above, so
# the fix itself is gated)
# t_e9b7716d: the 5 Prism P1s on prism-router#597 still real at hermes-home main b9d8ad62
RP_DYN_POP = ("import subprocess\nrid = 'x'\nbase = {'ALLOC_RESERVATION': rid}\nchild = base.copy()\n"
              "key = 'ALLOC_RESERVATION'\nchild.pop(key)\nsubprocess.run(['docker', 'run', 'img'], env=child)\n")
RP_DYN_DEL = ("import subprocess\nrid = 'x'\nbase = {'ALLOC_RESERVATION': rid}\nchild = base\n"
              "key = 'ALLOC_RESERVATION'\ndel child[key]\nsubprocess.run(['docker', 'run', 'img'], env=base)\n")
RP_ANN_MODULE = "import subprocess\nresult: subprocess.check_output(['ssh', 'ci-box', 'job'])\n"
RP_ANN_FUTURE = "from __future__ import annotations\n" + RP_ANN_MODULE
RP_ANN_LOCAL = "import subprocess\ndef f():\n    result: subprocess.check_output(['ssh', 'ci-box', 'job'])\n"
# Prism b17d92ac9166: the annotation runs after the value is bound, so it sees the NEW binding
RP_ANN_AFTER_BIND = ("import subprocess\nrid = 'x'\nenv = dict(ALLOC_RESERVATION=rid)\n"
                     "env: subprocess.run(['docker', 'run', 'img'], env=env) = {}\n")
RP_ANN_AFTER_BIND_CTRL = ("import subprocess\nrid = 'x'\nenv = {}\n"
                          "env: subprocess.run(['docker', 'run', 'img'], env=env) = dict(ALLOC_RESERVATION=rid)\n")
# Prism 671505a2351e: a module/class annotation is deferred (PEP 649), so its env.update never runs
RP_ANN_DEFERRED_MOD = ("import subprocess\nenv = {}\nx: env.update(ALLOC_RESERVATION='r')\n"
                       "subprocess.run(['docker', 'run', 'img'], env=env)\n")
RP_ANN_DEFERRED_CLS = ("import subprocess\nclass C:\n    env = {}\n    x: env.update(ALLOC_RESERVATION='r')\n"
                       "    subprocess.run(['docker', 'run', 'img'], env=env)\n")
RP_TRY_BOTH = ("import subprocess\nrid = 'x'\ntry:\n    env = dict(ALLOC_RESERVATION=rid)\nexcept Exception:\n"
               "    env = dict(ALLOC_RESERVATION=rid)\nsubprocess.run(['docker', 'run', 'img'], env=env)\n")
RP_TRY_HANDLER_DROPS = RP_TRY_BOTH.replace("    env = dict(ALLOC_RESERVATION=rid)\nsubprocess",
                                           "    env = {}\nsubprocess")
# Prism ce7aa4b8a383: a break/continue in finally swallows the exception, so the state from the raise point (env
# emptied, reservation never restored) reaches the spawn after the loop
RP_FINALLY_BREAK = ("import subprocess\nenv = dict(ALLOC_RESERVATION='r')\nfor _ in [0]:\n    try:\n        env = {}\n"
                    "        int('bad')\n        env = dict(ALLOC_RESERVATION='r')\n    finally:\n        break\n"
                    "subprocess.run(['docker', 'run', 'img'], env=env)\n")
RP_FINALLY_CONTINUE = RP_FINALLY_BREAK.replace("        break\n", "        continue\n")
RP_FINALLY_INNER_BREAK = RP_FINALLY_BREAK.replace("        break\n", "        for y in []:\n            break\n")
# Prism b17d92ac9166: 18 nested try/finally whose entry states differ. The two-pass walk doubled per level
# (~800k visits, 12 s); past _FIN_SPLIT_DEPTH it is one pass per level. The popped reservation still reaches the
# spawn -> RED
RP_DEEP_FINALLY = "import subprocess\nenv = dict(ALLOC_RESERVATION='r')\n" + "".join(
    "    " * i + "try:\n" + "    " * (i + 1) + "env.pop('ALLOC_RESERVATION'); env.update(ALLOC_RESERVATION='r')\n"
    + "    " * i + "finally:\n" for i in range(18)) + "    " * 18 + "subprocess.run(['docker', 'run', 'img'], env=env)\n"
# t_9a579e40 (Prism df2c474d178a): a break/continue leaves the loop (or starts the next pass) from ITS state, not
# the body's end state; one leaving a try runs the finally on the way out
RP_LOOP_BREAK = ("import subprocess\nenv = dict(ALLOC_RESERVATION='r')\nfor x in [0, 1]:\n    env = {}\n"
                 "    if x:\n        break\n    env = dict(ALLOC_RESERVATION='r')\n"
                 "subprocess.run(['docker', 'run', 'img'], env=env)\n")
RP_LOOP_CONTINUE = RP_LOOP_BREAK.replace("        break\n", "        continue\n")
RP_LOOP_NO_EXIT = RP_LOOP_BREAK.replace("    if x:\n        break\n", "")
RP_TRY_BREAK = ("import subprocess\nenv = dict(ALLOC_RESERVATION='r')\nfor x in [0, 1]:\n    try:\n        env = {}\n"
                "        if x:\n            break\n        env = dict(ALLOC_RESERVATION='r')\n    finally:\n        pass\n"
                "subprocess.run(['docker', 'run', 'img'], env=env)\n")
RP_TRY_BREAK_FIN_RESTORES = ("import subprocess\nenv = dict(ALLOC_RESERVATION='r')\nfor x in [0, 1]:\n    env = {}\n"
                             "    try:\n        if x:\n            break\n    finally:\n"
                             "        env = dict(ALLOC_RESERVATION='r')\n"
                             "subprocess.run(['docker', 'run', 'img'], env=env)\n")
RP_WHILE_ELSE_BREAK = ("import subprocess\nenv = dict(ALLOC_RESERVATION='r')\nwhile True:\n    env = {}\n"
                       "    break\nelse:\n    env = dict(ALLOC_RESERVATION='r')\n"
                       "subprocess.run(['docker', 'run', 'img'], env=env)\n")
# t_9a579e40 (Prism 53bb2362809d / 96faa3a02853): a context manager's __exit__ may suppress an exception raised in
# the body, so the code after the `with` continues from that raise point's state
RP_WITH_SUPPRESS = ("import contextlib, subprocess\nenv = dict(ALLOC_RESERVATION='r')\n"
                    "with contextlib.suppress(ValueError):\n    env = {}\n    int('x')\n"
                    "    env = dict(ALLOC_RESERVATION='r')\nsubprocess.run(['docker', 'run', 'img'], env=env)\n")
RP_WITH_KEEPS = ("import contextlib, subprocess\nenv = dict(ALLOC_RESERVATION='r')\n"
                 "with contextlib.suppress(ValueError):\n    int('x')\nsubprocess.run(['docker', 'run', 'img'], env=env)\n")
RP_WITH_IN_LOOP_BREAK = ("import contextlib, subprocess\nenv = dict(ALLOC_RESERVATION='r')\nfor x in [0, 1]:\n"
                         "    with contextlib.suppress(ValueError):\n        env = {}\n        if x:\n            break\n"
                         "        env = dict(ALLOC_RESERVATION='r')\nsubprocess.run(['docker', 'run', 'img'], env=env)\n")
SH_CONT_TWO_SSH = '#!/usr/bin/env bash\nbash -c "ssh ci-box one; \\\nssh ci-box two"\n'
SH_CONT_SSH_DOCKER = "#!/usr/bin/env bash\nbash -c 'ssh ci-box job; \\\ndocker run image'\n"

# t_d365f4fd: argv bound in a function and spawned in a NESTED def (notes-sync-watch _look.once, voice-host-drift
# probe_host._run): the closure scope sees the enclosing function's argv bindings, minus the names it binds itself
CL_CLOSURE = ("import subprocess\n\ndef look(t):\n    argv = ['ssh', '-o', 'BatchMode=yes', t, 'job']\n"
              "    def once():\n        return subprocess.run(argv, capture_output=True)\n    return once()\n")
CL_STAR_CLOSURE = ("import subprocess\n\ndef look(t, wl):\n"
                   "    opts, cmd = (wl.ssh_opts(), wl.guard('x')) if wl else ([], 'x')\n"
                   "    argv = ['ssh', '-o', 'BatchMode=yes', *opts, t, cmd]\n"
                   "    def once():\n        return subprocess.run(argv, capture_output=True)\n    return retry(once)\n")
CL_CLOSURE_GATED = ("import os, subprocess\nimport alloc_client\n\ndef look(t, job):\n"
                    "    rid = alloc_client.admit('x', job_id=job).reservation_id\n    argv = ['ssh', t, 'job']\n"
                    "    def once():\n        return subprocess.run(argv, env={**os.environ, 'ALLOC_RESERVATION': rid})\n"
                    "    return once()\n")
CL_LOCAL_REBIND = ("import subprocess\n\ndef look(t):\n    argv = ['ssh', t, 'job']\n"
                   "    def once():\n        r = subprocess.run(argv)\n        argv = ['echo', 'hi']\n        return r\n"
                   "    def twice(argv):\n        return subprocess.run(argv)\n    return once(), twice(['echo'])\n")
CL_DICT_REBIND = ("import subprocess\ncfg = {}\n\ndef look(t):\n    cmds = cfg = {'a': ['ssh', t, 'job']}\n"
                  "    def once(cmds):\n        return subprocess.run(cmds['a'])\n"
                  "    def twice():\n        global cfg\n        return subprocess.run(cfg['a'])\n"
                  "    return once({'a': ['echo']}), twice()\n")
CL_CLASS_BODY = ("import subprocess\n\ndef outer():\n    class K:\n        argv = ['ssh', 'ci-box', 'job']\n"
                 "        def go(self):\n            return subprocess.run(argv)\n    return K\n")

# t_667c1690 command position: the shapes of the 27 false-positive allowlist rows t_6b69ae2c read (fleet-autodeploy,
# ci-runner-relay-common, prism-ingress, mba-backup-enumerate, boost-exit-check, dell-admin-install, autocommit,
# live-tree-git-maint, main-protection-proof, fleet-drift-watch, claude-cli-front-posture, claude-cli-forwarder,
# gbrain-deploy-parity, ha-mcp-alert, test-prism-requeue, test_lint_gateway_install_verbs, fleet-power-down). None is a
# spawn: GREEN with no rows.
CP_FP_SH = (
    "#!/usr/bin/env bash\n"
    "host_rows() {\n  local repo=\"$1\" n i alias ssh ssh_user owner co svc\n"
    "  while IFS='|' read -r alias ssh ssh_user owner co svc; do :; done\n"
    "  IFS='|' read -r ssh su ow co <<< \"$probe\"\n}\n"
    "if [ \"$transport\" = ssh ] && [ \"$absence\" = required ]; then :; fi\n"
    "\"$NOTIFY\" --send \"backup enumeration FAILED (ssh rc=$rc as ${SSH_USER}). Runbook residual still open.\"\n"
    "\"$NOTIFY\" --send \"worker OUTLIVED the sync (watchdog couldn't see exit). Kill it: ssh root@10.0.0.9 then "
    "temp-cron 'systemd-run /tmp/x.sh' as root.\"\n"
    "else echo \"dell: FAIL (pinned ssh -l $DUSER $DELL)\"; rc=2; fi\n"
    "why=\"$why a stale ControlMaster holding the port: ssh -O exit <host>)\"\n"
    "export GIT_SSH_COMMAND=\"ssh -o BatchMode=yes\"\n"
    "GIT_SSH_COMMAND=\"ssh -o BatchMode=yes -o ConnectTimeout=15\" \\\n  git -C \"$D\" fetch -q origin\n"
    "ssh_push(){ env -u GIT_CONFIG_COUNT GIT_SSH_COMMAND=\"ssh -o BatchMode=yes\" git push \"git@github.com:$R.git\" \"$1\"; }\n"
    "python3 - \"$HOST\" <<'PY' || { echo \"REFUSED: $HOST is not an ssh row\" >&2; exit 2; }\n"
    "ssh = h.get(\"ssh\") or \"LOCAL\"\nif ssh == \"LOCAL\":\n"
    "    print(\"ERR row %r host %r is not a plain ssh host/alias\" % (key, host)); sys.exit(0)\nPY\n"
    "if ! { systemctl reload ssh 2>/dev/null || systemctl reload sshd; }; then :; fi\n"
    "page --text \"Prism dead. Fix: launchctl kickstart -k gui/\\$(id -u)/$LABEL; check: curl x\"\n"
    "add \"serve pid $PID started early: running stale code; \\`launchctl kickstart -k gui/\\$(id -u)/x\\` to reload\"\n"
    "BODY=$'ha-mcp is down\\nRecovery: `ssh root@'\"$HAOS_HOST\"$' -p 22222 \\'ha apps restart x\\'`'\n"
    "ckeq \"T2 ssh targets pool-x9\" \"$(cat \"$SSH_CALLS\")\" \"host=pool-x9\"\n"
    "for v in 'hermes gateway install' \\\n         'ssh pool-x9-lan \"hermes gateway install\"'; do :; done\n"
    "if nc -z -G 3 \"$addr\" 22; then s=\"SSH UP\"; else s=\"ssh down\"; fi\n"
    "say \"  $addr: $s\"\n"
    "fatal() { echo \"$2\" >&2; exit \"$1\"; }\n"
    "st=\"$(cat /tmp/x)\" || fatal 3 \"cannot read the box lease on $H (ssh failed); refusing blind.\"\n"
    "echo \"    && p=\\$(ssh truenas_admin@10.0.0.9 grep ^X=. $D/f.env) && [ -n \\\"\\$p\\\" ] \\\\\"\n"
    "python3 -c 'print(\"%s UNREADABLE (ssh or probe failed)\" % n)'\n")
# ...and the real spawn shapes the rule must keep: 9 ungated ssh sites (a function of this file as a wrapper, `--`,
# a $VAR timeout, a multi-line $(ssh .., rsync -e, a helper variable run as a command, a check() script string,
# a sudo path, a `$(..)` inside a message)
CP_KEEP_SH = (
    "#!/usr/bin/env bash\n"
    "x() { \"$@\"; }\ncheck() { eval \"$2\"; }\n"
    "x ssh -o BatchMode=yes h1 job\n"
    "ledger_wrap --path a -- ssh -o BatchMode=yes h2 job\n"
    "\"$TIMEOUT_BIN\" 60 ssh -o BatchMode=yes h3 job\n"
    "out=\"$(ssh -o BatchMode=yes \"$h4\" \"\nuptime\")\"\n"
    "rsync -a -e \"ssh -i k\" src h5:dst\n"
    "SSH=\"ssh -o BatchMode=yes h6\"\n$SSH job\n"
    "check \"name\" \"ssh -o BatchMode=yes h7 job\"\n"
    "sudo /usr/bin/ssh -o BatchMode=yes h8 job\n"
    "echo \"load: $(ssh -o BatchMode=yes h9 cat /proc/loadavg)\"\n")
# t_667c1690 refusal gate (main-train-step.sh build_docker_argv)
RF_GATED = ('#!/usr/bin/env bash\nbuild() {\n  [ -n "${ALLOC_RESERVATION:-}" ] || { echo "no reservation" >&2; return 2; }\n'
            '  ARGV=(docker run --rm img)\n}\n')
RF_AFTER = ('#!/usr/bin/env bash\nbuild() {\n  ARGV=(docker run --rm img)\n'
            '  [ -n "${ALLOC_RESERVATION:-}" ] || { echo "no reservation" >&2; return 2; }\n}\n')
RF_NO_EXIT = ('#!/usr/bin/env bash\nbuild() {\n  [ -n "${ALLOC_RESERVATION:-}" ] || { echo "no reservation" >&2; }\n'
              '  ARGV=(docker run --rm img)\n}\n')
RF_OTHER_SCOPE = ('#!/usr/bin/env bash\n[ -n "${ALLOC_RESERVATION:-}" ] || { echo "no reservation" >&2; exit 2; }\n'
                  'build() {\n  ARGV=(docker run --rm img)\n}\n')
# t_667c1690 row classes
RC_PY_PROBE = "import subprocess\n\ndef _read(h):\n    return subprocess.run(['ssh', h, 'cat /proc/loadavg'], timeout=20)\n"
RC_PY_PROBE_UNBOUNDED = "import subprocess\n\ndef _read(h):\n    return subprocess.run(['ssh', h, 'cat /proc/loadavg'])\n"
RC_PY_PROBE_HELPER = ("import subprocess\n\ndef _run(argv):\n    return subprocess.run(argv, capture_output=True, timeout=30)\n\n"
                      "def probe(h):\n    return _run(['ssh', '-o', 'BatchMode=yes', h, 'job'])\n")
RC_PY_PROBE_REAPED = ("import subprocess\n\ndef stream(h):\n    proc = subprocess.Popen(['ssh', h, 'cat /x'], "
                      "stdout=subprocess.PIPE)\n    out, _ = proc.communicate(timeout=30)\n    return out\n")
RC_PY_PROBE_READ_WAIT = ("import subprocess\n\ndef stream(h):\n    proc = subprocess.Popen(['ssh', h, 'cat /x'], "
                         "stdout=subprocess.PIPE)\n    out = proc.stdout.read()\n    proc.wait(timeout=30)\n    return out\n")
RC_PY_PROBE_DOCKER = ("import subprocess\n\ndef _read(h):\n    subprocess.run(['ssh', h, 'cat /x'], timeout=5)\n"
                      "    subprocess.run(['docker', 'run', 'img'])\n")
RC_SH_PROBE = "#!/bin/bash\nread_host() {\n  timeout 20 ssh -o BatchMode=yes \"$1\" 'cat /proc/loadavg'\n}\n"
RC_SH_PROBE_CT = "#!/bin/bash\nread_host() {\n  ssh -o BatchMode=yes -o ConnectTimeout=8 \"$1\" 'cat /proc/loadavg'\n}\n"
RC_SH_PROBE_VAR = ("#!/bin/bash\nSSH_OPTS=(-o ConnectTimeout=10 -o BatchMode=yes)\nread_host() {\n"
                   "  ssh \"${SSH_OPTS[@]}\" \"$1\" 'cat /proc/loadavg'\n}\n")
RC_SH_PROBE_UNBOUNDED = "#!/bin/bash\nread_host() {\n  ssh -o BatchMode=yes \"$1\" 'cat /proc/loadavg'\n}\n"
RC_SH_CONTROL = "#!/bin/bash\nrestart() {\n  ssh -o BatchMode=yes \"$1\" 'sudo systemctl restart x'\n}\n"
NO_ROW_SH = "#!/bin/bash\ngo() {\n  ssh \"$1\" true\n}\n"
NO_ROW_SH_MIXED = "#!/bin/bash\ngo() {\n  ssh \"$1\" true\n  ssh \"$1\" 'python3 /x.py'\n}\n"
NO_ROW_CASES = (   # (remote command, lint rc with no row)
    ("test -d /x", 0), ("true", 0), ("id", 0), ("sha256sum /x", 0), ("test -e /x || test -e /y", 0),
    ("true >/dev/null 2>&1", 0), ("bash -c true", 1), ("python3 -c 1", 1), ("git status", 1), ("rm /x", 1),
    ("install /x /y", 1), ("hostname", 1), ("test -d /x && make", 1), ("true; bash /x", 1), ("true\nmake", 1),
    ("true | sh", 1), ("true > /x", 1), ("true >/dev/null make > /x", 1), ("test -n \"$(make)\"", 1), ("id `make`", 1),
    ("sha256sum <(make)", 1), ("test -e /x#1; make", 1), ("/tmp/true", 1), ("PATH=/tmp true", 1), ("sudo id", 1),
    ("true & make", 1))
NO_ROW_ARGS = (   # (local shell words after the host, lint rc with no row): what ssh joins into the remote command
    ("true '>' /x", 1), ("true \">\" /x", 1), ("true \\> /x", 1), ("true '&&' make", 1), ("true ';' make", 1),
    ("true \\; make", 1), ("true '|' sh", 1), ("true >/dev/null ';' make", 1), ("true 2>&1 ';' make", 1),
    ("true >/dev/null 2>&1 &", 1), ("test -d /x", 0), ("test -d /x '||' true", 0), ("test -d /x >/dev/null 2>&1", 0),
    ("true >\"$log\"", 0), ("true && make", 0), ("< <(true) pwd", 1), ("< <(true; id) pwd", 1), ("> >(true) pwd", 1),
    ("true > $(mktemp) ';' make", 1), ("true >| /dev/null ';' make", 1), ("true <<<\"$(x)\"", 0))
RC_SH_CONTROL_PICK = ("#!/bin/bash\nrestart() {\n  h=$(pick_host ci)\n  ssh -o BatchMode=yes \"$h\" 'sudo systemctl restart x'\n"
                      "}\n")
RC_PY_CONTROL_PICK = ("import subprocess\n\ndef go(pool):\n    h = choose_host(pool)\n"
                      "    subprocess.run(['ssh', h, 'sudo systemctl restart x'])\n")
RC_PY_CONTROL_ALLOC = ("import subprocess\nimport alloc_client\n\ndef go(job):\n    d = alloc_client.place('x', job)\n"
                       "    subprocess.run(['ssh', d, 'sudo systemctl restart x'])\n")
RC_SH_CONTROL_DOCKER = ("#!/bin/bash\nrestart() {\n  ssh -o BatchMode=yes \"$1\" 'sudo systemctl restart x'\n"
                        "  docker run --rm img\n}\n")
RC_SD_PY = ("import subprocess\nHOST = 'pool-x9'\n\ndef ssh(cmd, host=HOST):\n"
            "    return subprocess.run(['ssh', host, 'bash -s'], input=open('x-restore-drill-remote.sh').read())\n")
RC_SD_REMOTE = "#!/bin/bash\ndocker run --rm img\n"
RC_SD_REG = '{"lanes": {"a": {"drill_max_age_why": "the drill is x-restore-drill (cron 1)"}}}'
RC_SD_PICK = ("import subprocess\n\ndef ssh(cmd):\n    h = pick_host('drill')\n"
              "    return subprocess.run(['ssh', h, cmd])\n")
# Apollo 13:05 on t_667c1690: a class with no expiry is EARNED at the site. The two constructed misses first.
RC_MISS_DETACH = "#!/bin/bash\nrun() {\n  ssh -o ConnectTimeout=10 \"$1\" 'nohup python3 train.py --epochs 500 &'\n}\n"
RC_MISS_DETACH_T = "#!/bin/bash\nrun() {\n  timeout 60 ssh -o BatchMode=yes \"$1\" 'nohup python3 train.py --epochs 500 &'\n}\n"
RC_MISS_BUILD = "#!/bin/bash\nbuild() {\n  ssh pool-x9 'make -j32 all'\n}\n"
RC_SH_PROBE_LONG = "#!/bin/bash\nread_host() {\n  timeout 600 ssh -o BatchMode=yes \"$1\" 'cat /proc/loadavg'\n}\n"
RC_SH_PROBE_HIDDEN = "#!/bin/bash\nread_host() {\n  timeout 20 ssh -o BatchMode=yes \"$1\" \"$cmd\"\n}\n"
RC_SH_PROBE_LOCAL_BG = "#!/bin/bash\nread_host() {\n  timeout 20 ssh -o BatchMode=yes \"$1\" 'cat /x' &\n}\n"
RC_SH_PROBE_SETSID = "#!/bin/bash\nread_host() {\n  timeout 20 ssh -o BatchMode=yes \"$1\" 'setsid ./job'\n}\n"
RC_PY_PROBE_LONG = "import subprocess\n\ndef _read(h):\n    return subprocess.run(['ssh', h, 'cat /x'], timeout=900)\n"
RC_PY_PROBE_PARAM = ("import subprocess\n\ndef _read(h, timeout):\n"
                     "    return subprocess.run(['ssh', h, 'cat /x'], timeout=timeout)\n")
RC_PY_PROBE_DEFAULT = ("import subprocess\nLIMIT = 45\n\ndef _read(h):\n    remote = f'cat /srv/{h}.json'\n"
                       "    return subprocess.run(['ssh', '-o', 'BatchMode=yes', h, remote], timeout=LIMIT)\n")
RC_PY_PROBE_HIDDEN = "import subprocess\n\ndef _read(h, cmd):\n    return subprocess.run(['ssh', h, cmd], timeout=20)\n"
RC_PY_PROBE_DOCKER_D = ("import subprocess\n\ndef _read(h):\n"
                        "    return subprocess.run(['ssh', h, 'docker run -d img'], timeout=20)\n")
RC_SH_CONTROL_DOCKER_OK = ("#!/bin/bash\nrestart() {\n  ssh -o BatchMode=yes \"$1\" 'docker restart web && docker logs --tail 5 web "
                           "| tail -3 || true'\n}\n")
RC_SH_CONTROL_DOCKER_RUN = "#!/bin/bash\nrestart() {\n  ssh -o BatchMode=yes \"$1\" 'docker run --rm img'\n}\n"
RC_SH_CONTROL_HIDDEN = "#!/bin/bash\nrestart() {\n  ssh -o BatchMode=yes \"$1\" \"$@\"\n}\n"
RC_PY_CONTROL = ("import subprocess\n\ndef restart(h, unit):\n"
                 "    subprocess.run(['ssh', h, 'sudo systemctl restart ' + unit], timeout=30)\n")
RC_PY_CONTROL_PIPE = "import subprocess\n\ndef go(h):\n    subprocess.run(['ssh', h, 'bash -s'], input='make all')\n"
# exec wrappers are transparent for command position (flock -n /tmp/l ssh host job counts on main and here)
CP_WRAP_SH = ("#!/bin/bash\nretry() { local n=0; until \"$@\"; do n=$((n+1)); [ $n -lt 3 ] || return 1; done; }\n"
              "flock -n /tmp/l ssh -o BatchMode=yes h1 job\n"
              "taskset -c 0-3 ssh -o BatchMode=yes h2 job\n"
              "chrt -i 0 ssh -o BatchMode=yes h3 job\n"
              "/usr/bin/flock -w 5 /tmp/l nice -n 10 ssh -o BatchMode=yes h4 job\n"
              "retry ssh -o BatchMode=yes h5 job\n")
PH_HELP = ("#!/bin/sh\nif [ \"$u\" != 0 ]; then\n    cat >&2 <<EOF\nDon't use --user $u. Start as root:\n\n"
           "    docker run -e PUID=\\$(id -u) -e PGID=\\$(id -g) ...\nEOF\n    exit 1\nfi\n")
FH_SSH = "import subprocess\n\n\ndef ask(cmd):\n    subprocess.run(['ssh', 'nas', cmd])\n"
FH_PICK = "import subprocess\n\n\ndef ask(cmd):\n    subprocess.run(['ssh', choose_host(), cmd])\n"
FH_UNIT = "#!/bin/bash\nsystemd-run --unit=census /bin/bash ./census.sh loop\n"
FH_WHY = "lists the backup folders of the NAS; the folders are only there"
CJ_SH = "#!/bin/bash\nsmoke() {\n  docker run --rm img true\n}\n"
CJ_WF = "jobs:\n  a:\n    steps:\n      - run: scripts/ci/smoke.sh img\n"
CJ_STEP = "jobs:\n  a:\n    steps:\n      "
CJ_ACTION = "runs:\n  steps:\n    - run: |\n        set -eu\n        python3 scripts/ci/build.py --x\n"
CJ_HOP = {"scripts/ci/smoke.sh": CJ_SH, "scripts/ci/pack.sh": "#!/bin/bash\n. \"$HERE/smoke.sh\"\n",
          "scripts/ci/build.py": "CMD = ['bash', 'scripts/ci/pack.sh']\n", ".github/actions/b/action.yml": CJ_ACTION}
CJ_PATHS = "on:\n  push:\n    paths:\n      - scripts/ci/smoke.sh\n# run: scripts/ci/smoke.sh\nkey: ${{ hashFiles('a', 'scripts/ci/smoke.sh') }}\n"
CJ_KEY = ("jobs:\n  a:\n    steps:\n      - run: echo ${{ hashFiles('scripts/ci/smoke.sh') }}\n      - uses: actions/cache@v4\n"
          "        with:\n          key: ${{ hashFiles('scripts/ci/smoke.sh') }}\n          path: |\n            scripts/ci/smoke.sh\n")
CJ_PY = "import subprocess\n\ndef smoke():\n    subprocess.run(['docker', 'run', 'img'])\n"
AS_RELEASE = "import subprocess\n\ndef dispatch_desktop_build(tag):\n    subprocess.run(['gh', 'workflow', 'run', 'x.yml'])\n"
RC_OWN_ALLOC = "import subprocess\nimport ci_authority\n\ndef ssh(alias, script):\n    return subprocess.run(['ssh', alias, script])\n"
RC_OWN_ALLOC_NONE = "import subprocess\n\ndef ssh(alias, script):\n    return subprocess.run(['ssh', alias, script])\n"
# t_6e5d04b6: detach forms the timeout does not bound (ssh -f backgrounds the client; at / batch queue the job)
RC_SH_PROBE_FORK = "#!/bin/bash\nread_host() {\n  timeout 60 ssh -f \"$1\" 'python3 train.py --epochs 500'\n}\n"
RC_SH_PROBE_FORK_GROUP = "#!/bin/bash\nread_host() {\n  timeout 60 ssh -qfT \"$1\" 'python3 train.py'\n}\n"
RC_SH_PROBE_FORK_OPT = ("#!/bin/bash\nread_host() {\n  timeout 60 ssh -o ForkAfterAuthentication=yes \"$1\" "
                        "'python3 train.py'\n}\n")
RC_SH_PROBE_AT = "#!/bin/bash\nread_host() {\n  timeout 60 ssh \"$1\" 'echo \"python3 train.py\" | at now'\n}\n"
RC_SH_PROBE_BATCH = "#!/bin/bash\nread_host() {\n  timeout 60 ssh \"$1\" 'batch < /tmp/job.sh'\n}\n"
RC_PY_PROBE_FORK = "import subprocess\n\ndef _read(h):\n    return subprocess.run(['ssh', '-f', h, 'python3 t.py'], timeout=20)\n"
RC_SH_PROBE_NOFORK = ("#!/bin/bash\nread_host() {\n  timeout 20 ssh -p 2222 -F /etc/cfg -o ForkAfterAuthentication=no "
                      "\"$1\" 'cat /proc/loadavg; date'\n}\n")
# t_6e5d04b6: a function that hands its argument to `<runner> -c` behind another command word is an exec wrapper
CP_BASHC_SH = ("#!/bin/bash\nin_guest() { \"$ORB\" -m \"$GUEST\" -u root bash -c \"$1\"; }\n"
               "run_sh() { /usr/bin/env sh -c \"$@\"; }\n"
               "in_guest \"ssh pool-x9 job\"\nrun_sh \"ssh pool-x9 job2\"\n")

# t_c0c32993: what the lint can see. A helper's command / bound is what EVERY caller in the file hands it.
_SV_SSH = ("import subprocess\n\ndef _ssh(h, cmd, timeout=20):\n"
           "    return subprocess.run(['ssh', '-o', 'BatchMode=yes', h, cmd], timeout=timeout)\n\n")
SV_CALLERS = _SV_SSH + "def a(h):\n    return _ssh(h, 'cat /x')\n\ndef b(h, n):\n    return _ssh(h, 'tail -n %d /y' % n, timeout=60)\n"
SV_CALLER_HIDDEN = SV_CALLERS + "\ndef c(h, cmd):\n    return _ssh(h, cmd)\n"
SV_CALLER_DETACH = SV_CALLERS + "\ndef c(h):\n    return _ssh(h, 'nohup python3 train.py &')\n"
SV_CALLER_LONG = SV_CALLERS + "\ndef c(h):\n    return _ssh(h, 'cat /z', timeout=900)\n"
SV_CALLER_NOBOUND = SV_CALLERS + "\ndef c(h):\n    return _ssh(h, 'cat /z', timeout=None)\n"
SV_AS_VALUE = SV_CALLERS + "\ndef c(h, runner=None):\n    return (runner or _ssh)(h, input())\n"
SV_ARMS = ("import subprocess\n\ndef _read(h, extra):\n    argv = ['sh', '-c', 'cat /x'] if h is None else ['ssh', h, 'cat /x']\n"
           "    return subprocess.run(argv, timeout=20)\n")
SV_ARM_HIDDEN = SV_ARMS.replace("['ssh', h, 'cat /x']", "['ssh', h, extra]")
SV_LOOP = ("import subprocess\n\ndef _read(h, cmds):\n    cmd = 'cat /x'\n    for cmd in cmds:\n"
           "        subprocess.run(['ssh', h, cmd], timeout=20)\n")
SV_CHANGED = ("import subprocess\n\ndef _read(h, more):\n    argv = ['ssh', h, 'cat /x']\n    argv[2] = more\n"
              "    subprocess.run(argv, timeout=20)\n")
SV_STR_ADD = ("import shlex\nimport subprocess\n\nSRC = 'print(1)'\n\ndef _prog():\n    return 'X = 1; ' + SRC\n\n"
              "def _read(h):\n    subprocess.run(['ssh', h, 'python3 -c ' + shlex.quote(_prog())], timeout=20)\n")
SV_MIN = "import subprocess\n\ndef _read(h):\n    return subprocess.run(['ssh', h['a'], 'cat /x'], timeout=min(300, h['t'] + 15))\n"
SV_MIN_UNREAD = SV_MIN.replace("min(300, ", "min(h['u'], ")
SV_SH_LINES = "#!/bin/bash\nread_host() {\n  out=$(timeout 60 ssh -o BatchMode=yes \"$1\" '\nn=$(ls /x | wc -l)\necho \"$n\"\n')\n}\n"
SV_SH_LINES_DETACH = SV_SH_LINES.replace("echo \"$n\"", "nohup ./job.sh &")


def _hid_py(expr: str, pre: str = "") -> str:
    return (f"import os\nimport subprocess\n\nT = '__CMD__'\n\ndef _read(h, c, d=None):\n    {pre or 'pass'}\n"
            f"    return subprocess.run(['ssh', h, {expr}], timeout=20)\n")


def _hid_sh(rem: str) -> str:
    return f"#!/bin/bash\nread_host() {{\n  out=$(timeout 20 ssh -o BatchMode=yes \"$1\" {rem})\n}}\n"


# (what the site hides, source, 1 red / 0 green): a command word or a detach the lint must not pass unseen (review B4)
SV_HIDDEN = [
    ("'%s' % cmd", _hid_py("'%s' % c"), 1),
    ("'%s %s' % (cmd, arg)", _hid_py("'%s %s' % (c, d)"), 1),
    ("'%s %s' % pair", _hid_py("'%s %s' % p", "p = ('cat', c)"), 1),
    ("'{0}'.format(cmd)", _hid_py("'{0}'.format(c)"), 1),
    ("'{}'.format(cmd)", _hid_py("'{}'.format(c)"), 1),
    ("'{cmd}'.format(cmd=cmd)", _hid_py("'{cmd}'.format(cmd=c)"), 1),
    ("'{c:{w}}'.format(..), a nested spec", _hid_py("'{c:{w}}'.format(c=c, w=9)"), 1),
    ("'%s job' % 'nohup'", _hid_py("'%s job' % 'nohup'"), 1),
    ("'{} job'.format('nohup')", _hid_py("'{} job'.format('nohup')"), 1),
    ("'X job'.replace('X', 'nohup')", _hid_py("'X job'.replace('X', 'nohup')"), 1),
    ("T.replace('__CMD__', cmd)", _hid_py("T.replace('__CMD__', c)"), 1),
    ("'cat /x'.replace(cmd, 'y')", _hid_py("'cat /x'.replace(c, 'y')"), 1),
    ("'#xcat /x'.strip('#')", _hid_py("'#xcat /x'.strip('#')"), 1),
    ("os.environ.get('C', 'cat /x')", _hid_py("os.environ.get('C', 'cat /x')"), 1),
    ("one arm f'{cmd}'", _hid_py("'cat /x' if d else f'{c}'"), 1),
    ("('' if d else 'echo ') + cmd", _hid_py("('' if d else 'echo ') + c"), 1),
    ("f'K=1 {cmd}'", _hid_py("f'K=1 {c}'"), 1),
    ("f'sudo -n {cmd}'", _hid_py("f'sudo -n {c}'"), 1),
    ("'cat %s' % path", _hid_py("'cat %s' % c"), 0),
    ("'{} {}'.format('cat', path)", _hid_py("'{} {}'.format('cat', c)"), 0),
    ("'%spython3 - %s' % ('sudo -n ' or '', arg)", _hid_py("'%spython3 - %s' % (p, d)", "p = 'sudo -n ' if c else ''"), 0),
    ("'cat __CMD__'.replace('__CMD__', path)", _hid_py("'cat __CMD__'.replace('__CMD__', c)"), 0),
    ("sh: K=$(cat /x); $CMD", _hid_sh("'K=$(cat /x); $CMD'"), 1),
    ("sh: K=$(cat /x) $CMD", _hid_sh('"K=$(cat /x) $CMD"'), 1),
    ("sh: K=$CMD; \\$K", _hid_sh('"K=$CMD; \\$K"'), 1),
    ("sh: K=$($CMD)", _hid_sh("'K=$($CMD); echo \"$K\"'"), 1),
    ("sh: sudo -S timeout 9 $1", _hid_sh('"sudo -S timeout 9 $1"'), 1),
    ("sh: K=$(cat /x); echo $K", _hid_sh("'K=$(cat /x); echo \"$K\"'"), 0),
    ("sh: P=/opt/x; $P/bin/show", _hid_sh("'P=/opt/x; $P/bin/show'"), 0),
    ("sh: sudo -n timeout 9 cat $1", _hid_sh('"sudo -n timeout 9 cat $1"'), 0),
]


def selftest() -> int:
    """Every fixture tree lives under ONE scratch dir that is removed on every exit path (t_fcb77485: the hourly
    selftest left ~200 spawn-site-* dirs per run in $TMPDIR; nothing reads them after the run)."""
    scratch = Path(tempfile.mkdtemp(prefix="spawn-site-"))
    try:
        return _selftest(scratch)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _selftest(scratch: Path) -> int:
    today = dt.date(2026, 10, 15)

    def tree(files: dict[str, str], rows: list | None) -> Path:
        d = Path(tempfile.mkdtemp(prefix="spawn-site-", dir=scratch))
        for n, b in files.items():
            (d / n).parent.mkdir(parents=True, exist_ok=True)
            (d / n).write_text(b)
        if rows is not None:
            (d / "fleet").mkdir(exist_ok=True)
            (d / ALLOWLIST).write_text(json.dumps({"sites": rows}))
        return d

    def row(p, s, k, n=1, exp="2027-01-15"):
        return {"path": p, "scope": s, "kind": k, "count": n, "reason": "fixture", "expires": exp}

    def crow(p, s, k, cls, n=1):
        return {"path": p, "scope": s, "kind": k, "count": n, "reason": "fixture: " + cls, "class": cls}

    def frow(p, s, k, why):
        return {**crow(p, s, k, "fixed-host"), "reason": why}

    cases = [
        ("S6: empty scan root is RED", {}, [], 1),
        ("planted ungated docker run on a fleet host is RED", {"pool.sh": UNGATED_DOCKER}, [], 1),
        ("ungated python ssh spawn is RED", {"go.py": UNGATED_PY_SSH}, [], 1),
        ("ssh via a *ssh* helper (`_ssh_cmd() + [...]`) is RED", {"h.py": HELPER_SSH}, [], 1),
        ("ssh_cmd to a fleet, unread or look-alike destination is RED, each counted", {"h.py": SSH_CMD_FLEET},
         [{"path": "h.py", "scope": "<module>", "kind": "ssh", "count": 2, "reason": "r", "expires": "2099-01-01"}], 1),
        ("pool shape: docker-run script handed to ssh() is RED", {"p.py": POOL_SHAPE}, [], 1),
        ("CI runner mint (generate-jitconfig via a built argv) is RED", {"m.py": RUNNER_MINT}, [], 1),
        ("Prism r1: argv via args= keyword is RED", {"k.py": PR1_KW_ARGS}, [], 1),
        ("Prism r1: runner-mint endpoint after the 4th token is RED", {"e.py": PR1_LATE_ENDPOINT}, [], 1),
        ("Prism r1: second mint in an allowlisted function is RED", {"m.py": PR1_TWO_MINTS},
         [row("m.py", "Gh.jit", "runner-mint")], 1),
        ("Prism r1: spawn in a class body is RED", {"c.py": PR1_CLASS_BODY}, [], 1),
        ("Prism r2: `env -u ALLOC_RESERVATION` mention is RED, not proof", {"u.py": PR2_ENV_U_MENTION}, [], 1),
        ("Prism r2: env={'ALLOC_RESERVATION': rid} dict literal is GREEN", {"g.py": PR2_DICT_ENV}, [], 0),
        ("Prism r3: {'NOTE': 'ALLOC_RESERVATION'} value is RED, not an env", {"n.py": PR3_NOTE_DICT}, [], 1),
        ("Prism r3: admit AFTER the spawn on one line is RED", {"l.sh": PR3_LATE_ADMIT_SH}, [], 1),
        ("Prism r3: prefix-assignment admit on the spawn is GREEN", {"p.sh": PR3_PREFIX_ADMIT_SH}, [], 0),
        ("Prism r1: spawn in a lambda is RED", {"l.py": PR1_LAMBDA}, [], 1),
        ("Prism r1: two docker runs on one line vs count 1 is RED", {"t.sh": PR1_TWO_ON_LINE},
         [row("t.sh", "start", "docker-run")], 1),
        ("Prism r1: argv bound to a local name (cmd = [...]) is RED", {"v.py": PR1_LOCAL_ARGV}, [], 1),
        ("Prism r1: bare run() from `from subprocess import run` is RED", {"b.py": PR1_BARE_RUN}, [], 1),
        ("Prism r1: exec-style create_subprocess_exec/os.execvp is RED (2 sites)", {"x.py": PR1_EXEC_STYLE},
         [row("x.py", "go", "docker-run")], 1),
        ("Prism r1: exec-style both allowlisted is GREEN", {"x.py": PR1_EXEC_STYLE},
         [row("x.py", "go", "docker-run"), row("x.py", "go2", "ssh")], 0),
        ("Prism r1: Starred module-level argv is RED", {"s.py": PR1_STARRED}, [], 1),
        ("Prism r2: ALLOC_RESERVATION set AFTER the spawn does not gate -> RED", {"f.py": PR2_LATE_ENV}, [], 1),
        ("Prism r2: await create_subprocess_exec('docker','run',...) is RED", {"a.py": PR2_ASYNC}, [], 1),
        ("Prism r2: printf ... | ssh h 'docker run' is RED", {"p.sh": PR2_PRINTF_PIPE}, [], 1),
        ("Prism r2: echo \"$(ssh h ...)\" is RED", {"e.sh": PR2_ECHO_SUBST}, [], 1),
        ("admit in ANOTHER function does not gate (same-scope rule) -> RED", {"a.py": ADMIT_ELSEWHERE}, [], 1),
        ("bash ALLOC_RESERVATION from alloc-admit in scope is GREEN", {"pool.sh": GATED_DOCKER}, [], 0),
        *((f"t_b812e37e: ci-job {what} is {'RED' if rc else 'GREEN'}", files,
           [crow("scripts/ci/smoke.sh", "smoke", "docker-run", "ci-job")], rc) for what, files, rc in (
            ("script a workflow runs", {"scripts/ci/smoke.sh": CJ_SH, ".github/workflows/w.yml": CJ_WF}, 0),
            ("script an action reaches through two scripts beside it", CJ_HOP, 0),
            ("script no workflow runs", {"scripts/ci/smoke.sh": CJ_SH, ".github/workflows/w.yml": "jobs: {}\n"}, 1),
            ("script only a path filter, a comment and hashFiles name",
             {"scripts/ci/smoke.sh": CJ_SH, ".github/workflows/w.yml": CJ_PATHS}, 1),
            ("script only a cache step names", {"scripts/ci/smoke.sh": CJ_SH, ".github/workflows/w.yml": CJ_KEY}, 1),
            ("container on another docker host", {"scripts/ci/smoke.sh": CJ_SH.replace("  docker", "  DOCKER_HOST=$h docker"),
                                                  ".github/workflows/w.yml": CJ_WF}, 1))),
        *((f"t_b812e37e: ci-job python argv {opt or 'with no docker option'} is {'RED' if rc else 'GREEN'}",
           {"scripts/ci/smoke.py": CJ_PY.replace("'run'", opt + "'run'"),
            ".github/workflows/w.yml": CJ_WF.replace("scripts/ci/smoke.sh", "python3 scripts/ci/smoke.py")},
           [crow("scripts/ci/smoke.py", "smoke", "docker-run", "ci-job")], rc) for opt, rc in (
            ("", 0), ("'--debug', ", 0), ("'--host', 'tcp://b:2375', ", 1), ("'-H=tcp://b:2375', ", 1), ("'--debug', '-H', h, ", 1),
            # Prism a30af80e51fa: an option with an operand before the host flag hid it
            ("'--log-level', 'info', ", 0), ("'--log-level', 'info', '--host', 'ssh://b', ", 1), ("'-l', lv(a, b), '-c', 'b', ", 1))),
        *((f"t_b812e37e: ci-job shell `{run.strip()}` is {'RED' if rc else 'GREEN'}",
           {"scripts/ci/smoke.sh": CJ_SH.replace("docker run --rm img true", run), ".github/workflows/w.yml": CJ_WF},
           [crow("scripts/ci/smoke.sh", "smoke", "docker-run", "ci-job")], rc) for run, rc in (
            ("docker --log-level info run img", 0), ("docker --log-level info --host ssh://b run img", 1),
            ("docker --log-level \"$L V\" -Hssh://b run img", 1), ("docker -l info \\\n    --context b run img", 1),
            # Prism 36f73fcbffc4: docker has to be the command itself
            ("sudo -E docker run img", 0), ("id=$(docker run -d img)", 0), ("ssh pool-box 'docker run img'", 1),
            ("$SSH pool-box docker run img", 1), ("$SSH pool-box bash <<EOF\ndocker run img\nEOF", 1))),
        *((f"t_b812e37e: ci-job python `{call}` is {'RED' if rc else 'GREEN'}",
           {"scripts/ci/smoke.py": CJ_PY.replace("['docker', 'run', 'img']", call),
            ".github/workflows/w.yml": CJ_WF.replace("scripts/ci/smoke.sh", "python3 scripts/ci/smoke.py")},
           [crow("scripts/ci/smoke.py", "smoke", "docker-run", "ci-job")], rc) for call, rc in (
            ("'docker run --rm img', shell=True", 0), ('"ssh pool-box \'docker run --rm img\'", shell=True', 1),
            ("f'{SSH} pool-box docker run img', shell=True", 1))),
        # Prism 2e10306bb1b8: only a command of a real step runs the script
        *((f"t_b812e37e: ci-job workflow with {what} is {'RED' if rc else 'GREEN'}",
           {"scripts/ci/smoke.sh": CJ_SH, ".github/workflows/w.yml": CJ_STEP + step},
           [crow("scripts/ci/smoke.sh", "smoke", "docker-run", "ci-job")], rc) for what, step, rc in (
            ("the script in a trailing comment", "- run: echo skipped # bash scripts/ci/smoke.sh\n", 1),
            ("the script in a trailing comment of a block", "- run: |\n          echo skipped  # bash scripts/ci/smoke.sh\n", 1),
            ("an env key named run", "- env:\n          run: scripts/ci/smoke.sh\n        run: echo no\n", 1),
            ("a run: line inside another step's text", "- with:\n          script: |\n            run: scripts/ci/smoke.sh\n", 1),
            ("the script as an argument of echo", "- run: echo bash scripts/ci/smoke.sh\n", 1),
            ("a syntax check only", "- run: bash -n scripts/ci/smoke.sh\n", 1),
            ("a named step and a pipe", "- name: x  # y\n        run: |  # z\n          set -eu\n          if ! bash scripts/ci/smoke.sh | tee log; then exit 1; fi\n", 0),
            ("a quoted run", "- run: \"X=1 ./scripts/ci/smoke.sh a\"  # y\n", 0),
            ("a folded run", "- run: >-\n          scripts/ci/smoke.sh\n          a\n", 0))),
        ("t_b812e37e: ci-job function that also uses ssh is RED",
         {"scripts/ci/smoke.sh": CJ_SH.replace("}", "  ssh pool-x9 'make all'\n}"), ".github/workflows/w.yml": CJ_WF},
         [crow("scripts/ci/smoke.sh", "smoke", "docker-run", "ci-job"), row("scripts/ci/smoke.sh", "smoke", "ssh")], 1),
        ("t_b812e37e: a ci-job row of kind ssh is RED", {"scripts/ci/go.py": UNGATED_PY_SSH},
         [crow("scripts/ci/go.py", "go", "ssh", "ci-job")], 1),
        ("t_b812e37e: a site of ALLOWED_SITES needs no row", {"scripts/release.py": AS_RELEASE}, [], 0),
        ("t_b812e37e: the same call under another name is RED",
         {"scripts/release.py": AS_RELEASE.replace("dispatch_desktop_build", "other")}, [], 1),
        ("python alloc_client.admit -> env ALLOC_RESERVATION is GREEN", {"go.py": GATED_PY}, [], 0),
        ("r3: argv rebound AFTER the spawn does not hide it (cmd = ['echo']) -> RED", {"l.py": PR3_LATE_ARGV}, [], 1),
        ("r3: env carrying ALLOC_RESERVATION then env = {} does not gate -> RED", {"o.py": PR3_ENV_OVERWRITE}, [], 1),
        ("r3: env = {'ALLOC_RESERVATION': rid} then env = {} does not gate -> RED", {"o.py": PR3_ENV_DICT_OVERWRITE},
         [], 1),
        ("r3: env = dict(env, ...) keeps the reservation -> GREEN", {"g.py": PR3_ENV_COPY_GATED}, [], 0),
        ("r3: `docker \\` + `run img` on the next line is RED", {"c.sh": PR3_CONTINUATION}, [], 1),
        ("r4: `ssh h job; ALLOC_RESERVATION=$(alloc-admit)` (gate after) is RED", {"o.sh": PR3_GATE_AFTER}, [], 1),
        ("r4: `ALLOC_RESERVATION=$(alloc-admit); ssh h job` (gate before) is GREEN", {"o.sh": PR3_GATE_BEFORE}, [], 0),
        ("r4: docker --host X run (argv) is RED", {"d.py": PR3_DOCKER_GLOBAL_PY}, [], 1),
        ("r4: docker --host X run (shell) is RED", {"d.sh": PR3_DOCKER_GLOBAL_SH}, [], 1),
        ("r4: docker --host X run, both allowlisted is GREEN", {"d.py": PR3_DOCKER_GLOBAL_PY, "d.sh": PR3_DOCKER_GLOBAL_SH},
         [row("d.py", "go", "docker-run"), row("d.sh", "start", "docker-run")], 0),
        ("#4330 r1: a selected key ({'PATH': env['PATH']}) carries no reservation -> RED",
         {"s.py": PR5_SELECTIVE_COPY}, [], 1),
        ("#4330 r1: {**env, ...} keeps the reservation -> GREEN", {"s.py": PR5_SPREAD_COPY_GATED}, [], 0),
        ("#4330 r1: script = script + '...' keeps the docker-run fact -> RED", {"c.py": PR5_SELF_CONCAT}, [], 1),
        ("#4330 r1: heredoc body ending in `\\` does not swallow EOF; ssh after it is RED",
         {"h.sh": PR5_HEREDOC_TAIL}, [], 1),
        ("#4330 r1: unquoted heredoc body folds `docker \\` + `run` (bash semantics): unallowlisted docker-run RED",
         {"u.sh": PR5_HEREDOC_UNQUOTED}, [row("u.sh", "<top>", "ssh")], 1),
        ("#4330 r2: env.copy() then .pop('ALLOC_RESERVATION') does not gate -> RED", {"p.py": PR6_POP}, [], 1),
        ("#4330 r2: `echo ready \\ ` (backslash-space) does not swallow the next ssh -> RED",
         {"b.sh": PR6_BS_SPACE}, [], 1),
        ("#4330 r2: loop-carried docker script reaches client.ssh -> RED", {"l.py": PR6_LOOP_DOCKER}, [], 1),
        ("#4330 r2: loop-carried argv (cmd rebound to ssh later in the body) -> RED", {"l.py": PR6_LOOP_ARGV}, [], 1),
        ("#4330 r2: X=$(ssh ... \\ host) counts once (count 1 is GREEN)", {"s.sh": PR6_SUBST_ONCE},
         [row("s.sh", "<top>", "ssh")], 0),
        ("#4330 r2: conditional rebinding keeps the docker fact -> RED", {"c.py": PR6_COND_REBIND}, [], 1),
        ("#4330 r2: reservation bound on only one branch does not gate -> RED", {"g.py": PR6_COND_GATE}, [], 1),
        ("#4330 r4: create_subprocess_exec('docker', *ARGS) resolves the starred tail -> RED", {"s.py": PR7_STAR_TAIL},
         [], 1),
        ("#4330 r4: create_subprocess_exec(*base, 'run', ..) resolves the starred head -> RED", {"s.py": PR7_STAR_HEAD},
         [], 1),
        ("#4330 r4: cmd = [ssh ..] if remote else [..] keeps the ssh arm -> RED", {"i.py": PR7_IFEXP}, [], 1),
        ("#4330 r4: inline IfExp argv keeps the ssh arm -> RED", {"i.py": PR7_IFEXP_INLINE}, [], 1),
        ("#4330 r4: env.update({'NOTE': 'ALLOC_RESERVATION'}) is a mention, not a key -> RED",
         {"u.py": PR7_UPDATE_NOTE}, [], 1),
        ("#4330 r4: env.update({'ALLOC_RESERVATION': rid}) sets the key -> GREEN", {"u.py": PR7_UPDATE_GATED}, [], 0),
        ("#4330 r4: inline env={'PATH': env['PATH']} carries no reservation -> RED", {"s.py": PR7_INLINE_SELECT}, [], 1),
        ("#4330 r4: `ls # c \\` does not fold the next ssh into the comment -> RED", {"c.sh": PR7_COMMENT_BS}, [], 1),
        ("#4330 r4: a quoted `#` does not stop `\\` folding (docker .. \\ + run) -> RED", {"q.sh": PR7_QUOTED_HASH_BS},
         [], 1),
        ("#4330 r4: identical ssh before and after the admit: only the first is ungated (count 1 GREEN)",
         {"r.sh": PR7_REPEAT_CMD}, [row("r.sh", "<top>", "ssh")], 0),
        ("#4330 r4: `docker ru\\` + `n img` joins with no space (bash) -> RED", {"t.sh": PR7_TOKEN_JOIN}, [], 1),
        ("#4330 r5: a spawn inside an assignment target is found -> RED", {"t.py": PR8_TARGET_CALL}, [], 1),
        ("#4330 r5: a spawn in a match-case guard is found -> RED", {"m.py": PR8_MATCH_GUARD}, [], 1),
        ("#4330 r5: argv through tuple unpacking (a, cmd = 1, cmd) is found -> RED", {"u.py": PR8_UNPACK}, [], 1),
        ("#4330 r5: `rid and env.update(ALLOC_RESERVATION=rid)` is MAY, does not gate -> RED",
         {"s.py": PR8_SHORT_CIRCUIT}, [], 1),
        ("#4330 r5: env.update(..) under a conditional expression is MAY, does not gate -> RED",
         {"i.py": PR8_IFEXP_MUT}, [], 1),
        ("#4330 r5: the spawn inside update(..)'s argument runs BEFORE the update -> RED", {"e.py": PR8_EVAL_ORDER}, [], 1),
        ("#4330 r5: a while condition re-runs with the body's argv -> RED", {"w.py": PR8_WHILE_TEST}, [], 1),
        ("#4330 r5: a spawn in a default argument runs at def time -> RED", {"d.py": PR8_DEFAULT_ARG}, [], 1),
        ("#4330 r5: a spawn in a decorator runs at def time -> RED", {"d.py": PR8_DECORATOR}, [], 1),
        ("#4330 r5: cmd.extend([...ssh...]) grows the bound argv -> RED", {"x.py": PR8_EXTEND}, [], 1),
        ("#4330 r5: a starred operand is not classified on its own (echo *[ssh..]) -> GREEN",
         {"s.py": PR8_STAR_ECHO}, [], 0),
        ("#4330 r5: two ssh on two continued lines are 2 sites, as main's per-line lint counts (count 1 is RED)",
         {"c.sh": PR8_SH_CONT_LINE}, [row("c.sh", "<top>", "ssh")], 1),
        ("#4330 r5: two ssh on two continued lines, count 2 is GREEN", {"c.sh": PR8_SH_CONT_LINE},
         [row("c.sh", "<top>", "ssh", 2)], 0),
        ("#4330 r6: $(ssh ..) BEFORE the ALLOC_RESERVATION= token runs pre-admit: count 1 for it is GREEN",
         {"b.sh": PR9_SUBST_BEFORE_ADMIT}, [row("b.sh", "<top>", "ssh")], 0),
        ("#4330 r6: $(ssh ..) BEFORE the admit is ungated (no row) -> RED", {"b.sh": PR9_SUBST_BEFORE_ADMIT}, [], 1),
        ("#4330 r6: $(ssh ..) INSIDE the admit's own argv is ungated -> RED", {"i.sh": PR9_SUBST_IN_ADMIT}, [], 1),
        ("#4330 r6: $(ssh ..) INSIDE the admit's argv, count 1 is GREEN (only it is ungated)",
         {"i.sh": PR9_SUBST_IN_ADMIT}, [row("i.sh", "<top>", "ssh")], 0),
        ("#4330 r6: $(ssh ..) AFTER the admit's value is gated -> GREEN", {"a.sh": PR9_SUBST_AFTER_ADMIT}, [], 0),
        ("#4330 r6: alias = env; del env[K]; run(env=alias) is ungated -> RED (302a431d5e5b)",
         {"a.py": PR9_ALIAS_DEL}, [], 1),
        ("#4330 r6: alias = env (no del) keeps the reservation -> GREEN", {"a.py": PR9_ALIAS_KEPT}, [], 0),
        ("#4330 r7: a spawn in an except-handler TYPE is found -> RED (c649f6e76616)", {"h.py": PR10_HANDLER_TYPE},
         [], 1),
        ("#4330 r7: del K; raise; K = rid: the handler sees no reservation -> RED (4f3ee8208e67)",
         {"h.py": PR10_HANDLER_MIDRAISE}, [], 1),
        ("#4330 r7: reservation set before the try reaches the handler -> GREEN", {"h.py": PR10_HANDLER_KEPT}, [], 0),
        ("#4330 r7: pop K; raise; K = rid: finally sees no reservation -> RED", {"f.py": PR10_FINALLY_MIDRAISE}, [], 1),
        ("t_0548c81c: a spawn inside a del target is found -> RED (2060cd33d39f)", {"d.py": PR11_DEL_TARGET}, [], 1),
        ("t_0548c81c: a spawn inside a for target is found -> RED", {"f.py": PR11_FOR_TARGET}, [], 1),
        ("t_0548c81c: a spawn inside a with-as target is found -> RED", {"w.py": PR11_WITH_TARGET}, [], 1),
        ("t_0548c81c: `for cmd in [cmd]` keeps the ssh argv -> RED (9660245e676f)", {"f.py": PR11_FOR_REUSE}, [], 1),
        ("t_0548c81c: tuple for target binds each element's argv -> RED", {"f.py": PR11_FOR_TUPLE}, [], 1),
        ("t_0548c81c: for over echo/true argvs is not a spawn -> GREEN", {"f.py": PR11_FOR_ECHO}, [], 0),
        ("t_0548c81c: a for env gated on one element only does not gate -> RED", {"g.py": PR11_FOR_GATED_ONE}, [], 1),
        ("t_c59fff64: ssh via an injected run=subprocess.run in a nested attempt() is RED",
         {"d.py": INJ_DEFAULT}, [], 1),
        ("t_c59fff64: the injected-default site is keyed to the nested scope (row for it is GREEN)",
         {"d.py": INJ_DEFAULT}, [row("d.py", "collect_remote.attempt", "ssh")], 0),
        ("t_c59fff64: plain subprocess.run ssh stays RED (unchanged)", {"go.py": UNGATED_PY_SSH}, [], 1),
        ("t_c59fff64: runner=subprocess.check_output default is RED", {"d.py": INJ_DEFAULT_DIRECT}, [], 1),
        ("t_c59fff64: kw-only spawn=subprocess.Popen docker run is RED", {"k.py": INJ_KWONLY_POPEN}, [], 1),
        ("t_c59fff64: run = functools.partial(subprocess.run, ..) is RED", {"p.py": INJ_PARTIAL}, [], 1),
        ("t_c59fff64: partial(subprocess.call, [ssh ..]) bakes the argv -> RED", {"p.py": INJ_PARTIAL_ARGV}, [], 1),
        ("t_c59fff64: local r = subprocess.run alias is RED", {"a.py": INJ_LOCAL_ALIAS}, [], 1),
        ("t_c59fff64: a `run` param with no default (test fake) is not a spawn -> GREEN",
         {"f.py": INJ_FAKE_NO_DEFAULT}, [], 0),
        ("t_c59fff64: a `run` param defaulting to a non-subprocess fake is not a spawn -> GREEN",
         {"f.py": INJ_FAKE_OTHER_DEFAULT}, [], 0),
        ("t_c59fff64: an inner `run` param shadows the outer injected runner -> GREEN", {"s.py": INJ_SHADOWED}, [], 0),
        ("t_c59fff64: an injected runner running echo is not a spawn -> GREEN", {"e.py": INJ_ECHO}, [], 0),
        ("t_72312655: ssh argv handed to _send(argv, runner) with runner=subprocess.run is RED",
         {"b.py": HAND_RUNNER_ARG}, [], 1),
        ("t_72312655: the handed-off site is keyed to the function that built the argv (row is GREEN)",
         {"b.py": HAND_RUNNER_ARG}, [row("b.py", "reset", "ssh")], 0),
        ("t_72312655: ssh argv handed to a file-local fn with run=subprocess.run default is RED",
         {"g.py": HAND_EXEC_DEFAULT}, [], 1),
        ("t_72312655: an ssh argv only logged / printed / compared is not a spawn -> GREEN",
         {"l.py": HAND_LOGGED}, [], 0),
        ("t_72312655: an echo argv handed to the runner is not a spawn -> GREEN", {"e.py": HAND_ECHO}, [], 0),
        ("t_836987d2: ssh argv handed to a file-local fn that runs its param via subprocess is RED",
         {"x.py": EXEC_DIRECT}, [], 1),
        ("t_836987d2: that site is keyed to the CALLER (row is GREEN)",
         {"x.py": EXEC_DIRECT}, [row("x.py", "reset", "ssh")], 0),
        ("t_836987d2: a method building SSH + [..] for a module helper run(cmd) -> list(cmd) is RED",
         {"m.py": EXEC_METHOD}, [], 1),
        ("t_836987d2: the method site is keyed Class.method (row is GREEN)",
         {"m.py": EXEC_METHOD}, [row("m.py", "Nas._ssh", "ssh")], 0),
        ("t_836987d2: self._x(argv) to a method executor skips self; keyed Box.go (row is GREEN)",
         {"s.py": EXEC_SELF}, [row("s.py", "Box.go", "ssh")], 0),
        ("t_836987d2: an executor reached through another file-local executor (fixpoint) is RED",
         {"c.py": EXEC_CHAIN}, [], 1),
        ("t_836987d2: a `run = lambda a: subprocess.run(a)` executor is RED", {"l.py": EXEC_LAMBDA}, [], 1),
        ("t_836987d2: an ssh helper shipping docker run is ssh too: a docker-run row alone stays RED",
         {"d.py": EXEC_DOCKER}, [row("d.py", "start", "docker-run")], 1),
        ("t_836987d2: ... and with both rows GREEN",
         {"d.py": EXEC_DOCKER}, [row("d.py", "start", "docker-run"), row("d.py", "start", "ssh")], 0),
        ("t_836987d2: ssh argv on a non-argv param, an echo argv, a logger fn, obj._run(..) -> GREEN",
         {"n.py": EXEC_NEG}, [], 0),
        ("t_836987d2: self.run(ssh) in a class whose own run() only prints (Worker.run executes) -> GREEN",
         {"k.py": EXEC_CLS_COLLIDE}, [], 0),
        ("t_836987d2: ACCEPTED LIMIT: self.run(ssh) to an executor inherited from a base is not counted -> GREEN",
         {"k.py": EXEC_CLS_INHERIT}, [], 0),
        ("t_836987d2: self.run(ssh) to an executor of the same (nested) class -> RED",
         {"k.py": EXEC_CLS_NESTED}, [], 1),
        ("t_836987d2: ... keyed Outer.Inner.go (row is GREEN)",
         {"k.py": EXEC_CLS_NESTED}, [row("k.py", "Outer.Inner.go", "ssh")], 0),
        ("t_836987d2: a nested class calling the OUTER class's executor via self.run -> GREEN",
         {"k.py": EXEC_CLS_OUTER}, [], 0),
        ("Prism 8c46b1d3ee7e: inline IfExp argv handed to a helper keeps the ssh arm -> RED",
         {"i.py": EXEC_IFEXP}, [], 1),
        ("t_f7b70a42: a runner bound inside an unused def does not leak to the module -> RED (95af992489bd)",
         {"r.py": RP_DEF_BODY_LEAK}, [], 1),
        ("t_f7b70a42: env['NOTE'] = <reservation-shaped string> does not reserve env -> RED (89766342164e)",
         {"r.py": RP_SUBSCRIPT_KEY}, [], 1),
        ("t_f7b70a42: rebinding the middle alias keeps env~b; env.pop reaches b -> RED (91c6c5c1db77)",
         {"r.py": RP_SURVIVING_ALIAS}, [], 1),
        ("t_e3dbf19f: `a, b = {}, {}` over chain env~a~b~c keeps env~c; env.pop reaches c -> RED (73953ef77e50)",
         {"r.py": RP_TUPLE_MID_REBIND}, [], 1),
        ("t_e3dbf19f: `for a, b in ...:` body: chain env~a~b~c keeps env~c; env.pop reaches c -> RED",
         {"r.py": RP_FOR_MID_REBIND}, [], 1),
        ("t_f7b70a42: one branch's runner rebinding does not cover the other branch -> RED (8fd7ab674141)",
         {"r.py": RP_BRANCH_RUNNER}, [], 1),
        ("t_f7b70a42: run bound to echo on one branch, subprocess.run on the other: the ssh call is RED",
         {"r.py": RP_BRANCH_RUNNER_FN}, [], 1),
        ("t_f7b70a42: e.pop on pass 1 reaches pass 2 through the backedge -> RED (55945507686d, 8246d4b3283e)",
         {"r.py": RP_LOOP_STALE}, [], 1),
        ("t_f7b70a42: the same loop without the pop stays gated -> GREEN", {"r.py": RP_LOOP_KEPT}, [], 0),
        ("t_f7b70a42: a 17th ungated element of a literal iterable fails closed -> RED (11d54303a061, 8a0c5638db5a)",
         {"r.py": RP_TRUNCATED}, [], 1),
        ("t_f7b70a42: a 17th ssh argv element of a literal iterable is still classified -> RED",
         {"r.py": RP_TRUNCATED_ARGV}, [], 1),
        ("t_f7b70a42: a local rebinding shadows an inherited runner alias -> GREEN (ce17a6dacbd1)",
         {"r.py": RP_SHADOWED_ALIAS}, [], 0),
        ("#6512 r1: `global runner` keeps the module binding; its partial ssh call is RED (087ccd93f08c)",
         {"r.py": RP_GLOBAL_RUNNER}, [], 1),
        ("#6512 r1: a docker-run row does not hide the ssh alternative -> RED (12a2f225f299)",
         {"r.py": RP_TWO_KINDS}, [row("r.py", "go", "docker-run")], 1),
        ("#6512 r1: rows for both kinds -> GREEN", {"r.py": RP_TWO_KINDS},
         [row("r.py", "go", "docker-run"), row("r.py", "go", "ssh")], 0),
        ("#6512 r1: a 9th runner alternative is never dropped -> RED (b68d2fca7e3b)", {"r.py": RP_NINE_ALTS}, [], 1),
        ("#6512 r2: a `global runner` bound in install() reaches the module call -> RED (f64f05e33ae3)",
         {"r.py": RP_GLOBAL_INSTALL}, [], 1),
        ("#6512 r2: `global run; if flag: run = fake` keeps the imported run -> RED (b100b2d9f80a)",
         {"r.py": RP_GLOBAL_IMPORT_KEPT}, [], 1),
        ("#6512 r2: a `nonlocal runner` bound in a nested def reaches the outer call -> RED",
         {"r.py": RP_NONLOCAL_INSTALL}, [], 1),
        ("desk r1: a `global runner` exported through a local alias in install() is RED (093e422a62c5)",
         {"r.py": RP_GLOBAL_EXPORT_VIA_LOCAL}, [], 1),
        ("desk r1: a `nonlocal runner` exported through a local alias is RED", {"r.py": RP_NONLOCAL_EXPORT_VIA_LOCAL},
         [], 1),
        ("desk r1: 16 ssh + 1 docker-run loop elements, docker-run row only -> RED (12a2f225f299)",
         {"r.py": RP_LOOP_TWO_KINDS}, [row("r.py", "go", "docker-run")], 1),
        ("desk r1: the same loop with rows for both kinds -> GREEN", {"r.py": RP_LOOP_TWO_KINDS},
         [row("r.py", "go", "docker-run"), row("r.py", "go", "ssh")], 0),
        ("desk r2: an inner `nonlocal runner` never shadows the outer runner in middle -> RED (de3afa4559bd)",
         {"r.py": RP_NONLOCAL_PAST_MIDDLE}, [], 1),
        ("t_4c2c8b0b: an exported `runner = lr` reads install()'s local lr (print), not the module's -> GREEN "
         "(b7d07f333edc)", {"r.py": RP_EXPORT_RHS_LOCAL}, [], 0),
        ("t_4c2c8b0b: same shape through `nonlocal runner` in a function -> GREEN",
         {"r.py": RP_EXPORT_RHS_LOCAL_NONLOCAL}, [], 0),
        ("t_4c2c8b0b: control: no exporter-local lr, the module's subprocess.run reaches runner -> RED",
         {"r.py": RP_EXPORT_RHS_MODULE}, [], 1),
        ("t_4c2c8b0b: five reverse-ordered `global` exporters still reach the module call -> RED (e694e43ce56f)",
         {"r.py": RP_EXPORT_CHAIN_REVERSED}, [], 1),
        ("desk r4: a class body `global runner` install reaches the module call -> RED (093e422a62c5)",
         {"r.py": RP_GLOBAL_CLASS_INSTALL}, [], 1),
        ("desk r4: a class body `nonlocal runner` install reaches the outer call -> RED",
         {"r.py": RP_NONLOCAL_CLASS_INSTALL}, [], 1),
        ("Prism 053b9f69ae12: a grandchild `nonlocal` echo partial keeps the outer runner in mid -> RED",
         {"r.py": RP_NONLOCAL_PARTIAL_DIRECT}, [], 1),
        ("t_540a3e9a: an ssh list after 70 distinct echo lists is classified -> RED (desk P3c)",
         {"r.py": RP_LOOP_PAST_CAP}, [], 1),
        ("t_540a3e9a: a docker-run tuple element past the cap is classified -> RED",
         {"r.py": RP_LOOP_PAST_CAP_TUPLE}, [], 1),
        ("t_540a3e9a: 71 echo lists stay a non-spawn -> GREEN", {"r.py": RP_LOOP_PAST_CAP_NONE}, [], 0),
        ("t_8ad18b12: a comprehension in the exporter (`[lr for _ in ..][0]`) reaches the module call -> RED",
         {"r.py": RP_EXPORT_COMP}, [], 1),
        ("t_8ad18b12: control: the comprehension's own `lr` (print) shadows outer()'s -> GREEN",
         {"r.py": RP_EXPORT_COMP_SHADOW}, [], 0),
        ("t_8ad18b12: a `nonlocal runner` exporter two defs deep binds outer()'s runner -> RED",
         {"r.py": RP_NONLOCAL_TWO_DEEP}, [], 1),
        ("t_8ad18b12: control: mid() binds its own runner, outer()'s stays print -> GREEN",
         {"r.py": RP_NONLOCAL_TWO_DEEP_MID}, [], 0),
        ("t_8ad18b12: a loop variable as the program name (`[cmd, 'ci-box', ..]`, ssh past the cap) -> RED",
         {"r.py": RP_LOOP_PROG_NAME}, [], 1),
        ("t_8ad18b12: control: 70 echo program names stay a non-spawn -> GREEN", {"r.py": RP_LOOP_PROG_NAME_NONE}, [], 0),
        ("t_8ad18b12: an argv taken by subscript from a dict element (`cmd['a']`, past the cap) -> RED",
         {"r.py": RP_LOOP_DICT_ARGV}, [], 1),
        ("t_8ad18b12: control: the ssh argv sits under another key -> GREEN", {"r.py": RP_LOOP_DICT_OTHER_KEY}, [], 0),
        ("Prism 6e4add456480: a comprehension target shadows a bare-imported run -> GREEN",
         {"r.py": RP_COMP_SHADOW_BARE}, [], 0),
        ("Apollo r7: the prog-name view is added to main's reading (a param named ssh_prog stays ssh) -> RED",
         {"r.py": RP_PROG_PARAM_SHADOW}, [], 1),
        ("Apollo r7: `cmd['a'] = [ssh ..]` binds the element -> RED", {"r.py": RP_DICT_ELEM_STORE}, [], 1),
        ("Apollo r7: an element store adds, never replaces (docker run kept: allowlist, not silence) -> RED",
         {"r.py": RP_DICT_ELEM_REBOUND}, [], 1),
        ("Prism 723aa276d5fc: ssh + 32 ['echo','run',i] lists is classified -> RED",
         {"r.py": RP_LOOP_SPAWNWORD_33}, [], 1),
        ("Prism 8ca6f3c667ce: ['docker'] + cmd over 32 ssh lists + ['run','img'] is classified -> RED",
         {"r.py": RP_LOOP_COMPOSED_DOCKER}, [], 1),
        ("#6549: a nested `global runner` bound to outer()'s local runner reaches the module call -> RED "
         "(5434b042f044)", {"r.py": RP_GLOBAL_EXPORT_NESTED}, [], 1),
        ("#6549: an exporter's `global lr` resolves to the module subprocess.run, not outer()'s local print -> RED "
         "(4433291449e8)", {"r.py": RP_GLOBAL_EXPORT_SHADOWED}, [], 1),
        ("t_14707ed4: an intermediate chain function's `global lr` resolves to the module subprocess.run for "
         "install() -> RED (c6cf4728910b)", {"r.py": RP_GLOBAL_CHAIN_MIDDLE}, [], 1),
        ("t_14707ed4: an intermediate chain function's default captures outer()'s subprocess.run before its "
         "`global lr` applies -> RED (ca74728a46c7)", {"r.py": RP_GLOBAL_CHAIN_DEFAULT}, [], 1),
        ("t_f7b70a42: a local runner alias chain still resolves -> RED", {"r.py": RP_LOCAL_ALIAS_CHAIN}, [], 1),
        ("Prism d26f43b13610: env.pop(key) with a non-literal key drops the reservation -> RED",
         {"r.py": RP_DYN_POP}, [], 1),
        ("Prism d26f43b13610: `del alias[key]` drops it from the aliased mapping too -> RED",
         {"r.py": RP_DYN_DEL}, [], 1),
        ("Prism 881328c96622: a module-level AnnAssign annotation runs -> RED", {"r.py": RP_ANN_MODULE}, [], 1),
        ("Prism 881328c96622: under `from __future__ import annotations` it does not -> GREEN",
         {"r.py": RP_ANN_FUTURE}, [], 0),
        ("Prism 881328c96622: a function-local annotation is never evaluated -> GREEN", {"r.py": RP_ANN_LOCAL}, [], 0),
        ("Prism b17d92ac9166: an annotation spawn sees the new (unreserved) binding -> RED",
         {"r.py": RP_ANN_AFTER_BIND}, [], 1),
        ("Prism b17d92ac9166: control: the new binding is reserved -> GREEN", {"r.py": RP_ANN_AFTER_BIND_CTRL}, [], 0),
        ("Prism 671505a2351e: a deferred module annotation's env.update is not credited -> RED",
         {"r.py": RP_ANN_DEFERRED_MOD}, [], 1),
        ("Prism 671505a2351e: the class-body form is not credited either -> RED",
         {"r.py": RP_ANN_DEFERRED_CLS}, [], 1),
        ("Prism a84ed594c82f: try and its handler both set the reservation (no finally) -> GREEN",
         {"r.py": RP_TRY_BOTH}, [], 0),
        ("Prism a84ed594c82f: control: the handler drops it -> RED", {"r.py": RP_TRY_HANDLER_DROPS}, [], 1),
        ("Prism ce7aa4b8a383: `finally: break` lets the raise-point state reach the spawn -> RED",
         {"r.py": RP_FINALLY_BREAK}, [], 1),
        ("Prism ce7aa4b8a383: `finally: continue` does too -> RED", {"r.py": RP_FINALLY_CONTINUE}, [], 1),
        ("Prism ce7aa4b8a383: control: a break inside a loop nested in finally re-raises -> GREEN",
         {"r.py": RP_FINALLY_INNER_BREAK}, [], 0),
        ("Prism b17d92ac9166: 18 nested finally bodies lint in linear time, popped state still RED",
         {"r.py": RP_DEEP_FINALLY}, [], 1),
        ("Prism 7b5740dbeae1: two ssh on two continued lines vs count 1 -> RED", {"c.sh": SH_CONT_TWO_SSH},
         [row("c.sh", "<top>", "ssh")], 1),
        ("Prism 7b5740dbeae1: the same at count 2 -> GREEN", {"c.sh": SH_CONT_TWO_SSH},
         [row("c.sh", "<top>", "ssh", 2)], 0),
        ("Prism 08043514ed16: ssh line + docker-run line, only docker-run allowlisted -> RED",
         {"c.sh": SH_CONT_SSH_DOCKER}, [row("c.sh", "<top>", "docker-run")], 1),
        ("Prism 08043514ed16: both kinds allowlisted -> GREEN", {"c.sh": SH_CONT_SSH_DOCKER},
         [row("c.sh", "<top>", "docker-run"), row("c.sh", "<top>", "ssh")], 0),
        ("comments, echo, github.com ssh, ssh-keygen are not spawns", {"n.sh": NOT_SPAWNS, "n.py": PY_NOT}, [], 0),
        ("t_dbe07131: a G inside an -o operand is not -G -> RED", {"g.sh": SSH_G_OPERAND}, [], 1),
        ("a95bfcad2fce: ssh host ls -G (remote flag) -> RED", {"g.sh": SSH_REMOTE_FLAG_SH}, [], 1),
        ("a95bfcad2fce: ssh -t host sort -V (remote flag) -> RED", {"g.sh": SSH_REMOTE_FLAG_SH2}, [], 1),
        ("a95bfcad2fce: [ssh, host, sort, -V] (remote flag) -> RED", {"g.py": SSH_REMOTE_FLAG_PY}, [], 1),
        ("a95bfcad2fce: ssh -lG host (G is -l's operand) -> RED", {"g.sh": SSH_BUNDLED_OPERAND}, [], 1),
        ("a95bfcad2fce: [ssh, -lG, host] (G is -l's operand) -> RED", {"g.py": SSH_BUNDLED_OPERAND_PY}, [], 1),
        ("a95bfcad2fce: ssh -o X -G host is no-connect -> GREEN", {"g.sh": SSH_OPT_THEN_G, "g.py": SSH_OPT_THEN_G_PY},
         [], 0),
        ("aad0e01e377b: ssh -i $KEY -G host (expandable operand) -> RED", {"g.sh": SSH_EXPANDED_OPERAND}, [], 1),
        *((f"8092b537bd59: `{c}` (expanded flag) -> RED", {"g.sh": f"#!/usr/bin/env bash\n{c}\n"}, [], 1)
          for c in SSH_EXPANDED_FLAGS),
        ("659d6121556c: ssh -i \"/tmp/key -G\" host (quoted operand) -> RED", {"g.sh": SSH_QUOTED_OPERAND}, [], 1),
        ("33d81aeb3e7c: ssh -PG host (G is -P's tag) -> RED", {"g.sh": SSH_TAG_OPERAND}, [], 1),
        ("33d81aeb3e7c: [ssh, -P, -G, host] (-G is -P's tag) -> RED", {"g.py": SSH_TAG_OPERAND_PY}, [], 1),
        ("t_9a579e40: control: ssh -o \"X=Y\" -G host is no-connect -> GREEN", {"g.sh": SSH_QUOTED_OPT_THEN_G}, [], 0),
        ("t_9a579e40: control: ssh -G \"$HOST\" (literal -G, expanded host) is no-connect -> GREEN",
         {"g.sh": SSH_G_EXPANDED_HOST}, [], 0),
        ("t_bc499ac6: ssh inside a ${v:?message} word (heredoc and top level) is no spawn -> GREEN",
         {"p.sh": SH_PARAM_MSG}, [], 0),
        ("t_bc499ac6: control: a ${v:-ssh h} that IS the command word still spawns -> RED",
         {"p.sh": "#!/bin/bash\n${SSH:-timeout 5 ssh ci-box} job\n"}, [], 1),
        ("t_bc499ac6: control: a real ssh after a ${v:?..ssh..} on the same line -> RED",
         {"p.sh": "#!/bin/bash\nd=${3:?worker ssh dir}; ssh ci-box job\n"}, [], 1),
        ("t_80e00c87: a ${v:-ssh} default that is not the first word still spawns -> RED",
         {"p.sh": "#!/bin/bash\ntimeout 5 ${SSH:-ssh} ci-box job\n"}, [], 1),
        ("t_80e00c87: a quoted \"${v:-ssh}\" after timeout still spawns -> RED",
         {"p.sh": "#!/bin/bash\ntimeout 60 \"${S:-ssh}\" -o BatchMode=yes \"$t\" job\n"}, [], 1),
        ("t_80e00c87: an argument ${v:-localhost} after a ${v:-ssh} command stays an unknown host -> RED",
         {"p.sh": "#!/bin/bash\ntimeout 5 ${SSH:-ssh} \"${TARGET:-localhost}\" job\n"}, [], 1),
        ("t_80e00c87: an argument ${v:-localhost} after a literal ssh stays an unknown host -> RED",
         {"p.sh": "#!/bin/bash\nssh \"${TARGET:-localhost}\" job\n"}, [], 1),
        ("t_80e00c87: control: a ${v:-ssh} default inside an assignment stores a value -> GREEN",
         {"p.sh": "#!/bin/bash\nX=\"${Y:-ssh}\"\nSR=${Z:-systemd-run}\ncmd=\"${W:-ssh -o A=1 u@h} ls\"\nread -r -a Q <<<\"${P:-btop ssh}\"\n"}, [], 0),
        ("df2c474d178a: a break leaves the loop with the reservation dropped -> RED", {"r.py": RP_LOOP_BREAK}, [], 1),
        ("df2c474d178a: a continue's state reaches the loop exit -> RED", {"r.py": RP_LOOP_CONTINUE}, [], 1),
        ("df2c474d178a: control: no early exit -> GREEN", {"r.py": RP_LOOP_NO_EXIT}, [], 0),
        ("df2c474d178a: a break in try (plain finally) leaves with the reservation dropped -> RED",
         {"r.py": RP_TRY_BREAK}, [], 1),
        ("df2c474d178a: control: the finally a break runs through restores it -> GREEN",
         {"r.py": RP_TRY_BREAK_FIN_RESTORES}, [], 0),
        ("df2c474d178a: a break skips while/else -> RED", {"r.py": RP_WHILE_ELSE_BREAK}, [], 1),
        ("53bb2362809d: a suppressed exception in a with body reaches the code after it -> RED",
         {"r.py": RP_WITH_SUPPRESS}, [], 1),
        ("53bb2362809d: control: the with body never drops it -> GREEN", {"r.py": RP_WITH_KEEPS}, [], 0),
        ("df2c474d178a: a break inside a with inside a loop -> RED", {"r.py": RP_WITH_IN_LOOP_BREAK}, [], 1),
        ("allowlisted (unexpired) site is GREEN", {"pool.sh": UNGATED_DOCKER}, [row("pool.sh", "start", "docker-run")], 0),
        ("allowlist row past expires is RED", {"pool.sh": UNGATED_DOCKER},
         [row("pool.sh", "start", "docker-run", exp="2026-10-14")], 1),
        ("a second spawn in an allowlisted function is RED (count ratchet)",
         {"pool.sh": UNGATED_DOCKER.replace("}\n", "  ssh ci-box 'docker run -d img2'\n}\n")},
         [row("pool.sh", "start", "docker-run")], 1),
        ("stale row (site now gated) is RED", {"pool.sh": GATED_DOCKER}, [row("pool.sh", "start", "docker-run")], 1),
        ("t_9a970a74: marked operator one-shot ssh (sh) is GREEN", {"o.sh": ONESHOT_SH}, [], 0),
        ("t_9a970a74: marked operator one-shot ssh (py) is GREEN", {"o.py": ONESHOT_PY}, [], 0),
        ("t_9a970a74: an unmarked new ssh next to a marked file is still RED",
         {"o.sh": ONESHOT_SH, "go.py": UNGATED_PY_SSH}, [], 1),
        ("t_9a970a74: the marker exempts ssh only; a docker run in a marked file is RED",
         {"o.sh": ONESHOT_SH + "docker run img\n"}, [], 1),
        ("t_9a970a74: a marker with no reason is RED",
         {"o.sh": ONESHOT_SH.replace(ONESHOT_WHY, "x")}, [], 1),
        ("t_9a970a74: a marker on a scheduled script is RED",
         {"o.sh": ONESHOT_SH.replace("#!/bin/bash\n", "#!/bin/bash\n# SCHEDULE: every 10m\n")}, [], 1),
        ("t_9a970a74: SCHEDULE: manual keeps the marker GREEN",
         {"o.sh": ONESHOT_SH.replace("#!/bin/bash\n", "#!/bin/bash\n# SCHEDULE: manual (operator)\n")}, [], 0),
        ("t_9a970a74: a marker past line 20 is not honored -> RED",
         {"o.sh": "#!/bin/bash\n" + "true\n" * 20 + ONESHOT_SH.split("\n", 1)[1]}, [], 1),
        ("t_9a970a74: a stale marker (no ssh left) is RED",
         {"o.sh": f"#!/bin/bash\n# spawn-site-oneshot: {ONESHOT_WHY}\necho hi\n"}, [], 1),
        ("t_667c1690: a stale marker on a sha256-pinned workflow step body is tolerated -> GREEN",
         {"o.sh": f"#!/bin/bash\n# spawn-site-oneshot: {ONESHOT_WHY}\necho hi\n",
          ".github/workflows/ci.yml": "jobs:\n  a:\n    steps:\n      - run: b=$(<o.sh); h=$(printf %s \"$b\" | "
                                      "sha256sum); [ \"${h%% *}\" = 00 ] || exit 1; eval \"$b\"\n"}, [], 0),
        ("t_667c1690: a workflow that reads the body WITHOUT a sha256 pin does not excuse a stale marker -> RED",
         {"o.sh": f"#!/bin/bash\n# spawn-site-oneshot: {ONESHOT_WHY}\necho hi\n",
          ".github/workflows/ci.yml": "jobs:\n  a:\n    steps:\n      - run: b=$(<o.sh); eval \"$b\"\n"}, [], 1),
        ("t_9a970a74: a marked file's ssh that is also allowlisted leaves a stale row -> RED",
         {"o.sh": ONESHOT_SH}, [row("o.sh", "<top>", "ssh")], 1),
        ("t_9a970a74: a marker inside a string (not a whole-line comment) is not honored -> RED",
         {"o.py": ONESHOT_PY.replace(f"# spawn-site-oneshot: {ONESHOT_WHY}\n",
                                     f"X = '# spawn-site-oneshot: {ONESHOT_WHY}'\n")}, [], 1),
        ("t_9a970a74 (Prism f2e898533a6d): a marker inside a multiline string literal is not honored -> RED",
         {"o.py": f'DOC = """\n# spawn-site-oneshot: {ONESHOT_WHY}\n"""\nimport subprocess\n'
                  "subprocess.run(['ssh', '-o', 'BatchMode=yes', 'ci-box', 'make test'])\n"}, [], 1),
        ("t_9a970a74: a marker inside the module docstring is not honored -> RED",
         {"o.py": ONESHOT_PY.replace(f"# spawn-site-oneshot: {ONESHOT_WHY}\n",
                                     f'"""Tool.\n# spawn-site-oneshot: {ONESHOT_WHY}\n"""\n')}, [], 1),
        ("t_9a970a74: a marker comment after the module docstring is GREEN",
         {"o.py": ONESHOT_PY.replace("#!/usr/bin/env python3\n", '#!/usr/bin/env python3\n"""Tool."""\n')}, [], 0),
        ("t_9a970a74: a marker comment after the first statement (py) is not honored -> RED",
         {"o.py": ONESHOT_PY.replace(f"# spawn-site-oneshot: {ONESHOT_WHY}\nimport subprocess\n",
                                     f"import subprocess\n# spawn-site-oneshot: {ONESHOT_WHY}\n")}, [], 1),
        ("t_9a970a74: a marker inside a heredoc is not honored -> RED",
         {"o.sh": f"#!/bin/bash\ncat <<'EOF'\n# spawn-site-oneshot: {ONESHOT_WHY}\nEOF\n"
                  "ssh -o BatchMode=yes root@192.168.1.5 'ha info'\n"}, [], 1),
        ("t_9a970a74: a marker inside a quoted multi-line shell string is not honored -> RED",
         {"o.sh": f"#!/bin/bash\nX='\n# spawn-site-oneshot: {ONESHOT_WHY}\n'\n"
                  "ssh -o BatchMode=yes root@192.168.1.5 'ha info'\n"}, [], 1),
        ("t_9a970a74: a marker on an indented line after code is not honored -> RED",
         {"o.sh": f"#!/bin/bash\nif true; then\n  # spawn-site-oneshot: {ONESHOT_WHY}\n"
                  "  ssh -o BatchMode=yes root@192.168.1.5 'ha info'\nfi\n"}, [], 1),
        ("t_9a970a74: a marker under a blank line and other header comments (sh) is GREEN",
         {"o.sh": ONESHOT_SH.replace("#!/bin/bash\n", "#!/bin/bash\n\n# tool: does a thing\n")}, [], 0),
        ("t_d56918cb: scheduled read probe, ssh in the marked function (py) is GREEN", {"r.py": READPROBE_PY}, [], 0),
        ("t_d56918cb: scheduled read probe, ssh in the marked function (sh) is GREEN", {"r.sh": READPROBE_SH}, [], 0),
        ("t_d56918cb: an ssh in ANOTHER function of a read-probe file is RED",
         {"r.py": READPROBE_PY + "\ndef other(h):\n    subprocess.run(['ssh', h, 'make'])\n"}, [], 1),
        ("t_d56918cb: a docker run in the marked function is RED (ssh only)",
         {"r.py": READPROBE_PY + "    subprocess.run(['docker', 'run', 'img'])\n"}, [], 1),
        ("t_d56918cb: a read-probe marker with no reason is RED",
         {"r.py": READPROBE_PY.replace(" " + READPROBE_WHY, "")}, [], 1),
        ("t_d56918cb: a read-probe marker with a short reason is RED",
         {"r.py": READPROBE_PY.replace(READPROBE_WHY, "reads")}, [], 1),
        ("t_d56918cb: a read-probe marker naming a function with no ssh is RED (stale)",
         {"r.py": READPROBE_PY.replace("readprobe: _read ", "readprobe: _gone ")}, [], 1),
        ("t_d56918cb: a read-probe marker on an unscheduled (hand-run) script is RED",
         {"r.py": READPROBE_PY.replace("# SCHEDULE: cron */15 * * * *\n", "")}, [], 1),
        ("t_d56918cb: a read-probe marker inside a string is no marker -> RED",
         {"r.py": READPROBE_PY.replace(f"# spawn-site-readprobe: _read {READPROBE_WHY}\n",
                                      f"X = '# spawn-site-readprobe: _read {READPROBE_WHY}'\n")}, [], 1),
        # Prism 14fea2365f93 (#17439): the exemption is keyed (path, function name); a second def of that name
        # in the same file would ride it, so a marker that resolves to more than one definition is RED
        ("t_4158c66e: a read-probe marker naming a function defined twice (py) is RED",
         {"r.py": READPROBE_PY + "\ndef _read(h):\n    subprocess.run(['ssh', h, 'make'])\n"}, [], 1),
        ("t_4158c66e: a read-probe marker naming a function defined twice (sh) is RED",
         {"r.sh": READPROBE_SH + "read_host() {\n  ssh -o BatchMode=yes \"$1\" 'make'\n}\n"}, [], 1),
        ("t_4158c66e: a same-named method in a class is another scope, the marked def stays GREEN",
         {"r.py": READPROBE_PY + "\nclass C:\n    def _read(self):\n        return 1\n"}, [], 0),
        ("t_d365f4fd: ssh argv bound in the outer def, spawned in a nested def is RED", {"c.py": CL_CLOSURE}, [], 1),
        ("t_d365f4fd: notes-sync shape (*opts argv, nested once()) is RED", {"c.py": CL_STAR_CLOSURE}, [], 1),
        ("t_d365f4fd: a closure spawning with the reservation dict literal is GREEN", {"c.py": CL_CLOSURE_GATED}, [], 0),
        ("t_d365f4fd: a nested def that binds argv itself (assign, param) inherits no head -> GREEN",
         {"c.py": CL_LOCAL_REBIND}, [], 0),
        ("t_d365f4fd: a class body is not an enclosing function (method sees no class argv) -> GREEN",
         {"c.py": CL_CLASS_BODY}, [], 0),
        ("t_d365f4fd: a dict name bound by the nested def (param, `global`) shadows the parent's `cmds['a']` -> GREEN",
         {"c.py": CL_DICT_REBIND}, [], 0),
        # t_667c1690: command position
        ("t_667c1690: the 27 false-positive row shapes (read target, [ = ssh ], prose, GIT_SSH_COMMAND, python "
         "heredoc, systemctl reload ssh, page text) are no spawn -> GREEN", {"fp.sh": CP_FP_SH}, [], 0),
        ("t_667c1690: real spawn shapes are kept: exactly 9 ssh, count 9 is GREEN", {"k.sh": CP_KEEP_SH},
         [row("k.sh", "<top>", "ssh", 9)], 0),
        ("t_667c1690: real spawn shapes are kept: count 8 is RED", {"k.sh": CP_KEEP_SH},
         [row("k.sh", "<top>", "ssh", 8)], 1),
        ("t_667c1690: flock / taskset / chrt / a path wrapper / a retry function are transparent: 5 ssh, count 5 GREEN",
         {"w.sh": CP_WRAP_SH}, [row("w.sh", "<top>", "ssh", 5)], 0),
        ("t_667c1690: the same 5 wrapped ssh with count 4 is RED", {"w.sh": CP_WRAP_SH}, [row("w.sh", "<top>", "ssh", 4)],
         1),
        ("t_6e5d04b6: a function running \"$1\" / \"$@\" through `<cmd> .. bash -c` / `sh -c` counts its ssh: no row RED",
         {"g.sh": CP_BASHC_SH}, [], 1),
        ("t_6e5d04b6: the same 2 ssh through the -c wrappers, count 2 is GREEN", {"g.sh": CP_BASHC_SH},
         [row("g.sh", "<top>", "ssh", 2)], 0),
        ("t_667c1690: a refusal without ALLOC_RESERVATION before the spawn, same function, gates it -> GREEN",
         {"b.sh": RF_GATED}, [], 0),
        ("t_667c1690: the refusal AFTER the spawn does not gate it -> RED", {"b.sh": RF_AFTER}, [], 1),
        ("t_667c1690: a check that does not exit/return does not gate -> RED", {"b.sh": RF_NO_EXIT}, [], 1),
        ("t_667c1690: a top-level refusal does not gate a function's spawn (same-scope rule) -> RED",
         {"b.sh": RF_OTHER_SCOPE}, [], 1),
        # t_667c1690: row classes
        ("t_667c1690: readprobe row, ssh with timeout= (py) is GREEN, past any date", {"r.py": RC_PY_PROBE},
         [crow("r.py", "_read", "ssh", "readprobe")], 0),
        ("t_667c1690: readprobe row, ssh with no timeout (py) is RED", {"r.py": RC_PY_PROBE_UNBOUNDED},
         [crow("r.py", "_read", "ssh", "readprobe")], 1),
        ("t_667c1690: readprobe row, ssh through a helper that passes timeout= is GREEN", {"r.py": RC_PY_PROBE_HELPER},
         [crow("r.py", "probe", "ssh", "readprobe")], 0),
        ("t_667c1690: readprobe row, a Popen the function reaps with communicate(timeout=) is GREEN",
         {"r.py": RC_PY_PROBE_REAPED}, [crow("r.py", "stream", "ssh", "readprobe")], 0),
        ("t_667c1690: readprobe row, a blocking pipe read before wait(timeout=) is RED (Prism b87dc1d981d6)",
         {"r.py": RC_PY_PROBE_READ_WAIT}, [crow("r.py", "stream", "ssh", "readprobe")], 1),
        ("t_667c1690: readprobe row on a function that also docker-runs is RED", {"r.py": RC_PY_PROBE_DOCKER},
         [crow("r.py", "_read", "ssh", "readprobe"), row("r.py", "_read", "docker-run")], 1),
        ("t_667c1690: readprobe row, `timeout 20 ssh` (sh) is GREEN", {"r.sh": RC_SH_PROBE},
         [crow("r.sh", "read_host", "ssh", "readprobe")], 0),
        ("t_667c1690: readprobe row, ssh -o ConnectTimeout alone (sh) is RED: it bounds the connect only",
         {"r.sh": RC_SH_PROBE_CT}, [crow("r.sh", "read_host", "ssh", "readprobe")], 1),
        ("t_667c1690: readprobe row, ssh \"${SSH_OPTS[@]}\" set to -o ConnectTimeout (sh) is RED",
         {"r.sh": RC_SH_PROBE_VAR}, [crow("r.sh", "read_host", "ssh", "readprobe")], 1),
        ("t_667c1690: readprobe row, ConnectTimeout + 'nohup python3 train.py &' (Apollo's miss) is RED",
         {"r.sh": RC_MISS_DETACH}, [crow("r.sh", "run", "ssh", "readprobe")], 1),
        ("t_667c1690: readprobe row, timeout 60 + a nohup ... & remote command is RED (detaches)",
         {"r.sh": RC_MISS_DETACH_T}, [crow("r.sh", "run", "ssh", "readprobe")], 1),
        ("t_667c1690: readprobe row, timeout 600 (over 300 s) is RED", {"r.sh": RC_SH_PROBE_LONG},
         [crow("r.sh", "read_host", "ssh", "readprobe")], 1),
        ("t_667c1690: readprobe row, remote command \"$cmd\" (not visible) is RED", {"r.sh": RC_SH_PROBE_HIDDEN},
         [crow("r.sh", "read_host", "ssh", "readprobe")], 1),
        ("t_667c1690: readprobe row, ssh backgrounded with a local & is RED", {"r.sh": RC_SH_PROBE_LOCAL_BG},
         [crow("r.sh", "read_host", "ssh", "readprobe")], 1),
        ("t_667c1690: readprobe row, remote setsid is RED", {"r.sh": RC_SH_PROBE_SETSID},
         [crow("r.sh", "read_host", "ssh", "readprobe")], 1),
        ("t_667c1690: readprobe row, python timeout=900 is RED", {"r.py": RC_PY_PROBE_LONG},
         [crow("r.py", "_read", "ssh", "readprobe")], 1),
        ("t_667c1690: readprobe row, python timeout=<parameter with no default> is RED (any caller value)",
         {"r.py": RC_PY_PROBE_PARAM}, [crow("r.py", "_read", "ssh", "readprobe")], 1),
        ("t_667c1690: readprobe row, timeout=<module constant 45> and an f-string remote in a local is GREEN",
         {"r.py": RC_PY_PROBE_DEFAULT}, [crow("r.py", "_read", "ssh", "readprobe")], 0),
        ("t_667c1690: readprobe row, remote command a parameter (not visible) is RED", {"r.py": RC_PY_PROBE_HIDDEN},
         [crow("r.py", "_read", "ssh", "readprobe")], 1),
        ("t_667c1690: readprobe row, remote docker run -d is RED", {"r.py": RC_PY_PROBE_DOCKER_D},
         [crow("r.py", "_read", "ssh", "readprobe")], 1),
        ("t_667c1690: readprobe row, unbounded ssh (sh) is RED", {"r.sh": RC_SH_PROBE_UNBOUNDED},
         [crow("r.sh", "read_host", "ssh", "readprobe")], 1),
        ("t_6e5d04b6: readprobe row, timeout 60 ssh -f (client backgrounds, nothing bounded) is RED",
         {"r.sh": RC_SH_PROBE_FORK}, [crow("r.sh", "read_host", "ssh", "readprobe")], 1),
        ("t_6e5d04b6: readprobe row, -f inside a flag group (ssh -qfT) is RED",
         {"r.sh": RC_SH_PROBE_FORK_GROUP}, [crow("r.sh", "read_host", "ssh", "readprobe")], 1),
        ("t_6e5d04b6: readprobe row, -o ForkAfterAuthentication=yes is RED",
         {"r.sh": RC_SH_PROBE_FORK_OPT}, [crow("r.sh", "read_host", "ssh", "readprobe")], 1),
        ("t_6e5d04b6: readprobe row, a remote command piped to `at now` is RED",
         {"r.sh": RC_SH_PROBE_AT}, [crow("r.sh", "read_host", "ssh", "readprobe")], 1),
        ("t_6e5d04b6: readprobe row, a remote `batch < job` is RED",
         {"r.sh": RC_SH_PROBE_BATCH}, [crow("r.sh", "read_host", "ssh", "readprobe")], 1),
        ("t_6e5d04b6: readprobe row, python ['ssh', '-f', ..] with timeout=20 is RED",
         {"r.py": RC_PY_PROBE_FORK}, [crow("r.py", "_read", "ssh", "readprobe")], 1),
        ("t_6e5d04b6: readprobe row, -p / -F operands and ForkAfterAuthentication=no are no fork -> GREEN",
         {"r.sh": RC_SH_PROBE_NOFORK}, [crow("r.sh", "read_host", "ssh", "readprobe")], 0),
        # t_c0c32993: what the lint can see
        ("t_c0c32993: readprobe row, the command is a parameter every caller fills with a literal is GREEN",
         {"r.py": SV_CALLERS}, [crow("r.py", "_ssh", "ssh", "readprobe")], 0),
        ("t_c0c32993: readprobe row, one caller hands a command the file does not show is RED",
         {"r.py": SV_CALLER_HIDDEN}, [crow("r.py", "_ssh", "ssh", "readprobe")], 1),
        ("t_c0c32993: readprobe row, one caller hands a command that detaches is RED",
         {"r.py": SV_CALLER_DETACH}, [crow("r.py", "_ssh", "ssh", "readprobe")], 1),
        ("t_c0c32993: readprobe row, one caller asks for timeout=900 is RED",
         {"r.py": SV_CALLER_LONG}, [crow("r.py", "_ssh", "ssh", "readprobe")], 1),
        ("t_c0c32993: readprobe row, one caller asks for timeout=None is RED",
         {"r.py": SV_CALLER_NOBOUND}, [crow("r.py", "_ssh", "ssh", "readprobe")], 1),
        ("t_c0c32993: readprobe row, the helper is also used as a value (its callers are not all seen) is RED",
         {"r.py": SV_AS_VALUE}, [crow("r.py", "_ssh", "ssh", "readprobe")], 1),
        ("t_c0c32993: readprobe row, a local arm or an ssh arm with a literal command is GREEN",
         {"r.py": SV_ARMS}, [crow("r.py", "_read", "ssh", "readprobe")], 0),
        ("t_c0c32993: readprobe row, the ssh arm's command is not visible is RED",
         {"r.py": SV_ARM_HIDDEN}, [crow("r.py", "_read", "ssh", "readprobe")], 1),
        ("t_c0c32993: readprobe row, a literal rebound by a loop is RED",
         {"r.py": SV_LOOP}, [crow("r.py", "_read", "ssh", "readprobe")], 1),
        ("t_c0c32993: readprobe row, an argv changed by index is RED",
         {"r.py": SV_CHANGED}, [crow("r.py", "_read", "ssh", "readprobe")], 1),
        ("t_c0c32993: readprobe row, a remote program built by a helper with string + is GREEN",
         {"r.py": SV_STR_ADD}, [crow("r.py", "_read", "ssh", "readprobe")], 0),
        ("t_c0c32993: readprobe row, timeout=min(300, <unread>) is GREEN",
         {"r.py": SV_MIN}, [crow("r.py", "_read", "ssh", "readprobe")], 0),
        ("t_c0c32993: readprobe row, timeout=min(<unread>, <unread>) is RED",
         {"r.py": SV_MIN_UNREAD}, [crow("r.py", "_read", "ssh", "readprobe")], 1),
        ("t_c0c32993: readprobe row, a quoted remote script over several lines (sh) is GREEN",
         {"r.sh": SV_SH_LINES}, [crow("r.sh", "read_host", "ssh", "readprobe")], 0),
        ("t_c0c32993: readprobe row, a detach inside that script (sh) is RED",
         {"r.sh": SV_SH_LINES_DETACH}, [crow("r.sh", "read_host", "ssh", "readprobe")], 1),
        *((f"t_c0c32993: readprobe row, remote command {what} is {'RED' if rc else 'GREEN'}",
           {("r.sh" if what.startswith("sh: ") else "r.py"): src},
           [crow("r.sh", "read_host", "ssh", "readprobe") if what.startswith("sh: ") else crow("r.py", "_read", "ssh", "readprobe")],
           rc) for what, src, rc in SV_HIDDEN),
        ("t_667c1690: readprobe row of kind docker-run is RED", {"r.py": RC_PY_PROBE_DOCKER},
         [crow("r.py", "_read", "ssh", "readprobe"), crow("r.py", "_read", "docker-run", "readprobe")], 1),
        ("t_667c1690: control row on a fixed-host restart (sh) is GREEN", {"c.sh": RC_SH_CONTROL},
         [crow("c.sh", "restart", "ssh", "control")], 0),
        ("t_667c1690: control row, ssh pool-x9 'make -j32 all' (Apollo's miss) is RED: make is no control verb",
         {"c.sh": RC_MISS_BUILD}, [crow("c.sh", "build", "ssh", "control")], 1),
        ("t_667c1690: control row, docker restart && docker logs | tail || true is GREEN",
         {"c.sh": RC_SH_CONTROL_DOCKER_OK}, [crow("c.sh", "restart", "ssh", "control")], 0),
        ("t_667c1690: control row, remote docker run is RED", {"c.sh": RC_SH_CONTROL_DOCKER_RUN},
         [crow("c.sh", "restart", "ssh", "control")], 1),
        ("t_667c1690: control row, remote command \"$@\" (not visible) is RED", {"c.sh": RC_SH_CONTROL_HIDDEN},
         [crow("c.sh", "restart", "ssh", "control")], 1),
        ("t_667c1690: control row, python 'sudo systemctl restart ' + unit is GREEN", {"c.py": RC_PY_CONTROL},
         [crow("c.py", "restart", "ssh", "control")], 0),
        ("t_667c1690: control row, python 'bash -s' fed a script on stdin is RED", {"c.py": RC_PY_CONTROL_PIPE},
         [crow("c.py", "go", "ssh", "control")], 1),
        ("t_667c1690: control row whose function calls pick_host (sh) is RED", {"c.sh": RC_SH_CONTROL_PICK},
         [crow("c.sh", "restart", "ssh", "control")], 1),
        ("t_667c1690: control row whose function calls choose_host (py) is RED", {"c.py": RC_PY_CONTROL_PICK},
         [crow("c.py", "go", "ssh", "control")], 1),
        ("t_667c1690: control row whose function calls an alloc helper (py) is RED", {"c.py": RC_PY_CONTROL_ALLOC},
         [crow("c.py", "go", "ssh", "control")], 1),
        ("t_667c1690: control row on a function that also docker-runs is RED", {"c.sh": RC_SH_CONTROL_DOCKER},
         [crow("c.sh", "restart", "ssh", "control"), row("c.sh", "restart", "docker-run")], 1),
        ("t_667c1690: control row of kind docker-run is RED", {"c.sh": RC_SH_CONTROL_DOCKER},
         [crow("c.sh", "restart", "ssh", "control"), crow("c.sh", "restart", "docker-run", "control")], 1),
        ("t_667c1690: safety-drill rows in a registered drill and the remote script it runs are GREEN",
         {"scripts/x-restore-drill.py": RC_SD_PY, "scripts/x-restore-drill-remote.sh": RC_SD_REMOTE,
          "config/backup-lanes.json": RC_SD_REG},
         [crow("scripts/x-restore-drill.py", "ssh", "ssh", "safety-drill"),
          crow("scripts/x-restore-drill-remote.sh", "<top>", "docker-run", "safety-drill")], 0),
        ("t_667c1690: safety-drill row in a file no drill registry names is RED",
         {"scripts/x-restore-drill.py": RC_SD_PY, "config/backup-lanes.json": "{}"},
         [crow("scripts/x-restore-drill.py", "ssh", "ssh", "safety-drill")], 1),
        ("t_667c1690: safety-drill row whose function picks its host is RED",
         {"scripts/x-restore-drill.py": RC_SD_PICK, "config/backup-lanes.json": RC_SD_REG},
         [crow("scripts/x-restore-drill.py", "ssh", "ssh", "safety-drill")], 1),
        ("t_7d8de899: docker run in a help text printed to stderr is no spawn -> GREEN", {"h.sh": PH_HELP}, [], 0),
        ("t_7d8de899: the same with a quoted delimiter and the redirect last -> GREEN",
         {"h.sh": PH_HELP.replace(">&2 <<EOF", "<<'EOF' >&2").replace("\\$(", "$(")}, [], 0),
        *((f"t_7d8de899: the same text is RED when it can run: {opener}", {"h.sh": PH_HELP.replace("cat >&2 <<EOF", opener)}, [], 1)
          for opener in ("cat <<EOF", "cat > /tmp/x.sh <<EOF", "cat <<EOF | sh", "sh >&2 <<EOF", "ssh nas cat >&2 <<EOF")),
        ("t_7d8de899: an unescaped $( .. ) in the printed text runs -> RED",
         {"h.sh": PH_HELP.replace("Start as root:", "Up: $(\nssh ci-box job\n)")}, [], 1),
        ("t_7d8de899: a spawn after the printed text is RED", {"h.sh": PH_HELP + "docker run img\n"}, [], 1),
        ("t_7d8de899: a printed-text opener inside another heredoc's body hides nothing after it -> RED",
         {"h.sh": "#!/bin/sh\npython3 - <<'PY'\ncat >&2 <<EOF\nPY\ndocker run img\n"}, [], 1),
        ("t_7d8de899: a method named open_session is no spawn -> GREEN",
         {"s.py": "def go(store, launch):\n    return store.open_session(launch)\n"}, [], 0),
        ("t_915772da: fixed-host rows with their own reasons are GREEN (command not visible, no bound; systemd-run)",
         {"f.py": FH_SSH, "u.sh": FH_UNIT},
         [frow("f.py", "ask", "ssh", FH_WHY), frow("u.sh", "<top>", "systemd-run", FH_WHY + " (unit)")], 0),
        ("t_915772da: a second site under a fixed-host row is RED", {"f.py": FH_SSH + FH_SSH.split("\n\n\n", 1)[1].replace(
            "    subprocess", "    subprocess.run(['ssh', 'nas', cmd])\n    subprocess")},
         [frow("f.py", "ask", "ssh", FH_WHY)], 1),
        ("t_915772da: fixed-host rows that repeat one reason are RED, each", {"f.py": FH_SSH, "g.py": FH_SSH},
         [frow("f.py", "ask", "ssh", FH_WHY), frow("g.py", "ask", "ssh", FH_WHY.replace(" ", "  "))], 1),
        ("t_915772da: fixed-host row with a short reason is RED", {"f.py": FH_SSH},
         [frow("f.py", "ask", "ssh", "runs on the nas")], 1),
        ("t_915772da: fixed-host row whose function picks its host is RED", {"f.py": FH_PICK},
         [frow("f.py", "ask", "ssh", FH_WHY)], 1),
        ("t_915772da: fixed-host row of kind docker-run is RED, and so is the ssh row beside it",
         {"c.sh": RC_SH_CONTROL_DOCKER}, [frow("c.sh", "restart", "ssh", FH_WHY),
                                          frow("c.sh", "restart", "docker-run", FH_WHY + " too")], 1),
        ("t_667c1690: own-allocator row in a file importing ci_authority is GREEN", {"p.py": RC_OWN_ALLOC},
         [crow("p.py", "ssh", "ssh", "own-allocator")], 0),
        ("t_667c1690: own-allocator row in a file importing no allocator is RED", {"p.py": RC_OWN_ALLOC_NONE},
         [crow("p.py", "ssh", "ssh", "own-allocator")], 1),
        ("t_667c1690: a classed row whose site is gone is stale -> RED", {"c.sh": "#!/bin/bash\ntrue\n"},
         [crow("c.sh", "restart", "ssh", "control")], 1),
        # t_4bb97725: only test, true, id and sha256sum pass with no row; a row that still counts such a site is stale
        *((f"t_4bb97725: no row, sh remote command {cmd!r} is {'RED' if rc else 'GREEN'}",
           {"n.sh": f'#!/bin/bash\ngo() {{\n  ssh -o BatchMode=yes "$1" \'{cmd}\'\n}}\n'}, [], rc)
          for cmd, rc in NO_ROW_CASES),
        *((f"t_4bb97725: no row, sh words after the host {a!r} are {'RED' if rc else 'GREEN'}",
           {"n.sh": f'#!/bin/bash\ngo() {{\n  ssh -o BatchMode=yes "$1" {a}\n}}\n'}, [], rc) for a, rc in NO_ROW_ARGS),
        *((f"t_4bb97725: no row, py remote command {cmd!r} is {'RED' if rc else 'GREEN'}",
           {"n.py": f"import subprocess\n\ndef go(h):\n    subprocess.run(['ssh', h, {cmd!r}])\n"}, [], rc)
          for cmd, rc in NO_ROW_CASES),
        ("t_4bb97725: a row on a site that needs none is stale -> RED", {"n.sh": NO_ROW_SH}, [row("n.sh", "go", "ssh")], 1),
        ("t_4bb97725: a dated row still covers python3 beside a bare true", {"n.sh": NO_ROW_SH_MIXED},
         [row("n.sh", "go", "ssh")], 0),
        ("t_4bb97725: that row removed is RED", {"n.sh": NO_ROW_SH_MIXED}, [], 1),
        ("t_4bb97725: no row, ssh -f h true (backgrounds itself) is RED",
         {"n.sh": NO_ROW_SH.replace("ssh ", "ssh -f ")}, [], 1),
        ("t_4bb97725: control row, test -f x && systemctl restart y is GREEN",
         {"c.sh": RC_SH_CONTROL.replace("sudo systemctl", "test -f /x && sudo systemctl")},
         [crow("c.sh", "restart", "ssh", "control")], 0),
        ("t_667c1690: a row with a class AND an expiry is malformed (blind)", {"c.sh": RC_SH_CONTROL},
         [dict(crow("c.sh", "restart", "ssh", "control"), expires="2027-01-15")], 2),
        ("t_667c1690: a row with an unknown class is malformed (blind)", {"c.sh": RC_SH_CONTROL},
         [crow("c.sh", "restart", "ssh", "forever")], 2),
        ("t_667c1690: an unclassed row with no expiry is malformed (blind)", {"c.sh": RC_SH_CONTROL},
         [{k: v for k, v in row("c.sh", "restart", "ssh").items() if k != "expires"}], 2),
    ]
    bad = 0
    for name, files, rows, want in cases:
        d = tree(files, rows)
        try:
            got_f = lint(d, d / ALLOWLIST, today)
            got = 1 if got_f else 0
        except (OSError, ValueError, KeyError) as e:
            got, got_f = 2, [str(e)]
        ok = got == want
        bad += not ok
        print(f"{'ok  ' if ok else 'FAIL'} {name} (rc {got}, want {want})" + ("" if ok else f": {got_f}"))
    # Prism 64813682c743: a duplicate row in a custom --allowlist is attributed to THAT file, not the default
    d = tree({"go.py": UNGATED_PY_SSH}, None)
    (d / "ci").mkdir(exist_ok=True)
    (d / "ci" / "custom-allow.json").write_text(json.dumps({"sites": [row("go.py", "go", "ssh"), row("go.py", "go", "ssh")]}))
    got_f = lint(d, d / "ci" / "custom-allow.json", today)
    ok = any(f.startswith("ci/custom-allow.json: duplicate row") for f in got_f) and \
        not any(f.startswith(ALLOWLIST + ": duplicate row") for f in got_f)
    print(f"{'ok  ' if ok else 'FAIL'} Prism 64813682c743: duplicate row names the selected allowlist: {got_f[:2]}")
    bad += not ok
    # --seed-allowlist from an empty tree refuses and leaves the existing inventory untouched
    d = tree({}, [row("pool.sh", "start", "docker-run")])
    before = (d / ALLOWLIST).read_text()
    rc = main(["--root", str(d), "--seed-allowlist"])
    ok = rc == 1 and (d / ALLOWLIST).read_text() == before
    print(f"{'ok  ' if ok else 'FAIL'} Prism r1: seed from an empty tree refuses, allowlist unchanged (rc {rc}, want 1)")
    bad += not ok
    # a read error during --seed-allowlist refuses (rc 2) and leaves the inventory untouched (#4330 r6, Prism
    # 33f6bb1fe4e4): one unreadable file must never silently delete its rows
    d = tree({"pool.sh": UNGATED_DOCKER, "x.sh": UNGATED_DOCKER}, [row("pool.sh", "start", "docker-run"),
                                                                  row("x.sh", "start", "docker-run")])
    before = (d / ALLOWLIST).read_text()
    (d / "x.sh").chmod(0)
    try:
        unreadable = not os.access(d / "x.sh", os.R_OK)
        rc = main(["--root", str(d), "--seed-allowlist"])
    finally:
        (d / "x.sh").chmod(0o644)
    ok = (rc == 2 and (d / ALLOWLIST).read_text() == before) if unreadable else True
    print(f"{'ok  ' if ok else 'FAIL'} #4330 r6: seed with an unreadable file refuses, allowlist unchanged "
          f"(rc {rc}, want 2)" + ("" if unreadable else " [skip: running as root, chmod 0 is still readable]"))
    bad += not ok
    # a quoted heredoc body is literal: its trailing `\\` is not folded into the terminator (#4330 r1 b0be01460a00)
    got = [(ln, t) for ln, t, _ in _sh_logical_lines(PR5_HEREDOC_TAIL)]
    ok = (4, "EOF") in got
    print(f"{'ok  ' if ok else 'FAIL'} #4330 r1: quoted heredoc body is not folded into its terminator: {got[2:4]}")
    bad += not ok
    # _heads past its 32-view cap keeps the spawn head whatever the set order (t_540a3e9a: PYTHONHASHSEED=2 lost
    # the ssh at element 63). A list in the worst order (spawn last) stands in for an unlucky hash seed.
    hst = _St()
    hst.argv["cmd"] = [("echo", str(i)) for i in range(40)] + [("ssh", "h", "j")]  # type: ignore  # a list: fixed worst order
    got = [h for h in _heads(ast.parse("cmd", mode="eval").body, hst) if _classify_argv(list(h))]
    ok = got == [["ssh", "h", "j"]]
    print(f"{'ok  ' if ok else 'FAIL'} t_540a3e9a: _heads past the 32-view cap keeps the ssh head in any order: {got}")
    bad += not ok
    # Prism 723aa276d5fc: a head _classify_argv accepts outranks heads that only carry a spawn word ('run')
    hst = _St()
    hst.argv["cmd"] = [("ssh", "h", "j")] + [("echo", "run", str(i)) for i in range(32)]  # type: ignore  # list order
    got = [h for h in _heads(ast.parse("cmd", mode="eval").body, hst) if _classify_argv(list(h))]
    ok = got == [["ssh", "h", "j"]]
    print(f"{'ok  ' if ok else 'FAIL'} Prism 723aa276d5fc: _heads cap keeps ssh over 32 echo-run heads: {got}")
    bad += not ok
    # Prism 8ca6f3c667ce: the cap ranks the COMPOSED head, so ('run','img') under ['docker'] + cmd (a spawn only once
    # composed) is not displaced by 32 ssh alternatives that compose to a non-spawning 'docker ssh ..'
    hst = _St()
    hst.argv["cmd"] = [("ssh", "h", str(i)) for i in range(32)] + [("run", "img")]  # type: ignore  # list order
    got = [h for h in _heads(ast.parse("['docker'] + cmd", mode="eval").body, hst) if _classify_argv(list(h))]
    ok = got == [["docker", "run", "img"]]
    print(f"{'ok  ' if ok else 'FAIL'} Prism 8ca6f3c667ce: _heads cap ranks the composed head (docker run kept): {got}")
    bad += not ok
    # Prism 753c64420f1d: two argv names. ('run','img') spawns only under a=('docker',), a LATER view than
    # views[0] (a=('echo',)); ranking b against views[0] alone sorted it last and the cap dropped it
    hst = _St()
    hst.argv["a"] = [("echo",), ("docker",)]  # type: ignore  # list order: echo is views[0]
    hst.argv["b"] = [("docker", str(i)) for i in range(16)] + [("run", "img")]  # type: ignore
    got = [h for h in _heads(ast.parse("a + b", mode="eval").body, hst) if _classify_argv(list(h))]
    ok = got == [["docker", "run", "img"]]
    print(f"{'ok  ' if ok else 'FAIL'} Prism 753c64420f1d: _heads cap ranks composed views across names: {got}")
    bad += not ok
    # Prism 7f9bc8fca3a7: `base + [cfg['a']]` does not read cfg['a'] into the head, so its 32 alternatives compose
    # to ONE docker head per base view; 32 identical docker views filled the cap and dropped every ssh head
    hst = _St()
    hst.argv["base"] = [("docker", "run", "img"), ("ssh", "h", "j")]  # type: ignore
    hst.argv["cfg['a']"] = [("x", str(i)) for i in range(32)]  # type: ignore
    got = sorted(h[0] for h in _heads(ast.parse("base + [cfg['a']]", mode="eval").body, hst) if _classify_argv(list(h)))
    ok = got == ["docker", "ssh"]
    print(f"{'ok  ' if ok else 'FAIL'} Prism 7f9bc8fca3a7: _heads dedups composed heads before the 32 cap: {got}")
    bad += not ok
    # Prism 6772d0283d54: every view's plain head is ['SSH', ..] (the *ssh* name), which out-ranked the program-name
    # head, so dedup by the winning head collapsed 32 echo views + 1 systemd-run view into one echo view
    hst = _St()
    hst.argv["ssh_prog"] = [(f"echo{i}",) for i in range(32)] + [("systemd-run",)]  # type: ignore
    got = sorted({k for h in _heads(ast.parse("[ssh_prog, 'ci-box', 'job']", mode="eval").body, hst)
                  for k in [_classify_argv(list(h))] if k})
    ok = got == ["ssh", "systemd-run"]
    print(f"{'ok  ' if ok else 'FAIL'} Prism 6772d0283d54: _heads cap keeps the program-name view's kind: {got}")
    bad += not ok
    # Prism c348201f0295: 32 docker-run heads all rank "classified" and filled the cap ahead of the one ssh head,
    # dropping the ssh KIND; one view per kind is reserved before the cap fills. Control: 31 (under the cap)
    for n in (32, 31):
        hst = _St()
        hst.argv["cmd"] = [("ssh", "h", "j")] + [("docker", "run", f"img{i}") for i in range(n)]  # type: ignore
        got = sorted({k for h in _heads(ast.parse("cmd", mode="eval").body, hst) for k in [_classify_argv(list(h))] if k})
        ok = got == ["docker-run", "ssh"]
        print(f"{'ok  ' if ok else 'FAIL'} Prism c348201f0295: _heads cap keeps every kind ({n} docker-run + ssh): {got}")
        bad += not ok
    # unreadable allowlist is blind (rc 2), never clean
    d = tree({"pool.sh": GATED_DOCKER}, None)
    (d / "fleet").mkdir()
    (d / ALLOWLIST).write_text("{not json")
    rc = main(["--root", str(d), "--today", "2026-10-15"])
    print(f"{'ok  ' if rc == 2 else 'FAIL'} unreadable allowlist is blind (rc {rc}, want 2)")
    bad += rc != 2
    bad += _selftest_check_allowlist(row, scratch)
    bad += _selftest_allowlist_format(row, scratch)
    # t_667c1690: a drop the command-position rule makes carries a reason; an argument of an unknown command does not.
    # The old-against-new comparison itself is `--differential REF`, run by hand (Apollo 15:30 12-18): not here.
    corpus = Path(tempfile.mkdtemp(prefix="spawn-site-drops-", dir=scratch))
    (corpus / "drop-ok.sh").write_text("#!/bin/bash\nfatal 3 \"ssh pool-x9 job failed\"\n")
    (corpus / "drop-unknown.sh").write_text("#!/bin/bash\nfrobnicate ssh pool-x9 job\n")
    # t_6e5d04b6: "quoted text, an argument of X" is a reason only for X in DROP_ARG_OK or a quiet file function
    (corpus / "drop-quoted-unknown.sh").write_text("#!/bin/bash\nnotify --send \"ssh pool-x9 job failed\"\n")
    (corpus / "drop-quoted-quiet.sh").write_text("#!/bin/bash\nmsg() { printf '%s\\n' \"$2\"; }\n"
                                                "msg --send \"ssh pool-x9 down\"\n")
    (corpus / "drop-quoted-runs.sh").write_text("#!/bin/bash\nin_guest() { \"$ORB\" -m g bash -c \"$1\"; }\n"
                                               "in_guest \"ssh pool-x9 job\"\n")
    for name, f, want in (("a message argument is dropped WITH a reason (quoted text)", "drop-ok.sh", True),
                          ("an argument of an unknown command has NO reason (the differential counts it missing)",
                           "drop-unknown.sh", False),
                          ("t_6e5d04b6: quoted text, an argument of an unknown command, has NO reason",
                           "drop-quoted-unknown.sh", False),
                          ("t_6e5d04b6: quoted text, an argument of a file function that runs nothing, has a reason",
                           "drop-quoted-quiet.sh", True),
                          ("t_6e5d04b6: quoted text handed to a function that runs it (bash -c \"$1\") is no drop",
                           "drop-quoted-runs.sh", False)):
        ok = bool(_drop_reasons(corpus, f)) == want
        bad += not ok
        print(f"{'ok  ' if ok else 'FAIL'} t_667c1690: {name}")
    print(f"selftest: {len(cases) + 13 + CHECK_ALLOWLIST_CASES + FORMAT_CASES - bad}/"
          f"{len(cases) + 13 + CHECK_ALLOWLIST_CASES + FORMAT_CASES} pass")
    return 1 if bad else 0


CHECK_ALLOWLIST_CASES = 5
FORMAT_CASES = 3


def _selftest_allowlist_format(row, scratch: Path | None = None) -> int:
    """t_48126606: the committed allowlist is byte-equal to its canonical dump; red names the first off line."""
    d = Path(tempfile.mkdtemp(prefix="spawn-allowlist-fmt-", dir=scratch))
    f = d / "allow.json"
    doc = {"sites": [row("scripts/a.sh", "<top>", "ssh"), row("scripts/b.sh", "<top>", "ssh")]}
    canon = json.dumps(doc, indent=2) + "\n"
    lines = canon.splitlines(keepends=True)
    off = next(i for i, ln in enumerate(lines) if '"scripts/b.sh"' in ln)
    lines[off] = lines[off][1:]   # one row line one space short (the wan-health-watch shape)
    bad = 0
    for name, text, want in (("canonical file is GREEN", canon, None),
                             ("one off-indent row line is RED, naming that line", "".join(lines), off + 1),
                             ("the real fleet/spawn-allowlist.json is canonical", None, None)):
        if text is None:
            # t_915772da: hermes-agent vendors this file at .github/router-core/, where DEFAULT_ROOT is not the repo root
            own = next((b for b in (DEFAULT_ROOT, *DEFAULT_ROOT.parents) if (b / ".git").exists()), DEFAULT_ROOT)
            got = allowlist_format_findings(own / ALLOWLIST)
        else:
            f.write_text(text)
            got = allowlist_format_findings(f, "allow.json")
        ok = (not got) if want is None else (len(got) == 1 and got[0].startswith(f"allow.json:{want}: "))
        bad += not ok
        print(f"{'ok  ' if ok else 'FAIL'} t_48126606: {name}" + ("" if ok else f": {got}"))
    shutil.rmtree(d, ignore_errors=True)
    return bad


def _selftest_check_allowlist(row, scratch: Path | None = None) -> int:
    """t_262713ff replay of #7443/#7445 (2026-10-28 04:30-04:38): two PRs off the same base each add the row for
    scripts/live-tree-git-maint.sh::<top>::ssh; the first merges; the second, graded against its own base, was green
    and main went red on the duplicate. --check-allowlist grades it against the main tip too."""
    d = Path(tempfile.mkdtemp(prefix="spawn-allowlist-dup-", dir=scratch))
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}   # git-env-scrub: a fixture repo only
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")

    def git(*a):
        return subprocess.run(["git", "-C", str(d), *a], capture_output=True, text=True, env=env, check=True).stdout

    def commit(rows, msg):
        (d / "fleet").mkdir(exist_ok=True)
        (d / ALLOWLIST).write_text(json.dumps({"sites": rows}, indent=1) + "\n")
        git("add", ALLOWLIST)
        git("commit", "-q", "--only", "-m", msg, "--", ALLOWLIST)   # scoped: gate 89 (shared-index-committer)
        return git("rev-parse", "HEAD").strip()

    old = row("scripts/old.sh", "<top>", "ssh")
    dup = row("scripts/live-tree-git-maint.sh", "<top>", "ssh")
    git("init", "-q")
    base = commit([old], "base")
    pr_a = commit([old, dup], "#7443 adds the row")          # merged first: main tip
    git("checkout", "-q", "-b", "b", base)
    pr_b = commit([old, dup], "#7445 adds the same row")     # the duplicate fix, green against its own base
    bad = 0

    def case(name, want, base_ref, main_ref, rows=None):
        nonlocal bad
        if rows is not None:
            (d / ALLOWLIST).write_text(json.dumps({"sites": rows}))
        got_f = check_allowlist(d, d / ALLOWLIST, base_ref, main_ref)
        got = 1 if got_f else 0
        ok = got == want
        bad += not ok
        print(f"{'ok  ' if ok else 'FAIL'} t_262713ff: {name} (rc {got}, want {want})" + ("" if ok else f": {got_f}"))

    case("second PR adding a row main already has is RED", 1, base, pr_a)
    case("the same PR before the first merged (main = base) is GREEN", 0, base, base)
    git("checkout", "-q", pr_a)
    case("the PR that merged first, graded at main, is GREEN (its row is main's own)", 0, base, pr_a)
    case("a key twice in this tree's file is RED", 1, pr_a, pr_a, rows=[old, dup, dup])
    git("checkout", "-q", "--", ALLOWLIST)
    try:
        check_allowlist(d, d / ALLOWLIST, base, "0" * 40)
        ok = False
    except ValueError:
        ok = True
    bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} t_262713ff: an unreadable --main ref is blind, never clean")
    del pr_b
    shutil.rmtree(d, ignore_errors=True)
    return bad


def _allowlist_rows_by_path(text: str) -> dict:
    """{path: its allowlist rows, canonical} for lint_scope.own_registry_rows (t_109bdf21)."""
    by = defaultdict(list)
    for r in (json.loads(text).get("sites") or []) if text.strip() else []:
        by[r.get("path", "")].append(json.dumps(r, sort_keys=True))
    return {p: sorted(v) for p, v in by.items()}


def run_differential(root: Path, ref: str) -> int:
    """--differential REF (t_667c1690): the whole-tree comparison with the lint at REF, run by hand (Apollo 15:30
    12-18: no CI row). rc 0 no site missing, 1 a site missing, 2 the lint at REF cannot be read."""
    if not ref.strip():   # an empty ref would read the index (`git show :path`): never a comparison
        print("FAIL: --differential needs a git ref (e.g. origin/main)")
        return 2
    status, missing = differential([root], ref)
    for f, ln, k, why in DIFF_DROPS:
        print(f"dropped {f}:{ln} {k}: {why}")
    for f, ln, k in missing:
        print(f"MISSING {f}:{ln} {k}: the base lint counts it, this one does not, and no drop reason applies")
    print(f"differential vs {ref}: {status}; sites: {DIFF_COUNTS[0]} at {ref}, {DIFF_COUNTS[1]} here; "
          f"{len(DIFF_DROPS)} dropped with a reason, {len(missing)} base-lint sites missing")
    if status.startswith("skip:") and not status.endswith("is this file"):
        print(f"FAIL: the base lint at {ref} could not be read, so nothing was compared (fail closed)")
        return 2
    return 1 if missing else 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    ap.add_argument("--allowlist", type=Path)
    ap.add_argument("--today")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--seed-allowlist", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--differential", metavar="REF",
                    help="t_667c1690, run by hand: this lint finds every site the lint at git REF finds in the tree, "
                         "each drop listed with its reason; rc 1 on a site missing, 2 when REF's lint is unreadable")
    ap.add_argument("--check-allowlist", action="store_true")
    ap.add_argument("--base")
    ap.add_argument("--main")
    a = ap.parse_args(argv)
    if a.selftest or a.differential is not None:   # the fixture corpus, or the by-hand differential (t_667c1690)
        return selftest() if a.selftest else run_differential(a.root.resolve(), a.differential)
    root = a.root.resolve()
    allow = a.allowlist or root / ALLOWLIST
    if a.check_allowlist:
        if not (a.base and a.main):
            ap.error("--check-allowlist needs --base <PR base ref> and --main <main tip ref>")
        try:
            findings = check_allowlist(root, allow, a.base, a.main)
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as e:
            print(f"lint-spawn-site: --check-allowlist blind: {e}", file=sys.stderr)
            return 2
        for f in findings:
            print(f)
        return 1 if findings else 0
    if a.seed_allowlist:
        return seed(root, allow)
    if a.list:
        markers, probes = {}, {}
        read, sites = collect_sites(root, markers=markers, probes=probes)
        oneshot, _ = _oneshot_ok(markers)
        readprobe, _ = _readprobe_ok(probes, sites)
        no_row = no_row_sites(root, sites)
        for p, s, k, ln, g in sites:
            v = "gated  " if g else ("oneshot" if k == "ssh" and p in oneshot else
                                     "readprobe" if k == "ssh" and (p, s) in readprobe else
                                     "no-row " if (p, s, k, ln, g) in no_row else "UNGATED")
            print(f"{v} {k:15} {p}:{ln} {s}")
        print(f"# {read} files read, {len(sites)} spawn sites, {sum(not x[4] for x in sites)} ungated")
        return 0
    today = dt.date.fromisoformat(a.today) if a.today else dt.date.today()
    if not root.is_dir():
        print(f"lint-spawn-site: scan root {root} is not a directory: a lint that scans nothing is red (S6)")
        return 1
    # t_109bdf21: on a pull_request run only findings in the PR's own files fail; main's print as INFO.
    # An allowlist edit owns the paths whose rows it changed (a dropped row cannot hide the site it exposes).
    # The base scan and the row ownership read the SAME policy file the head scan used (the selected --allowlist,
    # repo-relative); one outside the repo or absent at base grades the whole tree (Prism 048d29f5be75).
    import lint_scope
    sc = lint_scope.from_env(root, "spawn-site-lint", inputs=["scripts/lint-spawn-site.py", SINGLETONS, DOOR_SITES])
    # The SELECTED path, not its symlink target (Prism efcb3903ef49): a PR that repoints a symlinked allowlist
    # changes that path, and the base scan must read the base revision's link (and so its old target).
    allow_rel = ""
    for anchor in (root, Path(os.path.abspath(a.root))):
        try:
            allow_rel = Path(os.path.normpath(os.path.abspath(allow))).relative_to(anchor).as_posix()
            break
        except ValueError:
            continue
    if not allow_rel:
        try:
            allow_rel = (allow.parent.resolve() / allow.name).relative_to(root).as_posix()
        except (ValueError, OSError):
            allow_rel = ""
    if sc.pr and not allow_rel:
        sc.force_full(f"--allowlist {allow} is outside the repo: base cannot supply it; full tree (fail closed)")
    elif sc.pr and not lint_scope.inside(root, allow):
        # a link (or linked dir) that leaves the repo: base would read the SAME outside file the head read, so the
        # base scan would run under head policy (Prism a573b8bf9a89)
        sc.force_full(f"--allowlist {allow_rel} resolves outside the repo; full tree (fail closed)")
    elif sc.pr and not sc._at_base(allow_rel):
        sc.force_full(f"--allowlist {allow_rel} is not readable at base {sc.base[:12]}; full tree (fail closed)")
    sc.own_registry_rows(allow_rel, _allowlist_rows_by_path)
    # t_6ba9f9f3: a PR run parses only pr_scan_set (the verdict-equivalent set); lint_scope's base run reads the same
    # set through PR_ONLY_ENV. A run that turns full after the split (rule S, a failed base run) is re-linted whole.
    only, scratch = None, None
    if os.environ.get(PR_ONLY_ENV):   # this IS the base run of a narrowed PR run: the same scan set
        only = set(n for n in Path(os.environ[PR_ONLY_ENV]).read_text(encoding="utf-8").split("\0") if n)
    elif sc.pr:
        try:
            rows = [r.get("path", "") for r in load_allowlist(allow)] + [r["path"] for r in load_door_sites(root)] \
                + [r["path"] for r in load_singletons(root, today)[1].values()]
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            rows = None   # the whole-tree lint below reports it (blind)
        only, why = pr_scan_set(root, sc, rows) if rows is not None else (None, "a policy file is unreadable")
        print(f"spawn-site: pr scan: {'whole tree (' + why + ')' if only is None else why}", file=sys.stderr)
        if only is not None:
            scratch = tempfile.mkdtemp(prefix="spawn-site-only-")
            only_file = Path(scratch) / "only"
            only_file.write_text("\0".join(sorted(only)), encoding="utf-8")
            os.environ[PR_ONLY_ENV] = str(only_file)
    try:
        findings = lint(root, allow, today, only=only)
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as e:
        print(f"lint-spawn-site: blind: {e}", file=sys.stderr)
        return 2

    def _base_args(br):
        base_allow = Path(br) / allow_rel
        if not lint_scope.inside(br, base_allow):   # base's link escapes its worktree (absolute / ../ target)
            raise RuntimeError(f"--allowlist {allow_rel} at base resolves outside the base tree")
        return ["--root", br, "--allowlist", base_allow, "--today", today.isoformat()]
    # RULE B: base's own lint-spawn-site.py on the base tree
    # RULE P2: owner = the text up to the FIRST ':' (every finding shape here is `<path>:...`)
    try:
        findings = sc.split(findings, base_args=_base_args, base_parse=lambda out: [ln for ln in out.splitlines() if ln],
                            owner_delim=":")
    finally:
        if scratch:
            os.environ.pop(PR_ONLY_ENV, None)
            shutil.rmtree(scratch, ignore_errors=True)
    if scratch and not sc.pr:   # full after a narrowed parse: every finding of the whole tree fails, as before
        print("spawn-site: pr scan: the run turned full; re-linting the whole tree", file=sys.stderr)
        try:
            findings = lint(root, allow, today)
        except (OSError, ValueError, KeyError, json.JSONDecodeError) as e:
            print(f"lint-spawn-site: blind: {e}", file=sys.stderr)
            return 2
    for f in findings:
        print(f)
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
