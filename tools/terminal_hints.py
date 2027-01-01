"""Output-pattern failure hints for the terminal tool.

Extends the exit-code semantics table in ``terminal_tool`` with a bounded scan of failed-command
output mapped to ONE short, actionable recovery hint. Rules: only fires on non-zero exit; first
match wins, patterns ordered by observed production frequency; scans only the first
``_SCAN_CHARS`` so hints key on error headers, not deep context (the one exception, the
wrapper's own failed ``cd``, reads the last line of the final ``_SCAN_CHARS``); hints state the
*next action* in 1-2 sentences; pure function, no I/O or config reads (``process_limit_note``
reads this process's cgroup, once the output says a fork was refused).
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Callable, Optional

_SCAN_CHARS = 4000


def _regex_hint(pattern: str, message: str | Callable[[str], str], flags: int = 0) -> Callable[[str, str], Optional[str]]:
    """Hint firing when ``pattern`` matches; ``{0}`` = first group, or ``message(group1)``."""
    rx = re.compile(pattern, flags)

    def hint(command: str, output: str) -> Optional[str]:
        m = rx.search(output)
        if m:
            return message.format(*m.groups()) if isinstance(message, str) else message(m.group(1))
        return None

    return hint


# Most `command not found` hits are bare `python` on python3-only distros.
_MISSING_COMMAND_HINTS = {
    "python": "This system has no bare `python` — use `python3`, or the project venv's "
              "interpreter (e.g. .venv/bin/python).",
    "pip": "This system has no bare `pip` — use `pip3`, `python3 -m pip`, or the project venv's "
           "pip (e.g. .venv/bin/pip).",
}


_MISSING_COMMAND_RE = re.compile(r"(?:bash: line \d+: |bash: |sh: \d*:? ?)?([\w.+-]+): command not found")


def missing_command(output: str) -> Optional[str]:
    """The command name in the first ``<name>: command not found`` of a failed command's output, or None."""
    m = _MISSING_COMMAND_RE.search((output or "")[:_SCAN_CHARS])
    return m.group(1) if m else None


def _missing_command_hint(missing: str) -> str:
    return _MISSING_COMMAND_HINTS.get(missing) or (
        f"`{missing}` is not installed or not on PATH. Verify with `which {missing}`; install it "
        "or use an absolute path instead of retrying the same command.")


# Ordered by production frequency — first match wins.
_OUTPUT_HINTS: list[Callable[[str, str], Optional[str]]] = [
    # gh version drift; gh already prints the valid field list.
    _regex_hint(r'Unknown JSON field: "?(\w+)',
                "The installed gh does not support the JSON field '{0}'. The valid field list is "
                "printed in the output above — retry using only fields from that list."),
    _regex_hint(r"^CONFLICT |Automatic merge failed|needs merge",
                "Git merge conflict. Do not retry this command. Resolve the conflicted files "
                "listed above (edit, then `git add`), then continue (`git rebase --continue` / "
                "commit the merge) — or abort with `--abort`.", re.MULTILINE),
    _regex_hint(_MISSING_COMMAND_RE.pattern, _missing_command_hint),
    # Almost always a venv-activation slip, not a missing dependency.
    _regex_hint(r"(?:ModuleNotFoundError|ImportError): No module named '?([\w.]+)",
                "Python cannot import '{0}'. Most often the wrong interpreter is running: "
                "activate the project venv (e.g. `source .venv/bin/activate`) or invoke its python "
                "directly. Only pip install if the package is genuinely absent from that venv."),
    _regex_hint(r"(?:fatal|error):.*?'([^']+)' already exists",
                "'{0}' already exists — retrying unchanged will keep failing. Reuse it, choose "
                "another name, or delete it first if it is genuinely stale."),
    _regex_hint(r"API rate limit|was submitted too quickly",
                "GitHub API rate limit hit — immediate retries will keep failing. Continue with "
                "other work and retry this operation later."),
    _regex_hint(r"Permission denied|EACCES",
                "Permission denied. Check ownership/mode of the target path (`ls -la`); prefer a "
                "user-writable location. Only escalate to sudo if the task genuinely requires it."),
]

# Exit-code-only hints for codes the terminal_tool semantics table does not
# cover per-command. Checked after output patterns.
_EXIT_CODE_HINTS: dict[int, str] = {
    126: "Exit 126: the file was found but is not executable — `chmod +x` it or invoke it via its interpreter (e.g. `bash script.sh`).",
    124: "Exit 124: the command hit its timeout; on the local and ssh backends its whole process group (background children included) was killed, TERM then KILL. Raise timeout={cap} or run it with background=true and collect it with process_manage(action=\"wait\", timeout=...).",
}

