"""Pre-execution guards for the terminal tool.

Pure functions that decide whether a command may run at all: workdir
validation, the foreground long-lived/background-operator guidance, the
supervised-gateway lifecycle block, and the Windows self-repo git guard.
Each ``*_block`` helper returns a finished JSON error string, or None when
the command may proceed. Split out of tools/terminal_tool.py; the origin
module re-imports every public helper so ``tools.terminal_tool.<name>``
keeps resolving.
"""

import json
import logging
import os
import re
import shlex
import stat
from pathlib import Path
from typing import Any, Optional

from tools.shell_heredoc import strip_inert_heredoc_bodies

logger = logging.getLogger("tools.terminal_tool")


# Workdir allowlist: Unicode alnum plus path/drive/UNC separators and common
# punctuation; shell metacharacters stay rejected. Unicode is allowed on
# purpose (e.g. CJK vault paths). Defense-in-depth — the cwd is also
# shlex-quoted before reaching the shell.
_WORKDIR_SAFE_ASCII_CHARS = frozenset('/\\:_-.~ +@=,')


def _is_safe_workdir_char(ch: str) -> bool:
    if not ch or ord(ch) < 32 or ord(ch) == 127:  # control chars / NUL
        return False
    return ch.isalnum() or ch in _WORKDIR_SAFE_ASCII_CHARS


def _validate_workdir(workdir: str) -> str | None:
    """Error message if *workdir* has a disallowed character, else None.
    Allowlist rather than deny-list so novel metacharacters can't slip through."""
    for ch in workdir or "":
        if not _is_safe_workdir_char(ch):
            return (
                f"Blocked: workdir contains disallowed character {ch!r}. "
                "Use a simple filesystem path without shell metacharacters."
            )
    return None


def _safe_command_preview(command: Any, limit: int = 200) -> str:
    """Return a log-safe preview for possibly-invalid command values."""
    if command is None:
        return "<None>"
    if isinstance(command, str):
        return command[:limit]
    try:
        return repr(command)[:limit]
    except Exception:
        return f"<{type(command).__name__}>"


def _blocked_json(error: str, status: str, *, blocked_by: Optional[str] = None) -> str:
    """The guard result envelope: exit_code 1 + *error* + *status*. ``blocked_by`` (fork) stamps a
    refusal with its guard marker so execute_code can surface it instead of silently returning."""
    payload = {"output": "", "exit_code": 1, "error": error, "status": status}
    if blocked_by:
        payload["blocked_by"] = blocked_by
    return json.dumps(payload, ensure_ascii=False)


_SHELL_LEVEL_BACKGROUND_RE = re.compile(
    r"(?:^|[;&|]\s*|&&\s*|\|\|\s*|\$\(\s*)(?:nohup|disown|setsid)\b", re.IGNORECASE | re.MULTILINE
)
_INLINE_BACKGROUND_AMP_RE = re.compile(r"\s&\s")
_TRAILING_BACKGROUND_AMP_RE = re.compile(r"\s&\s*(?:#.*)?$")


def _strip_quotes(command: str) -> str:
    """Blank quoted / backtick content and provably-inert heredoc bodies so
    regex checks can't match keywords (nohup, setsid, '&') inside strings.

    Heredocs are masked FIRST: their delimiter may itself be quoted
    (``<<'EOF'``). ``strip_inert_heredoc_bodies`` is conservative — only a
    quoted, terminated delimiter on a simple opener fed to a known non-shell
    consumer is masked, so a real background operator can't hide in one.
    """
    result = strip_inert_heredoc_bodies(command)
    result = re.sub(r"'[^']*'", "''", result)
    result = re.sub(r'"(?:[^"\\]|\\.)*"', '""', result)
    return re.sub(r"`[^`]*`", "``", result)


_LONG_LIVED_FOREGROUND_PATTERNS = tuple(re.compile(p, re.IGNORECASE) for p in (
    r"\b(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?(?:dev|start|serve|watch)\b",
    r"\bdocker\s+compose\s+up\b",
    r"\bnext\s+dev\b",
    r"\bvite(?:\s|$)",
    r"\bnodemon\b",
    r"\buvicorn\b",
    r"\bgunicorn\b",
    r"\bpython(?:3)?\s+-m\s+http\.server\b",
))

# Ordered (predicate on the unquoted command, guidance) — first hit wins.
_FOREGROUND_GUIDANCE = (
    (
        _SHELL_LEVEL_BACKGROUND_RE.search,
        "Foreground command uses shell-level background wrappers (nohup/disown/setsid). "
        "Re-send WITHOUT the wrapper as terminal(command=\"<cmd>\", background=true, "
        ") so Hermes tracks the process, then collect a bounded job's result with "
        "process(action=\"wait\", timeout=...) and run readiness checks and tests "
        "in separate commands.",
    ),
    (
        lambda s: _INLINE_BACKGROUND_AMP_RE.search(s) or _TRAILING_BACKGROUND_AMP_RE.search(s),
        "Foreground command uses '&' backgrounding. Re-send WITHOUT the '&' as "
        "terminal(command=\"<cmd>\", background=true) — for bounded jobs collect the "
        "result with process(action=\"wait\", timeout=...) — then run health checks "
        "and tests in follow-up terminal calls.",
    ),
    (
        lambda s: any(p.search(s) for p in _LONG_LIVED_FOREGROUND_PATTERNS),
        "This foreground command appears to start a long-lived server/watch process. "
        "Run it with background=true, verify readiness (health endpoint/log signal), "
        "then execute tests in a separate command.",
    ),
)


def _looks_like_help_or_version_command(command: str) -> bool:
    """Return True for informational invocations that should never be blocked."""
    normalized = " ".join(command.lower().split())
    return (
        " --help" in normalized
        or normalized.endswith(" -h")
        or " --version" in normalized
        or normalized.endswith(" -v")
    )


def _foreground_background_guidance(command: str) -> str | None:
    """Guidance text when a foreground command looks long-lived or uses shell
    backgrounding (it should be a managed background session), else None."""
    if _looks_like_help_or_version_command(command):
        return None
    unquoted = _strip_quotes(command)
    return next((msg for hit, msg in _FOREGROUND_GUIDANCE if hit(unquoted)), None)


# `&` spellings that are not backgrounding: and-lists, fd redirects (`2>&1`, `>&2`, `&>`, `&>>`,
# `<&3`) and the stderr pipe `|&`.
_NON_BACKGROUND_AMP_RE = re.compile(r"&&|\d*[<>]&(?:\d+|-)?|&>>?|\|&")
_TRAILING_AMP_ONLY_RE = re.compile(r"\s&\s*$")
# Executable substitutions run code the quote-masking cannot see into (`"$(sleep 9 & echo $!)"`
# hides a second, untracked background job), so any spelling of one refuses the conversion. Raw
# substring match on purpose: a false refusal is today's behaviour, a false conversion is not.
_EXECUTABLE_SUBSTITUTION_MARKERS = ("$(", "`", "<(", ">(")


def _strip_trailing_amp(command: str) -> str:
    """*command* minus its final `&` and the UNESCAPED whitespace right before it.

    A backslash-escaped space is part of the last argument (`trailing\\ ` is the word `trailing `),
    so trimming stops at the first whitespace byte preceded by an odd run of backslashes.
    """
    body = command.rstrip()[:-1]
    end = len(body)
    while end and body[end - 1].isspace():
        backslashes = len(body[:end - 1]) - len(body[:end - 1].rstrip("\\"))
        if backslashes % 2:
            break
        end -= 1
    return body[:end]


def _approval_identity(command: str) -> tuple:
    """Everything the approval path keys a decision on for *command*: hardline verdict, the
    dangerous pattern key/description (what session/permanent approvals are stored under), the
    sudo-stdin floor, runtime self-delete, the user's deny rules and the permanent allowlist."""
    from agent.runtime_self_protection import command_deletes_runtime
    from tools.approval import _command_matches_permanent_allowlist, _match_user_deny_rule
    from tools.approval_detection import _check_sudo_stdin_guard, detect_dangerous_command, detect_hardline_command
    return (
        tuple(detect_hardline_command(command)),
        tuple(detect_dangerous_command(command)),
        tuple(_check_sudo_stdin_guard(command)),
        command_deletes_runtime(command),
        _match_user_deny_rule(command),
        bool(_command_matches_permanent_allowlist(command)),
    )