# The per-command wrapper runs ``builtin cd -- <cwd> || exit 126`` before the command when it
# may not fall back (an explicit workdir; terminal_backends/environment_session_env.py), so a 126 whose last line is bash's error
# for that ``cd`` means the command never ran: the working directory is the problem, and the
# chmod hint above sends the model after the wrong file. The shell path may start with a drive
# letter, and bash localizes "line N: " ("Zeile 2: ", "ligne 2 : ").
_WRAPPER_CD_FAILURE = re.compile(r"(?:[A-Za-z]:)?[^:\n]*: (?:[^:\n]+ \d+ ?: )?cd: (.+): ([^:\n]+)")


def _wrapper_cd_hint(output: str) -> Optional[str]:
    last_line = (output or "")[-_SCAN_CHARS:].rstrip().rsplit("\n", 1)[-1]
    m = _WRAPPER_CD_FAILURE.fullmatch(last_line)
    if not m:
        return None
    return (f"The command never ran: Hermes could not enter its working directory {m.group(1)} "
            f"({m.group(2)}) before running it, so a `cd` inside the command cannot help. Pass "
            "`workdir` set to an accessible directory (on each call while this one stays unusable).")


# Masked-success detection: `cargo build 2>&1 | tail -20` exits with tail's 0
# (no pipefail) and `cargo build || echo FAILED` with echo's 0, so the model can
# conclude a build passed while the output says it failed. Conservative: BOTH a
# masking command shape AND a strong tool-specific failure shape must hold, and
# read-only heads (`grep ... | head`) are excluded because their output
# legitimately contains error text. Advisory only — exit_code is never changed.

# Consumers whose exit status says nothing about the upstream command.
_PASSTHROUGH_CONSUMERS = r"(?:tail|head|cat|tee|less|more|wc|sort|uniq)"

# Command shapes that swallow an upstream status -> warning, checked in order.
_MASKING_SHAPES: list[tuple[re.Pattern[str], str]] = [
    # Top-level `... | tail -20` (not `||`); consumer must be the LAST segment.
    (re.compile(r"(?<!\|)\|(?!\|)\s*" + _PASSTHROUGH_CONSUMERS + r"\b[^|]*$"),
     "exit_code 0 here is the status of the last pipeline command (tail/head/cat/...), NOT of "
     "the command before the pipe — and the output contains failure indicators. Treat this run "
     "as FAILED until proven otherwise: re-run the command WITHOUT the pipe (output is "
     "auto-truncated and the full text is saved to a file, so piping through tail/head is never "
     "needed) to get the real exit code."),
    # `cmd || echo ...` / `cmd || true` — fallback swallows the failure status.
    (re.compile(r"\|\|\s*(?:echo\b|printf\b|true\b|:\s|:$)"),
     "exit_code 0 here is the status of the `||` fallback (echo/true), NOT of the command before "
     "it — and the output contains failure indicators. Treat this run as FAILED until proven "
     "otherwise: re-run the command bare to get its real exit code."),
]

_READONLY_HEADS = frozenset({
    "grep", "rg", "ag", "find", "ls", "cat", "head", "tail", "jq", "awk",
    "sed", "strings", "zcat", "journalctl", "dmesg", "echo", "printf"})

# Strong failure shapes keyed to specific tools so that error-mentioning
# *content* (diffs, logs, commit messages) rarely matches.
_FAILURE_SHAPES = re.compile(
    r"(?:"
    r"error\[E\d+\]"                          # rustc
    r"|error: could not compile"              # cargo
    r"|error: aborting due to"                # rustc summary
    r"|Traceback \(most recent call last\)"   # python
    r"|(?m:^(?:=+ )?\d+ failed)"              # pytest summary
    r"|(?m:^FAILED (?:\S+::|\S+\.py))"        # pytest per-test lines
    r"|compilation terminated\."              # gcc/clang
    r"|npm ERR!"                              # npm
    r"|BUILD FAILED|Build FAILED"             # gradle/msbuild/echoed fallbacks
    r"|FAILED: "                              # ninja
    r"|(?m:^make(?:\[\d+\])?: \*\*\*)"        # make
    r")")


def _first_token(command: str) -> str:
    """Basename of the command head, skipping leading env-var assignments."""
    for tok in (command or "").strip().split():
        if "=" not in tok or tok.startswith(("=", "./", "/")):
            return tok.rsplit("/", 1)[-1]
    return ""


# The parallel runner counts collection failures and crashes separately from
# failed tests. Only its explicit failed-file footer is decisive, not "0 failed".
_RUNNER_FAILURE = re.compile(
    r"(?m)^=== Summary: \d+ files, \d+ tests passed, \d+ failed[^\n;]*; FAILED: [1-9]\d* of \d+ files?\b"
)


def annotate_masked_success(command: str, output: str) -> Optional[str]:
    """Warning note when an exit-0 result likely masks a failure (caller gates on exit 0)."""
    cmd = command or ""
    window = (output or "")[:_SCAN_CHARS]
    if not cmd or not window or _first_token(cmd) in _READONLY_HEADS:
        return None
    if _FAILURE_SHAPES.search(window):
        for rx, note in _MASKING_SHAPES:
            if rx.search(cmd):
                return note
    # A trailing successful command can hide the runner's status without a
    # pipeline. Keep both scans bounded; progress can push the footer past the head.
    if (re.search(r"(?:^|[\s/'\"])run_tests(?:\.sh|_parallel\.py)(?=[\s'\";&|)]|$)", cmd)
            and (_RUNNER_FAILURE.search(window) or _RUNNER_FAILURE.search(output[-_SCAN_CHARS:]))):
        return ("The test runner reported failed files despite shell exit_code 0. Check the failed-file "
                "summary before treating this as a pass; run the tests separately if needed.")
    return None


def _foreground_cap_text() -> str:
    """`` (foreground max Ns)`` with the cap THIS session's calls are held to; a literal here went stale (t_4ae238cc)."""
    from tools.terminal_tool import _effective_foreground_max_timeout

    return f" (foreground max {_effective_foreground_max_timeout()[0]}s)"


_FORK_REFUSED = re.compile(r"Resource temporarily unavailable|BlockingIOError: \[Errno 11\]|can't start new thread|\bEAGAIN\b")
_CGROUPS = Path("/sys/fs/cgroup")
# hermes-home's tool on a fleet pool host; no other machine has this file, and the note then names no command.
_RAISE_TOOL = ".hermes-worker/repo/scripts/worker-process-limit.py"


def _session_process_limit() -> Optional[tuple[int, int]]:
    """``(limit, peak)`` of the nearest cgroup above this process that reached its own limit and refused a fork, or None."""
    try:
        own = Path("/proc/self/cgroup").read_text(encoding="utf-8-sig").strip().removeprefix("0::").lstrip("/")
    except OSError:
        return None  # not Linux
    for part in (Path(own), *Path(own).parents):
        group = _CGROUPS / part
        try:
            limit = (group / "pids.max").read_text(encoding="utf-8-sig").strip()
            refused = int((group / "pids.events").read_text(encoding="utf-8-sig").split()[1])
            # a group also counts the refusals of groups below it (a login slice, those of every session), so the limit
            # that refused is one whose own count got there
            if limit != "max" and refused and (peak := int((group / "pids.peak").read_text(encoding="utf-8-sig"))) >= int(limit):
                return int(limit), peak
        except (OSError, ValueError, IndexError):
            continue  # a part of a split scope, or the root, has no pids files of its own
    return None


def process_limit_note(output: str) -> Optional[str]:
    """Plain words for a fork refused by this session's process limit, whatever the exit code; None when it was not."""
    text = output or ""
    if not (_FORK_REFUSED.search(text[:_SCAN_CHARS]) or _FORK_REFUSED.search(text[-_SCAN_CHARS:])):
        return None
    found = _session_process_limit()
    if found is None:
        return None
    limit, peak = found
    tool = Path(os.environ.get("HERMES_REAL_HOME") or Path.home()) / _RAISE_TOOL
    how = (f" If the job really needs more, raise this session's limit first: `python3 {tool} raise {limit * 2}` (it ends "
           "with the session).") if tool.is_file() else ""
    return (f"This session reached its process limit: {limit} processes and threads, highest count {peak}. New processes "
            "fail until some end; the host itself is fine. Check that nothing is left running or starting copies of itself, "
            f"and run fewer jobs at once.{how}")


def annotate_failure(command: str, exit_code: int, output: str) -> Optional[str]:
    """Return one short recovery hint for a failed command, or None (exit 0)."""
    if exit_code == 0:
        return None
    if exit_code == 126 and (hint := _wrapper_cd_hint(output)):
        return hint
    window = (output or "")[:_SCAN_CHARS]
    for fn in _OUTPUT_HINTS if window else ():
        try:
            if hint := fn(command or "", window):
                return hint
        except Exception:
            continue
    hint = _EXIT_CODE_HINTS.get(exit_code)
    return hint.replace("{cap}", _foreground_cap_text()) if hint else None