def trailing_amp_background_command(command: str) -> str | None:
    """The command without its trailing `&` when that `&` is its ONLY backgrounding, else None.

    Only the unambiguous shape converts: one line, one and-or list or pipeline (`a && b | c &`
    backgrounds the whole list in bash, exactly what background=true runs), nothing after the
    `&`. Inline `a & b`, `;` sequences, multi-line scripts/heredocs, nohup/disown/setsid and any
    executable substitution (`$(...)`, backticks, `<(...)`/`>(...)`) keep the refusal: the tool
    cannot prove there is no other background job or that later commands don't depend on a
    readiness check. Quoted `&` (and inert heredoc bodies) never count. Conversion must leave
    the approval identity untouched, otherwise the refusal stands.
    """
    if not isinstance(command, str) or _looks_like_help_or_version_command(command):
        return None
    if any(marker in command for marker in _EXECUTABLE_SUBSTITUTION_MARKERS):
        return None
    unquoted = _strip_quotes(command)
    if not _TRAILING_AMP_ONLY_RE.search(unquoted) or not command.rstrip().endswith("&"):
        return None
    body = unquoted.rstrip()[:-1]
    if "\n" in body or "\r" in body or ";" in body or "#" in body or _SHELL_LEVEL_BACKGROUND_RE.search(body):
        return None
    if "&" in _NON_BACKGROUND_AMP_RE.sub("", body):
        return None
    stripped = _strip_trailing_amp(command)
    if not stripped.strip():
        return None
    # Approval runs on what executes (the stripped command). Some patterns key on the `&` itself
    # (`hermes gateway run &` = gateway outside its service manager), and approvals are stored per
    # pattern key, so a different key would let a pre-approval for another category pass.
    if _approval_identity(command) != _approval_identity(stripped):
        return None
    return stripped


def _read_script_for_guard(
    env: Any, guard_cwd: str, script_path: str, max_bytes: int, *, local_backend: bool = False,
) -> Optional[str]:
    """Best-effort script read: host filesystem first, then a bounded
    ``env.execute('head -c ... < path')`` for remote backends. Binary content
    (NUL byte) is not a script: feeding it to the guard tokenizes machine code
    into bogus paths and crashes the scanner, so it yields None.

    ``local_backend``: the backend shell sees the same filesystem as this
    process, so the ``head -c`` fallback is replaced by the identical bounded
    read done in-process — same bytes, same oversize signal, no bash spawn
    eating the pre-execution guard's deadline under host load."""
    if env is None:
        return None
    local_path: Optional[Path] = None
    try:
        local_path = Path(script_path).expanduser()
        if not local_path.is_absolute():
            local_path = Path(guard_cwd) / local_path
        if local_path.is_file():
            metadata = local_path.stat()
            if stat.S_ISREG(metadata.st_mode) and metadata.st_size <= max_bytes:
                data = local_path.read_bytes()
                if len(data) <= max_bytes:
                    return None if b"\x00" in data else data.decode("utf-8", errors="replace")
    except Exception:
        pass
    if local_backend:
        return None if local_path is None else _bounded_local_read(local_path, max_bytes)
    # Remote backend: bound the read at the source with `head -c` so an
    # oversized binary never crosses the wire (an unbounded `cat` once
    # pinned the gateway's tool thread for 30+ min on a shlex scan). One
    # byte over budget is enough for lifecycle_guard to fail closed. The
    # `< path` redirect keeps leading-dash paths out of argv.
    try:
        result = env.execute(f"head -c {max_bytes + 1} < {shlex.quote(script_path)}")
        if result.get("returncode", -1) == 0:
            output = result.get("output", "")
            return None if output and "\x00" in output else output
    except Exception:
        pass
    return None


def _bounded_local_read(path: Path, max_bytes: int) -> Optional[str]:
    """In-process equivalent of ``head -c max_bytes+1 < path`` on the local host.

    Reads at most one byte over budget so lifecycle_guard's sanitizer still
    fails an oversized file closed. Missing/unreadable paths yield None, as
    the failed ``head`` did. Non-regular files yield None without reading:
    the walk's own reader already rejects FIFOs/devices before this callback,
    and O_NONBLOCK keeps a path swapped for a FIFO since then from blocking."""
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    except (OSError, ValueError):
        return None
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return None
        data = b""
        while len(data) <= max_bytes:
            chunk = os.read(descriptor, max_bytes + 1 - len(data))
            if not chunk:
                break
            data += chunk
    except OSError:
        return None
    finally:
        os.close(descriptor)
    return None if b"\x00" in data else data.decode("utf-8", errors="replace")


# Named in every launchctl submit/bootstrap refusal: without a command to run, the model reads
# "from a separate shell" as "ask the owner to paste it" (t_a9dbb0cd).
_LAUNCHCTL_SANCTIONED_ROUTE = (
    "Sanctioned route: put the literal launchctl line in a script and queue it with "
    "scripts/detached-run.py <name> <script> (runs outside the gateway, reports once). "
    "Do not ask the user to run it."
)


def gateway_lifecycle_block(
    *,
    command: str,
    env: Any,
    env_type: str,
    cwd: str,
    workdir: Optional[str],
    session_key: str,
) -> Optional[str]:
    """Refuse gateway lifecycle commands issued from inside the supervised gateway.

    ``systemctl``/``launchctl``/``hermes gateway restart|stop|uninstall``
    targeting hermes-gateway would SIGTERM the gateway — and this very
    subprocess — before completing, so the service may never come back.
    Applies unconditionally (``force=True`` cannot bypass it). Gated on the
    SUPERVISED-gateway probe, not the raw ``_HERMES_GATEWAY`` marker: that
    marker leaks into every process that merely imports gateway.run (hermes
    serve, CLI, web server), which must still be able to restart the gateway;
    an unsupervised foreground ``hermes gateway run`` has no KeepAlive to turn
    a self-restart into a respawn loop, so it passes too.
    Returns the JSON error string when blocked, else None.
    """
    from tools.process_registry import _is_supervised_gateway_process

    if not _is_supervised_gateway_process():
        return None
    from cron.lifecycle_guard import (
        _MAX_REFERENCED_SCRIPT_BYTES,
        GATEWAY_LIFECYCLE_BLOCK_MARKER as _GATEWAY_LIFECYCLE_BLOCK_MARKER,
        HOST_INTERPRETER_KILL_REJECTION,
        contains_host_interpreter_kill,
        contains_launchctl_submit_command,
        lifecycle_scan_root_within_budget,
        scan_gateway_lifecycle_detail,
    )
    # Keep the specific launchctl diagnostic when this optional pre-scan fits the
    # budget. The full fail-closed guard below still runs when it does not, so
    # oversized roots never reach shlex here.
    if lifecycle_scan_root_within_budget(command) and contains_launchctl_submit_command(command):
        return _blocked_json(
            "Blocked: launchctl submit/bootstrap is restricted inside a supervised "
            "gateway regardless of the job label, to prevent indirect gateway "
            "restart loops. This guard does not inspect the job's KeepAlive settings "
            "or determine whether it is independent of Hermes. Perform authorized "
            "LaunchAgent maintenance from a separate shell outside the gateway, "
            "not by switching launchctl verbs to bypass this rejection. "
            + _LAUNCHCTL_SANCTIONED_ROUTE,
            "error", blocked_by=_GATEWAY_LIFECYCLE_BLOCK_MARKER,
        )
    # ``cwd`` is the call's cwd resolved once by terminal_tool (workdir already applied), the directory the
    # launch uses; never re-apply ``workdir`` or read the shared ``env.cwd`` (t_09df9eb7).
    guard_cwd = cwd
    local_backend = env_type == "local"
    unsafe, refusal, hit = scan_gateway_lifecycle_detail(
        command,
        cwd=guard_cwd,
        read_remote_script=lambda p: _read_script_for_guard(
            env, guard_cwd, p, _MAX_REFERENCED_SCRIPT_BYTES, local_backend=local_backend,
        ),
        read_remote_script_is_local=local_backend,
    )
    if unsafe and refusal:
        # Not a lifecycle command: a script the command EXECUTES could not be scanned (budget,
        # size, device, live SQLite, cloud placeholder). Say so, or the model rewords and retries
        # the same command in a loop (#113944).
        return _blocked_json(
            f"Blocked: the lifecycle guard could not scan this command or referenced script: {refusal}. "
            "Nothing in the command is known to contain a gateway lifecycle command, but a "
            "script the command executes must be scannable (a regular text file under 1 MiB, at most "
            "16384 lines, no line over 65,536 characters) before it can run inside the gateway process.",
            "error", blocked_by=_GATEWAY_LIFECYCLE_BLOCK_MARKER,
        )
    if unsafe:
        # Name the ownership-scoped route for image-name kills: the intent is almost always "stop
        # MY background job", and re-rolling the same over-broad spelling is what takes the gateway down.
        if lifecycle_scan_root_within_budget(command) and contains_host_interpreter_kill(command):
            return _blocked_json(HOST_INTERPRETER_KILL_REJECTION, "error", blocked_by=_GATEWAY_LIFECYCLE_BLOCK_MARKER)
        # Name the tripping token and its position: the next false positive must be
        # diagnosable from the refusal alone (card t_4fded0bd).
        where = f" Tripped by {hit}." if hit else ""
        if hit and "launchctl submit|bootstrap" in hit:
            where += " " + _LAUNCHCTL_SANCTIONED_ROUTE
        return _blocked_json(
            "Blocked: command or referenced script cannot restart, stop, or "
            "uninstall the gateway from inside the gateway process. The gateway would "
            "kill this command before it could complete (SIGTERM propagates "
            "to child processes). Run `hermes gateway restart` from a "
            f"separate shell outside the running gateway.{where}",
            "error", blocked_by=_GATEWAY_LIFECYCLE_BLOCK_MARKER,
        )
    return None


def self_repo_block(
    *,
    command: str,
    cwd: str,
    workdir: Optional[str],
    session_key: str,
) -> Optional[str]:
    """Windows-only guard against git-mutating the checkout backing this interpreter.

    NTFS locks loaded module files, so rewriting the live checkout can corrupt
    the running process; POSIX keeps old inodes alive for open handles, so the
    guard is off there (``guard_active``). Local backend only — remote
    backends cannot reach that checkout. Returns the JSON error string when
    blocked, else None.
    """
    from tools.self_repo_guard import detect_self_repo_git_mutation, guard_active

    if not guard_active():
        return None
    guard_cwd = cwd  # resolved once by terminal_tool, workdir applied (t_09df9eb7)
    hit, msg = detect_self_repo_git_mutation(command, guard_cwd)
    if not hit:
        return None
    logger.warning("Blocked self-repo git mutation (command: %s)", _safe_command_preview(command))
    return _blocked_json(msg, "blocked")


def _effective_local_run_env(env: Any, *, background: bool = False) -> dict:
    """The environment a local command's ``rm`` actually sees, for static analysis.

    Foreground mirrors ``LocalEnvironment._run_bash`` + ``_wrap_command_script``: the Popen env
    is ``_make_run_env(env.env)`` (profile-home override, passthrough, scrub), then the wrapper
    sources the session snapshot, whose ``export -p`` dump restores variables earlier calls
    exported, and finally restores the profile-scoped passthrough names from the Popen env.
    The snapshot is parsed, never sourced.

    Background (``ProcessRegistry.spawn_local``, incl. a foreground call promoted by its
    timeout) launches a fresh login shell from ``_sanitize_subprocess_env(os.environ, env.env)``
    and NEVER sources the snapshot: an ``export D=/tmp/x`` from an earlier foreground call is
    not visible there, so the guard must not overlay it (Prism 3f7b14131e14). Falls back to
    process env + overlay on error.
    """
    import os

    overlay = getattr(env, "env", None)
    overlay = {k: v for k, v in overlay.items() if isinstance(v, str)} if isinstance(overlay, dict) else {}
    if background:
        try:
            from tools.process_registry import _sanitize_subprocess_env
            return dict(_sanitize_subprocess_env(os.environ, overlay))
        except Exception:
            logger.debug("home deletion guard: background env build failed; using process env", exc_info=True)
            run_env = dict(os.environ)
            run_env.update(overlay)
            return run_env
    try:
        from tools.environments.local import _make_run_env
        run_env = _make_run_env(dict(overlay))
    except Exception:
        logger.debug("home deletion guard: run env build failed; using process env", exc_info=True)
        run_env = dict(os.environ)
        run_env.update(overlay)
    # The snapshot THIS command sources: a delegated child's own, or before its first command the one the
    # wrapper seeds it from (t_09df9eb7).
    active = getattr(env, "_active_snapshot_path", None)
    snap = active() if callable(active) else getattr(env, "_snapshot_path", None)
    if getattr(env, "_snapshot_ready", False) and isinstance(snap, str):
        from agent.home_deletion_guard import snapshot_exports
        try:
            keep = set(env._snapshot_excluded_passthrough_names())
        except Exception:
            keep = set()
        # The dump never carries HERMES_HOME (unset before ``export -p``); the Popen value wins.
        keep.add("HERMES_HOME")
        run_env.update({k: v for k, v in snapshot_exports(snap).items() if k not in keep})
    return run_env


def home_deletion_block(
    *,
    command: str,
    env: Any,
    env_type: str,
    cwd: str,
    workdir: Optional[str],
    session_key: str,
    background: bool = False,
) -> Optional[str]:
    """Refuse a command that would recursively delete the Hermes home's protected roots.

    Static analysis only (``agent.home_deletion_guard``): ``$VAR`` references expand against
    the env the command will run with (process env + the backend's overlay), and a local
    script invoked by path is read one level deep. Local backend only: other backends run
    on a filesystem whose paths this process cannot see. Independent of the lifecycle
    guard's scan budget: it carries its own size/depth bounds and fails open on analyzer
    errors. Returns the JSON error string when blocked, else None.
    """
    if env_type != "local":
        return None
    from agent.home_deletion_guard import BLOCK_MARKER, command_deletes_protected_home, refusal_message

    run_env = _effective_local_run_env(env, background=background)
    # ``cwd`` is the call's cwd resolved once by terminal_tool, workdir applied (t_09df9eb7).
    hit = command_deletes_protected_home(command, env=run_env, cwd=cwd)
    if not hit:
        return None
    logger.warning("Blocked protected-home delete: %s (command: %s)", hit, _safe_command_preview(command))
    return _blocked_json(refusal_message(hit), "blocked", blocked_by=BLOCK_MARKER)


def pkill_argorder_block(*, command: str) -> Optional[str]:
    """Refuse ``pkill``/``pgrep`` with an option after the pattern (``tools.pkill_argorder_guard``).

    Text-only, so it applies on every backend, including a command shipped to
    another host inside ``ssh host "..."``. Returns the JSON error string when
    blocked, else None.
    """
    from tools.pkill_argorder_guard import BLOCK_MARKER, find_misordered_pkill, refusal_message

    hit = find_misordered_pkill(command)
    if not hit:
        return None
    logger.warning("Blocked misordered pkill/pgrep: %s (command: %s)", hit, _safe_command_preview(command))
    return _blocked_json(refusal_message(hit), "blocked", blocked_by=BLOCK_MARKER)


def locked_skill_block(*, command: str, cwd: str, workdir: Optional[str], session_key: str) -> Optional[str]:
    """Refuse commands that write into a skill the user locked, change the lock record, or run
    ``hermes curator unlock`` (see tools/skill_lock). Local backend only: a remote or container
    backend cannot reach this profile's skills dir. Returns the JSON error string when blocked."""
    from tools.skill_lock import command_refusal

    # ``cwd`` is the call's cwd resolved once by terminal_tool, workdir applied (t_09df9eb7).
    reason = command_refusal(command, cwd)
    if reason is None:
        return None
    logger.warning("Blocked write to a locked skill (command: %s)", _safe_command_preview(command))
    return _blocked_json(f"Blocked: {reason}", "blocked")
