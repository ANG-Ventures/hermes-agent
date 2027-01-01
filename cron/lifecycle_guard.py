"""Gateway lifecycle guard for cron job creation (#30719).

An agent running inside a gateway can schedule a cron job that calls
``hermes gateway restart`` (or ``launchctl kickstart ai.hermes.gateway``
or ``systemctl restart hermes-gateway``).  When the cron fires, the
gateway dies, the supervisor (launchd KeepAlive / systemd Restart=)
revives it, auto-resume picks up the offending session, and the resumed
turn re-runs the same logic — a SIGTERM-respawn loop every ~10 seconds
until manually broken.

This module rejects cron job specs whose prompt or script contains a
direct shell-level gateway-lifecycle command.  It is enforced at
``cron.jobs.create_job`` so it fires on every job-creation path: the
``hermes cron create`` CLI subcommand AND the agent's ``cronjob`` model
tool (which calls ``create_job`` directly, bypassing the CLI layer).

The pattern is intentionally command-shaped: it anchors on a concrete
command identifier (``hermes gateway``, ``launchctl ... hermes-gateway``,
``systemctl ... hermes-gateway``, ``pkill`` against the gateway) so it
cannot fire on prose.  A cron ``prompt`` is fed to a future LLM, not a
shell, so an over-broad substring match on English ("Kong API gateway
autoscaling and restart behavior") would produce a high false-positive
rate without preventing the actual foot-gun, which requires a real
command shape.

This is a defence-in-depth layer.  ``tools/terminal_tool.py`` blocks direct
commands and shell scripts they reference when ``_HERMES_GATEWAY=1``. It also
rejects ``launchctl submit`` in gateway sessions because launchd treats that
primitive as a persistent KeepAlive job, not a one-shot task. ``hermes gateway
stop|restart|uninstall`` separately refuse to self-target from inside the gateway.
Blocking cron specs at creation time as well means the agent gets an immediate,
informative rejection instead of scheduling a job that will only fail
(silently) when it fires.

The profile-flag form (``hermes -p <profile> gateway restart|stop``, #78028)
is handled profile-aware: it is blocked only when the named profile is the
profile running the guard. Sibling-profile restarts are legitimate fleet
operations and stay allowed.

VERB-FAMILY OWNERSHIP (Apollo r1 on card t_4fded0bd, 2026-10-12). This guard
owns ONE family: lifecycle verbs aimed at the gateway the agent itself runs
inside -- ``hermes gateway restart|stop|uninstall``, ``launchctl kickstart|
bootout|...`` / ``systemctl restart|stop|...`` / ``pkill`` of OUR OWN label or
unit, from inside a supervised gateway (the respawn-loop foot-gun). It exempts
SIBLING labels and remote hosts BY DESIGN (fleet maintenance), so these shapes
PASS here and are not misses: a bare bootout of a sibling gateway label; ``bash
-c "systemctl --user disable --now <sibling unit>"``; a heredoc piped to bash
carrying a sibling stop; a python heredoc that runs a sibling stop via
subprocess; ``ssh <host> systemctl restart <unit>``; a ``sudo -s`` wrapper
around any of those. The RAW STOP of ANY gateway label/unit from ANY process
(sibling included, worker included) is the hermes-home hook
``hooks/gateway_stop_policy.py`` (gateway-stop-guard, card t_c892ebee), which
runs as a pre_tool_call policy on every worker tool call; the tests in
``tests/cron/test_lifecycle_guard_command_position.py`` pin the expected
verdict of THIS guard for each of those six shapes with that hand-off named.
"""

from __future__ import annotations

import ast
import logging
import os
import re
import shlex
import signal
import stat
import sys
import threading
from itertools import chain, pairwise
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Iterator, Optional

from approval.detection.bounded_scan import parse_python, scan_clock, scan_within_limit  # scan_clock: for a guards module loaded before an in-place update
from approval.detection.parser_budget import ScanTimeExceeded, check_time
from approval.detection.scan_limits import refuse_without_room
from approval.detection.shell_heredoc import _span_end
from cron import script_reader
from cron.lifecycle_substitutions import _OPENING_QUOTES, _local_substitution_bodies, _open_quote_start, _substitution_end, quotable_hit, quotes_only_secret_free

if TYPE_CHECKING:
    from cron.lifecycle_shell_walk import Dirs, TextKind

logger = logging.getLogger(__name__)


class GatewayLifecycleBlocked(ValueError):
    """Raised when a cron job spec contains a gateway-lifecycle command."""


# Stable marker attached to every terminal-tool result that was refused by
# THIS guard. It exists so a consumer can distinguish "the guard refused"
# from "the command ran and failed" WITHOUT string-matching prose that is
# free to change. The execute_code sandbox stub keys on it to raise instead
# of handing the caller a result that looks like an ordinary non-zero exit
# (a script that does not inspect the returned dict otherwise completes
# silently with rc 0, which reads as success — measured 2026-09-20).
GATEWAY_LIFECYCLE_BLOCK_MARKER = "gateway_lifecycle_guard"


# Shell-level command shapes that target the gateway lifecycle. Each branch
# is anchored on a concrete command identifier so a match can only fire on
# actual shell-command-shaped strings, not on prose.
_GATEWAY_LIFECYCLE_PATTERN = re.compile(
    r"(?i)"
    # Branch A: destructive `hermes gateway` operations.
    # The destructive operations are restart, stop, and uninstall.
    # `start` is intentionally excluded: starting a gateway from inside a
    # gateway is benign (a no-op or "already running" error), and a
    # legitimate cron job might start a sibling profile's gateway.
    # The lookbehind (#77173): `hermes` must not be a path component or a
    # word tail. Excluding `/`, word chars, `.` and `-` keeps file paths
    # with embedded spaces (`/docs/hermes gateway restart-notes.md`) from
    # matching via the `/hermes` tail, while every real command position
    # (start of text, whitespace, `;`/`&`/`|`, `$(`, backtick, even a
    # U+FFFD from binary-content decoding) still matches.
    # Windows spells the CLI with a launcher suffix (`hermes.exe`, npm-style `hermes.cmd`/`.ps1`);
    # same command, so the suffix is optional here.
    r"(?:(?<![/\w.\-])hermes(?:\.(?:exe|cmd|bat|com|ps1))?\s+gateway\s+(?:restart|stop|uninstall)\b)"
    # Branch B: launchctl ops on a hermes-gateway label. macOS launchd
    # labels look like `ai.hermes.gateway` / `hermes-gateway`. Requiring the
    # gateway identifier prevents blocking unrelated hermes services (e.g.
    # `launchctl unload ai.hermes.update-checker.plist`).
    # `submit` and `bootstrap` are included alongside the direct verbs
    # (kickstart/etc.): `launchctl submit -l ai.hermes.gateway-<suffix> --
    # <helper-script>` (or `launchctl bootstrap gui/<uid> <plist>`) creates
    # a NEW keepalive job wrapping an arbitrary helper, which is how a
    # blocked direct restart/kill gets laundered into a persistent restart
    # loop instead (#62891) — same foot-gun, indirect shape. Neutral-label
    # submissions that dodge this text anchor are caught separately by
    # `contains_launchctl_submit_command` (execution-aware, label-independent).
    # `bootout`/`remove`/`disable` sit alongside `unload`: Apple deprecated
    # load/unload in favour of bootstrap/bootout, so `bootout` is the modern
    # spelling of an already-listed verb, `remove` is its legacy sibling, and
    # `disable` is what makes an unload durable across boots. Omitting them
    # left the bypassable approval layer (approval/gate.py, skipped on
    # force=True) as the only cover, while this hard block — documented as
    # "force=True cannot help here" — let them through (#80260).
    r"|(?:launchctl\s+(?:kickstart|unload|load|stop|restart|submit|bootstrap|bootout|remove|disable)\b[^\n]*\bhermes[.\-]?gateway)"
    # Branch C: systemctl ops on a hermes-gateway unit.
    r"|(?:systemctl\s+(?:-\S+\s+)*(?:restart|stop|start)\b[^\n]*\bhermes[.\-]?gateway)"
    # Branch D: pkill / kill targeting the hermes gateway process. Both
    # token orders because real reproductions show both.
    #   - LEADING \b on the command so `skill`/`skills` can't match the bare
    #     `kill` substring (the false-positive that blocked read-only commands
    #     mentioning skill paths: `skills-...safe-gateway...hermes-harness`).
    #   - the gap between kill and its target tokens is bounded to a single
    #     shell segment ([^\n;|&]*) so it can't greedily span across `;`/`&&`
    #     into unrelated `hermes`/`gateway` path tokens later on the line.
    #   - `taskkill` / `Stop-Process` are the Windows spellings of the same operation;
    #     `\bp?kill\b` cannot reach inside `taskkill`, so they are named outright.
    #     Service-control forms (`net stop`, `sc stop`) presuppose a service install
    #     this guard has no evidence of and stay uncovered.
    #   - The lookahead asks once whether the second word follows the FIRST first word. Without it a
    #     segment that lacks the second word was read again from every first word of every `kill`.
    r"|(?:\b(?:pkill|kill|taskkill|stop-process)\b(?=(?>[^\n;|&]*?\bhermes\b)[^\n;|&]*\bgateway)"
    r"[^\n;|&]*\bhermes\b[^\n;|&]*\bgateway)"
    r"|(?:\b(?:pkill|kill|taskkill|stop-process)\b(?=(?>[^\n;|&]*?\bgateway\b)[^\n;|&]*\bhermes)"
    r"[^\n;|&]*\bgateway\b[^\n;|&]*\bhermes)"
)
# Every match above, and of the profile-flag form below, begins at one of these words.
_LIFECYCLE_OPENING_RE = re.compile(r"(?i)(?=hermes|launchctl|systemctl|pkill|kill|taskkill|stop-process)")
# Every branch above, and the profile-flag form, names hermes.
_NAMES_HERMES_RE = re.compile(r"(?i)hermes")


def _lifecycle_matches(pattern: re.Pattern[str], text: str) -> Iterator[re.Match[str]]:
    """``pattern.finditer(text)``, tried at each opening word in turn so that the time limit is seen. None begins after
    the last ``hermes``: 50 KB of `kill` behind `hermes gateway status` took 11 CPU s to search."""
    last = max((name.end() for name in _NAMES_HERMES_RE.finditer(text)), default=0)
    end = 0
    for at in _LIFECYCLE_OPENING_RE.finditer(text, 0, last):
        check_time()
        if at.start() >= end and (match := pattern.match(text, at.start())):
            yield match
            end = match.end()


def _first_match(pattern: re.Pattern[str], text: str) -> Optional[re.Match[str]]:
    return next(_lifecycle_matches(pattern, text), None)


# A lifecycle command wrapped in an ssh invocation targets a *remote* host's
# gateway, so the local foot-gun rationale does not apply: the command runs
# under the remote sshd, the local gateway is never SIGTERMed, and no
# supervisor respawn loop can form on this machine.  Fleet maintenance
# (restarting a sibling machine's gateway over ssh) is a legitimate, common
# operation and must not be blocked.
#
# Loopback targets (``ssh localhost ...``) are still blocked: the *effect*
# (this host's gateway dying, on a schedule for the cron path) can still
# produce the #30719 respawn loop even though the ssh client itself would
# survive.  We cannot resolve arbitrary hostnames in a text guard, so an ssh
# to this machine's own LAN hostname is an accepted residual gap.
# Branch E: process killers whose TARGET is the interpreter image hosting the gateway. A supervised
# gateway is literally `python.exe` / `python3.12` (`python -m hermes_cli.main gateway run`), so
# `taskkill /F /IM python.exe`, `pkill -9 python3` or `killall python` carry no hermes/gateway token
# yet terminate it (#113667). Token-aware rather than a line regex: option VALUES are never read as
# targets (`pkill -u <user> chrome`), `-f` cmdline patterns are judged as patterns, and other image
# names (`taskkill /F /IM chrome.exe`) stay available. Numeric-PID kills of OTHER processes stay
# allowed (the explicit PID / `proc_*` id IS the ownership-scoped route the rejection points to); a
# literal PID equal to the gateway's own is refused only when the caller passes ``gateway_pid``
# (same PID namespace by construction, see `_targets_gateway_pid`).
_INTERPRETER_IMAGE_RE = re.compile(r"^pythonw?(?:\d+(?:\.\d+)*)?(?:\.exe)?$")
_HOST_INTERPRETER_NAME = Path(sys.executable).name.lower() if sys.executable else ""
_KILLER_VALUE_OPTIONS = {
    # procps pkill/pgrep options that consume the next token, so the value is never the pattern.
    "pkill": frozenset({
        "-g", "--pgroup", "-G", "--group", "-P", "--parent", "-s", "--session", "-t", "--terminal",
        "-u", "--euid", "-U", "--uid", "-F", "--pidfile", "--ns", "--nslist", "-d", "--delimiter",
        "--signal", "-O", "--older", "-r", "--runstates", "--cgroup", "-A", "--ignore-ancestors",
    }),
    "killall": frozenset({"-s", "--signal", "-u", "--user", "-o", "--older-than", "-y", "--younger-than",
                          "-n", "--ns", "-Z", "--context"}),
}
_KILLER_VALUE_OPTIONS["pgrep"] = _KILLER_VALUE_OPTIONS["pkill"]
_KILLER_VALUE_OPTIONS["pidof"] = frozenset({"-o", "--omit-pid", "-S", "--separator"})
# Regex metacharacters a pkill/pgrep ERE may carry around the interpreter name (`^python3?$`, `python.*`).
_ERE_TAIL = re.compile(r"[.*+?\\\[\](){}|].*$")
_ERE_WILDCARD_ONLY = re.compile(r"^[.*+?$\s]*$")
_NAME_KILLERS = frozenset({"pkill", "killall", "taskkill", "stop-process"})
_NAME_ENUMERATORS = frozenset({"pgrep", "pidof", "get-process"})
_KILL_VERB_RE = re.compile(r"(?i)\b(?:kill|taskkill|stop-process)\b")
# ssh options that send the connection somewhere a text guard cannot resolve (or run a LOCAL
# command): such an ssh is never treated as remote.
_SSH_DEST_REDIRECT_FLAGS = frozenset("FJW")
_SSH_DEST_REDIRECT_KEYS = frozenset({"hostname", "proxycommand", "proxyjump", "localcommand", "permitlocalcommand",
                                     "knownhostscommand"})
# `-o` keys whose value is a command ssh runs on THIS host (ssh_config(5)), whatever the destination.
_SSH_LOCAL_COMMAND_KEYS = frozenset({"proxycommand", "localcommand", "knownhostscommand"})
_SSH_CONFIG_OPTION_RE = re.compile(r"^\s*([A-Za-z]+)\s*(?:=\s*|\s+)(.*)$", re.DOTALL)
# ssh(1) single-letter options that take a value (the rest of the word, or the next word).
_SSH_VALUED_FLAGS = frozenset("BbcDEeFIiJLlmOoPpQRSWw")
# Nested substitutions / ssh wrappers deeper than this fail closed rather than recurse further.
_MAX_BRANCH_E_DEPTH = 8
# A `-f` pattern that does not start with the interpreter reaches the gateway cmdline
# (`python -m hermes_cli.main gateway run` / `hermes gateway run`) only through its own tokens;
# an unrelated script that merely contains "hermes" (`hermes-polis/run.sh`, `my_hermes_bot.py`)
# cannot match it. Same hermes+gateway pairing as Branch D, plus the module path.
_GATEWAY_CMDLINE_TOKEN_RE = re.compile(r"(?i)hermes_cli|\bhermes\b[^\n]*\bgateway\b|\bgateway\b[^\n]*\bhermes\b")
# Rejection text for Branch E, shared by every tool surface that runs the guard so the agent is
# pointed at the ownership-scoped route (proc_* id / explicit PID) rather than the shell.
HOST_INTERPRETER_KILL_REJECTION = (
    "Blocked: this command kills every process whose image/name matches the Python "
    "interpreter, which is the process hosting this gateway (and this command). "
    "Stop only the process you own instead: process(action=\"kill\", session_id=\"proc_…\") "
    "for a background job Hermes started, or kill/taskkill by its explicit PID."
)


def _is_interpreter_image(value: str, *, substring: bool = False) -> bool:
    """True when *value* (a process/image name, `*`-wildcard allowed) denotes the Python interpreter
    that hosts the gateway. *substring*: pkill/pgrep match an ERE anywhere in the name, so `py`
    reaches `python3` too."""
    name = value.strip().strip("\"'").lower().removesuffix(".exe")
    if not name:
        return False
    if name.endswith("*"):
        prefix = name.rstrip("*")
        return "python".startswith(prefix) or _HOST_INTERPRETER_NAME.startswith(prefix)
    if _INTERPRETER_IMAGE_RE.match(name) or name == _HOST_INTERPRETER_NAME.removesuffix(".exe"):
        return True
    return substring and len(name) >= 2 and "python".startswith(name)


def _pattern_reaches_host_interpreter(pattern: str, *, full_cmdline: bool, exact: bool) -> bool:
    """pkill/pgrep/killall operand semantics: an ERE against the process NAME (or, with `-f`, the full
    command line). `python -m hermes_cli.main …` is the gateway's own cmdline, so a `-f` pattern
    that names the interpreter and then only wildcards or a `hermes` token reaches it, while
    `python mt_add.py` (a specific script) does not."""
    core = pattern.strip().strip("\"'").lstrip("^")
    core = core.removesuffix("$")
    head, _, rest = core.partition(" ") if full_cmdline else (core, "", "")
    # A literal interpreter name first (`python3.12`: the dot is a version separator, not an ERE
    # wildcard); only then read the head as an ERE with a metacharacter tail (`python3?`, `python.*`).
    match = None if _is_interpreter_image(head, substring=not exact) else _ERE_TAIL.search(head)
    if match:
        rest = head[match.start():] + " " + rest
        head = head[: match.start()]
    if not _is_interpreter_image(head, substring=not exact):
        return full_cmdline and bool(_GATEWAY_CMDLINE_TOKEN_RE.search(core))
    return not rest.strip() or bool(_ERE_WILDCARD_ONLY.match(rest)) or "hermes" in rest.lower()


def _killer_targets_host_interpreter(name: str, args: list[str]) -> bool:
    """Whether killer/enumerator *name* with argv *args* would select the host interpreter."""
    if name in ("pkill", "pgrep", "killall", "pidof"):
        # pkill/pgrep: ERE anywhere in the name unless -x; killall: exact name unless -r; pidof: exact.
        exact = name == "pidof" or (name == "killall") != any(t in ("-r", "--regexp", "-x", "--exact") for t in args)
        full_cmdline = name in ("pkill", "pgrep") and any(t in ("-f", "--full") for t in args)
        operands: list[str] = []
        position = 0
        while position < len(args):
            token = args[position]
            if token == "--":
                operands += args[position + 1:]
                break
            if token in _KILLER_VALUE_OPTIONS[name]:
                position += 2
                continue
            if not token.startswith("-"):
                operands.append(token)
            position += 1
        return any(_pattern_reaches_host_interpreter(op, full_cmdline=full_cmdline, exact=exact) for op in operands)
    if name == "taskkill":
        for position, token in enumerate(args[:-1]):
            option = token.lower().lstrip("/-")
            value = args[position + 1]
            if option == "im" and _is_interpreter_image(value):
                return True
            if option == "fi":
                filter_match = re.match(r"(?i)\s*['\"]?imagename\s+eq\s+(\S+)", value)
                if filter_match and _is_interpreter_image(filter_match.group(1)):
                    return True
        return False
    # Stop-Process / Get-Process: `-Name`/`-ProcessName` (also `-Name:value`), comma lists, positional
    # names for Get-Process.
    values: list[str] = []
    for position, token in enumerate(args):
        option, _, inline_value = token.partition(":")
        if option.lower() in ("-name", "-processname", "-n"):
            values.append(inline_value if inline_value else (args[position + 1] if position + 1 < len(args) else ""))
        elif name == "get-process" and not token.startswith("-") and (position == 0 or not args[position - 1].startswith("-")):
            values.append(token)
    return any(_is_interpreter_image(part) for value in values for part in value.split(","))


def _segment_names_host_interpreter(tokens: list[str], killers: frozenset[str]) -> bool:
    """Whether a tokenized segment runs one of *killers* against the host interpreter. The
    executable is read at the wrapper-peeled position first, then at the first killer token anywhere
    in the segment (`xargs kill`, Python argv lists)."""
    index = _executed_command_index(tokens)
    candidates = [index] if index is not None else []
    candidates += [i for i, token in enumerate(tokens) if _executable_name(token).lower().removesuffix(".exe") in killers]
    for position in candidates:
        check_time()  # each killer word reads every word after it
        name = _executable_name(tokens[position]).lower().removesuffix(".exe")
        if name in killers and _killer_targets_host_interpreter(name, tokens[position + 1:]):
            return True
    return False


def contains_host_interpreter_kill(text: str) -> bool:
    """Branch E entrypoint: a process killer aimed at the interpreter image hosting the gateway, or a
    name-derived PID feed into one (`pgrep python | xargs kill`, `kill $(pidof python3)`,
    `Get-Process python | Stop-Process`). Segment-tokenized, so quoted/spliced spellings and Python
    argv lists resolve the same way the shell resolves them."""
    # Judge the TARGET host (t_75fdedd4): a killer inside an ssh remote command runs under the
    # remote sshd and cannot reach this gateway's interpreter, the same exemption Branches A-D
    # take. Tokenizing whole lines first made the remote body one segment, so a later `python3` in
    # it read as a `pkill -f` operand (2026-10-12 04:33, `ssh ci 'pkill -f "18765"; ... python3
    # -c ...'`). Remoteness is decided on the SAME posix-shlex segments the scan below uses, so
    # escapes, comments and spliced spellings (`it\'s`, `# don't`, `pk''ill`) resolve exactly as
    # the shell resolves them (Prism 54ec70a8227c, 8c997d448d77, 88d6dcb1882e): a segment whose
    # command word is ssh to a non-loopback host carries its remote command as ONE argument, and
    # is skipped; every other segment gets the full scan.
    #
    # Words the tokenizer keeps whole still execute LOCALLY (t_6b04e90d): a `$( )`/backtick body
    # outside single quotes (`echo "$(pkill python3)"`, `ssh ci "… $(pkill python3)"`), an ssh
    # ProxyCommand/LocalCommand value, and the remote command of an ssh that is NOT exempt
    # (loopback, `-F`/`-J`/`-W`, HostName/ProxyJump redirect). Each is re-scanned as shell source.
    return _contains_host_interpreter_kill(text, depth=0, kill_context=False)


def _contains_host_interpreter_kill(text: str, *, depth: int, kill_context: bool) -> bool:
    if depth > _MAX_BRANCH_E_DEPTH:
        return True
    normalized = _SHELL_LINE_CONTINUATION.sub(" ", text)
    kill_verb_present = kill_context or bool(_KILL_VERB_RE.search(normalized))

    def rescan(source: str) -> bool:
        return _contains_host_interpreter_kill(source, depth=depth + 1, kill_context=kill_verb_present)

    if any(rescan(body) for body in _local_substitution_bodies(normalized)):
        return True
    for segment in _iter_command_segments(normalized):
        ssh = _ssh_invocation(segment)
        if ssh is not None:
            local_commands, remote_words, exempt = ssh
            if any(rescan(command) for command in local_commands):
                return True
            if exempt:
                continue
            if remote_words and rescan(" ".join(remote_words)):
                return True
        joined = " ".join(segment)
        stripped = _ARGV_LIST_PUNCTUATION.sub(" ", joined)
        for tokens in ([segment, stripped.split()] if stripped != joined else [segment]):
            if _segment_names_host_interpreter(tokens, _NAME_KILLERS):
                return True
            if kill_verb_present and _segment_names_host_interpreter(tokens, _NAME_ENUMERATORS):
                return True
    return False


def _ssh_invocation(segment: list[str]) -> Optional[tuple[list[str], list[str], bool]]:
    """For a tokenized segment whose executed command is ssh/autossh: (commands ssh runs LOCALLY
    from `-o ProxyCommand=…`/`LocalCommand=…`, the remote-command words, exempt). *exempt* means
    `ssh <non-loopback host> '<one remote command>'` with no option that redirects the connection
    (`-F`/`-J`/`-W`, HostName/ProxyJump/…): only then does the remote command run somewhere other
    than this host. Options are parsed the way ssh(1) parses them, so bundled short flags
    (`-voProxyCommand=…`, `-vF cfg`) and attached values are read, not skipped. The remote command
    itself (it may well mention 127.0.0.1, as the 2026-10-12 replay does) is not part of the target.
    None when the segment is not an ssh invocation."""
    index = _executed_command_index(segment)
    if index is None:
        return None
    name = _executable_name(segment[index]).lower()
    if name not in ("ssh", "autossh"):
        return None
    valued = _SSH_VALUED_FLAGS | {"M"} if name == "autossh" else _SSH_VALUED_FLAGS
    local_commands: list[str] = []
    redirected = False
    position = index + 1
    while position < len(segment) and segment[position].startswith("-") and segment[position] != "-":
        word = segment[position]
        position += 1
        if word == "--":
            break
        for offset in range(1, len(word)):
            flag = word[offset]
            if flag not in valued:
                continue
            value = word[offset + 1:]
            if not value and position < len(segment):
                value = segment[position]
                position += 1
            redirected = redirected or flag in _SSH_DEST_REDIRECT_FLAGS
            option = _SSH_CONFIG_OPTION_RE.match(value) if flag == "o" else None
            if option is not None:
                key = option.group(1).lower()
                redirected = redirected or key in _SSH_DEST_REDIRECT_KEYS
                if key in _SSH_LOCAL_COMMAND_KEYS and option.group(2).strip().lower() != "none":
                    local_commands.append(option.group(2))
            break
    if position >= len(segment):
        return local_commands, [], False
    # Exempt only the quoted-remote-command shape: exactly ONE word after the destination. Several
    # words (`ssh h pkill python3`, or a comment that swallowed a newline: `ssh h up # don't<NL>pkill
    # python3` tokenizes as one segment) keep the full scan, which is how main judged them.
    remote_words = [t for t in segment[position + 1:]
                    if not re.match(r"^\d*(?:[<>]{1,2}|&>{1,2}|>&|<&)$|^\d*[<>].+$|^-$", t)]
    target = " ".join(segment[index:position + 1])
    exempt = len(remote_words) == 1 and not redirected and not _LOOPBACK_HOST_RE.search(target)
    return local_commands, remote_words, exempt


_SSH_COMMAND_RE = re.compile(r"(?i)(?:^|\s)(?:/\S*/)?(?:ssh|autossh)\s")
_LOOPBACK_HOST_RE = re.compile(
    r"(?i)(?:^|[\s@\[:])(?:localhost|(?:::ffff:)?127\.\d{1,3}\.\d{1,3}\.\d{1,3}|::1|0\.0\.0\.0)\b"
)

# Rough shell-segment separators.  This is a heuristic split (it does not
# honour quoting), which errs on the side of BLOCKING: a separator inside an
# ssh remote-command string starts a "new segment" that no longer contains
# ``ssh``, so such a match falls back to blocked rather than allowed.
_SEGMENT_SPLIT_RE = re.compile(r"(?:\|\||&&|;|\||&|\$\(|`)")

# Command substitution INSIDE a double-quoted region still executes, so a
# lifecycle verb wrapped in `$(…)` or backticks is an invocation, not data.
_COMMAND_SUBSTITUTION_RE = re.compile(r"\$\(|`")


def _segment_is_ssh_remote(segment: str) -> bool:
    """True if *segment* (the shell segment leading up to a lifecycle match)
    is an ssh invocation targeting a non-loopback host."""
    if not _SSH_COMMAND_RE.search(segment):
        return False
    if _LOOPBACK_HOST_RE.search(segment):
        return False
    return True


def _match_is_ssh_remote(text: str, match_start: int) -> bool:
    """Return True if the lifecycle match at *match_start* sits inside an
    ssh invocation targeting a non-loopback host.

    Two shapes count. (1) The match's own shell segment starts with ssh
    (``ssh ace-ai 'systemctl restart hermes-gateway'``). (2) The match is
    INSIDE a quoted remote-command string that an ssh invocation opened
    earlier — on a previous line, or before a ``;`` in the same string
    (``ssh ace-ai 'cd ~/.hermes<NL>systemctl --user restart hermes-gateway'``).
    The local shell hands the whole quoted string to ssh, so a newline or
    separator inside it never starts a new LOCAL segment; the old line-scoped
    scan mis-read exactly that as a local restart and blocked a legitimate
    sibling-host fleet op (2026-09-25, ACE-AI's Agora unit, which happens to
    share the ``hermes-gateway`` unit name with this host's).

    Fail-closed in shape (2): a double-quoted region containing ``$(`` or a
    backtick before the match executes that substitution LOCALLY before ssh
    runs, so it is not exempted.
    """
    line_start = text.rfind("\n", 0, match_start) + 1
    prefix = text[line_start:match_start]
    # The command context for the match is the last shell segment before it.
    segment = _SEGMENT_SPLIT_RE.split(prefix)[-1]
    if _segment_is_ssh_remote(segment):
        return True
    # Shape (2): inside a quote region opened by an earlier ssh invocation.
    before = text[:match_start]
    qstart = _open_quote_start(before)
    if qstart is None:
        return False
    quoted = before[qstart + 1:]
    if before[qstart] == '"' and _COMMAND_SUBSTITUTION_RE.search(quoted):
        return False
    opener_line_start = before.rfind("\n", 0, qstart) + 1
    opener_segment = _SEGMENT_SPLIT_RE.split(before[opener_line_start:qstart])[-1]
    return _segment_is_ssh_remote(opener_segment)


# Text-only consumer commands: when a lifecycle phrase appears as a QUOTED
# ARGUMENT to one of these, it is DATA being printed/searched/read, not a
# gateway command being executed — so it cannot SIGTERM this process.
# Deliberately EXCLUDES shell interpreters (bash/sh/zsh/dash/eval/xargs/env
# etc.): `bash -c "hermes gateway restart"` re-executes the phrase and MUST
# stay blocked. Anchored at the start of the segment (optional leading path).
_TEXT_CONSUMER_RE = re.compile(
    r"(?i)(?:^|\s)(?:/\S*/)?(?:echo|printf|grep|egrep|fgrep|rg|cat|head|tail|"
    r"less|more|comm|diff|sed\s+-n|awk|jq|tee|column|sort|uniq|wc|"
    # Message-carrying VCS verbs. A commit/tag/stash message that merely
    # *documents* the lifecycle command (e.g. a fix whose commit body says
    # "run `hermes gateway restart` from a separate shell") is data, not an
    # invocation — the shell never executes the message text. Both conditions
    # in `_match_is_quoted_data` still apply, so this stays fail-closed:
    # `git commit -m "msg" && hermes gateway restart` keeps the lifecycle verb
    # OUTSIDE any open quote region and remains BLOCKED.
    r"git\s+(?:commit|tag|stash|notes|revert|merge|cherry-pick)"
    r")\b"
)


def _match_is_quoted_data(text: str, match_start: int, match_str: str) -> bool:
    """Return True if the Branch-A `hermes gateway restart|stop` match at
    *match_start* is a QUOTED DATA argument to a text-only consumer command
    (echo/grep/printf/…), rather than an executed gateway command.

    Two conditions BOTH required (fail-closed — any doubt → not-data → blocked):
      1. The match sits inside an open single/double quote region (a proper
         left-to-right scan, so a backtick or the other quote nested inside is
         treated as literal), and that region closes after the match.
      2. The enclosing shell segment's leading command is a text-only consumer
         and NOT a shell interpreter (bash -c "…" stays blocked).

    The quote scan runs over the WHOLE text, not the match's line. A shell
    quote region spans newlines (`git commit -m "line1<NL><NL>line3"`), so a
    line-scoped scan sees no open quote on line 3 and mis-reads genuine quoted
    data as an executed command. That produced a real false positive: a commit
    whose message documented the lifecycle command was blocked (#papercut
    2026-08-16). Scanning the whole text mirrors what the shell actually does.

    Only applied to Branch A. The launchctl/systemctl/pkill branches are not
    exempted here — their command identifiers are distinctive enough that a
    quoted-data occurrence is vanishingly rare and not worth the bypass risk.
    """
    prefix = text[:match_start]
    suffix = text[match_start + len(match_str):]

    # Condition 0 (parity merge 2026-08-29): a text consumer whose output is
    # PIPED INTO A SHELL executes the very lines it matched --
    # `grep -r 'hermes gateway restart' . | sh` runs the command. Upstream's
    # data-sink masker has always fail-closed on this shape via
    # `_PIPE_TO_INTERPRETER`; the fork's quoted-data exemption predates that
    # masker and had no equivalent guard, so unioning the two exemptions
    # without this check let the pipe-to-shell form through. Scoped to the
    # match's own logical line so an unrelated pipe elsewhere in a multi-line
    # payload cannot revive the false positive this exemption exists to fix.
    _line_start = text.rfind("\n", 0, match_start) + 1
    _line_end = text.find("\n", match_start)
    _line = text[_line_start:] if _line_end == -1 else text[_line_start:_line_end]
    if _PIPE_TO_INTERPRETER.search(_line) or _feeds_executor(text[_line_start:]):
        return False   # `| env bash`, `| sudo -u x sh`, a `|` continued on the next line (7bdfbaaa)

    # Condition 1: a single/double quote region is OPEN at the match, and it
    # closes somewhere in the suffix (data is bounded, not a trailing dangle).
    open_at = _open_quote_start(prefix)
    if open_at is None or (open_q := prefix[open_at]) not in suffix:
        return False

    # Condition 1b: no COMMAND SUBSTITUTION between the opening quote and the
    # match. Inside a double-quoted region `$(…)` still executes, so
    # `git commit -m "$(hermes gateway restart)"` is an invocation wearing a
    # message's clothes. Single quotes suppress substitution, so only `"` needs
    # the check.
    #
    # BACKTICKS ARE DELIBERATELY NOT TREATED AS SUBSTITUTION HERE, and that is
    # a measured tradeoff rather than an oversight. Measured 2026-08-16, these
    # two are textually IDENTICAL by every local signal — same backtick count
    # before the match (1) and after it (1):
    #     prose : git commit -m "Run `hermes gateway restart` from a shell."
    #     subst : git commit -m "`hermes gateway restart`"
    # No parity or counting rule can separate them without a real shell parse.
    # Blocking both resurrects the false positive this fix exists to remove
    # (documenting a lifecycle command in a commit message is extremely common;
    # wrapping one in backticks *inside a commit message* to execute it is not
    # a way anyone actually restarts a gateway — and `$(…)`, the form someone
    # would reach for, IS blocked). The residual risk is bounded: reaching this
    # branch already requires the segment command to be a text-only consumer
    # from the allowlist, so a bare `` `cmd` `` at a shell prompt is unaffected.
    quoted_region = prefix[prefix.rfind(open_q) + 1:]
    if open_q == '"' and "$(" in quoted_region:
        return False

    # Condition 2: the segment's command is a text-only consumer, not an
    # interpreter. Split on shell separators OUTSIDE quotes isn't worth the
    # complexity here — the prefix up to the match is within one quoted arg, so
    # take the segment before the opening quote and check its leading command.
    seg_prefix = prefix[: prefix.rfind(open_q)]
    segment = _SEGMENT_SPLIT_RE.split(seg_prefix)[-1]
    return bool(_TEXT_CONSUMER_RE.search(segment))
# A backslash immediately followed by a newline is a POSIX shell line
# continuation — the shell joins the two lines before parsing. Every branch
# above uses `[^\n]*` between its verb and the gateway identifier so the
# match can't span unrelated lines of a longer cron prompt/script, but that
# also means a real multi-line shell invocation split across continuation
# lines (e.g. `launchctl submit \` / `  -l ai.hermes.gateway-... \` / `  -- ...`,
# the exact reported shape in #62891) would otherwise slip past. Collapse
# continuations to a single space before matching, mirroring what the shell
# itself does, rather than loosening `[^\n]*` and risking false positives
# across genuinely separate lines.
_SHELL_LINE_CONTINUATION = re.compile(r"\\\r?\n[ \t]*")

# Python argv-list punctuation (#68289): `subprocess.run(["launchctl",
# "bootout", ...])` separates the words the OS will exec with brackets and
# commas rather than spaces. Stripped before the token-join re-scan only —
# never from the raw text, so prose stays governed by the primary pattern.
_ARGV_LIST_PUNCTUATION = re.compile(r"[\[\],]+")


# Branch A2 (#78028): the same foot-gun written with an explicit profile
# selector — `hermes -p <profile> gateway restart|stop` / `--profile <name>`
# / `--profile=<name>`. The selector token between `hermes` and `gateway`
# breaks Branch A's literal adjacency. Unlike Branch A this form is NOT
# unconditionally self-targeting: issued from inside gateway `zeus`,
# `hermes -p venus gateway restart` operates on a sibling profile's gateway
# and is a legitimate fleet operation. The pattern captures the named
# profile so `contains_gateway_lifecycle_command` can block only the
# self-targeting shape (named profile == the profile running the guard).
# `start` stays excluded for the same reason as Branch A.
_PROFILE_FLAG_LIFECYCLE_PATTERN = re.compile(
    r"(?i)"
    r"hermes"
    # Asked once per `hermes`: flags lead up to the subcommand. Otherwise every selector in a long
    # row of flags read the rest of the row again.
    r"(?=(?:\s++-\S++(?:\s++(?!-\S)\S++)?)*\s+gateway\s+(?:restart|stop))"
    r"\s+"
    # Each flag has one parse: '-' plus its remainder, never two ways to split
    # '--'. A following flag cannot also be an optional value (#129281).
    # Possessive token/space runs avoid repartitioning whitespace on failure;
    # whole flag groups can still backtrack to expose the profile selector.
    # Do not cap the number of flags: that would silently allow long self-stops.
    r"(?:-\S++(?:\s++(?!-\S)\S++)?\s++)*"
    # The selector itself: `--profile=<name>` or the space-separated
    # `-p <name>` / `--profile <name>` — exactly the shapes the CLI's
    # `_apply_profile_override` accepts.
    r"(?:--profile=([^\s]+)|(?:-p|--profile)\s+([^\s]+))"
    # Any global flags between the selector and the subcommand.
    r"(?:\s++-\S++(?:\s++(?!-\S)\S++)?)*"
    r"\s+gateway\s+(?:restart|stop)"
)


def _current_profile_name() -> Optional[str]:
    """Profile running the guard (``hermes_cli.profiles.current_profile_name``); ``None`` if none."""
    from hermes_cli.profiles import current_profile_name

    return current_profile_name()


def _named_profile_is_current(named: str) -> bool:
    """True when *named* is the profile executing the guard (self-targeting)."""
    current = _current_profile_name()
    if not current:
        # No profile identity available: cannot prove self-targeting, so do
        # not block — sibling restarts must stay allowed (#78028).
        return False
    return named.strip().casefold() == current.strip().casefold()


# Branch B only catches `launchctl <verb> ... hermes[.-]?gateway` when the
# label literally appears AFTER the verb in the same `[^\n]*` span, and its
# verb list is missing `bootout`/`kill`/`disable`/`remove` entirely (2026-08-02
# incident). `bootout` is the one that actually unloads a job's registration
# — worse than `stop`/`kickstart`, which just bounce a still-registered job.
#
# A shell loop that builds the label from a list defined EARLIER in the same
# command — `for item in 'ai.hermes.gateway-apollo:...' 'ai.hermes.gateway:...';
# do label=${item%%:*}; launchctl bootout "gui/$uid/$label"; done` — puts the
# literal label text in a different `;`-separated segment than the verb, so
# no amount of same-segment tokenization sees it: the token next to `bootout`
# is the unexpanded variable `$label`, not the string "hermes.gateway". This
# incident command evaded Branch B on both counts (missing verb AND order)
# and unloaded all 4 profiles' launchd jobs with zero approval.
#
# Unlike `submit`/`bootstrap` (handled separately, fully label-independent,
# because a NEW job's label is attacker-chosen), these verbs act on an
# EXISTING job, so anchoring to the hermes-gateway label is still correct —
# `test_safe_commands` requires unrelated-label ops (e.g. `launchctl unload
# ai.hermes.update-checker.plist`) to stay unblocked. The fix is checking
# "verb anywhere AND label anywhere", not "label right after verb".
_LAUNCHCTL_LIFECYCLE_VERBS_RE = re.compile(
    r"(?i)\blaunchctl\s+(?:kickstart|unload|load|stop|restart|bootout|kill|disable|remove)\b"
)
_HERMES_GATEWAY_LABEL_RE = re.compile(r"(?i)\bhermes[.\-]?gateway\b")


def _contains_launchctl_gateway_lifecycle(normalized_text: str) -> bool:
    """Order-independent companion to Branch B — see comment above."""
    return bool(_LAUNCHCTL_LIFECYCLE_VERBS_RE.search(normalized_text)) and bool(
        _HERMES_GATEWAY_LABEL_RE.search(normalized_text)
    )


# ---------------------------------------------------------------------------
# Self-awareness for the launchd/systemd branches (2026-09-19)
# ---------------------------------------------------------------------------
#
# `_HERMES_GATEWAY_LABEL_RE` above is LABEL-BLIND: it matches *any* hermes
# gateway label, so a supervised gateway was blocked from running
# `launchctl bootout gui/501/ai.hermes.gateway` even when that label belongs
# to a DIFFERENT profile's gateway. The #30719 respawn loop this guard exists
# to prevent needs the command to kill THIS process — a sibling profile's
# launchd job cannot do that, and recovering a wedged sibling is precisely the
# break-glass job of a dedicated recovery profile (the 2026-09-19 state.db
# corruption recovery had to be laundered through `ssh localhost 'nohup bash
# script &'` because of this).
#
# The discrimination mirrors `_named_profile_is_current` (#78028), which
# already does exactly this for Branch A's `hermes -p <profile> gateway
# restart` form: block only when the named target IS us.
#
# Anchored, FULL-label patterns — deliberately stricter than
# `_HERMES_GATEWAY_LABEL_RE`, which matches the bare substring `hermes.gateway`
# anywhere. Sibling discrimination requires an explicit, complete service
# identifier; anything less stays blocked by the label-blind path.
_LAUNCHD_GATEWAY_LABEL_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_.\-])ai\.hermes\.gateway(?:-[A-Za-z0-9_-]+)?"
)
# systemd units are named by `hermes_cli.gateway.get_service_name()`:
# `hermes-gateway` for the default root, `hermes-gateway-<profile>` for
# `<root>/profiles/<profile>` (plus a short-hash suffix for arbitrary homes).
_SYSTEMD_GATEWAY_UNIT_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_.\-])hermes-gateway(?:-[A-Za-z0-9_-]+)?(?:\.service)?"
)

# An unexpanded shell variable / command substitution can expand to OUR OWN
# label at runtime, so a sibling-only verdict is unsound whenever one sits in
# the same command segment as a lifecycle verb.
_UNEXPANDED_SHELL_VALUE_RE = re.compile(r"\$\{?\w|\$\(|`|\$\{")
_LIFECYCLE_TOOL_RE = re.compile(r"(?i)\b(?:launchctl|systemctl)\b")
_SIBLING_SEGMENT_SPLIT_RE = re.compile(r"\|\||&&|;|\||&|\n")
_LAUNCHCTL_SUBMIT_MATCH_RE = re.compile(r"(?i)^\s*launchctl\s+submit\b")

# How long one referenced-script read may take. A read the reader process cannot complete (it times
# out, crashes or does not start) refuses the command, whether the command runs the file or only
# mentions it: an unread file may be code an interpreter runs.
_WORKER_TIMEOUT_S = 5.0


def _normalize_service_name(token: str) -> str:
    """Canonicalize a launchd label / systemd unit token for comparison."""
    name = token.strip().strip("\"'").casefold()
    name = name.removesuffix(".plist")
    name = name.removesuffix(".service")
    return name


def _systemd_self_unit() -> Optional[str]:
    """Return this process's own hermes-gateway systemd unit, if any.

    ``INVOCATION_ID`` is set by systemd for every service it starts, but it
    does not carry the unit NAME, so the name is read from the process's own
    cgroup path. Returns ``None`` off systemd (e.g. macOS/launchd) or when the
    owning unit is not a hermes gateway.
    """
    if not (os.environ.get("INVOCATION_ID") or "").strip():
        return None
    try:
        with open("/proc/self/cgroup", "r", encoding="utf-8", errors="replace") as fh:
            cgroup = fh.read()
    except (OSError, ValueError):
        return None
    match = _SYSTEMD_GATEWAY_UNIT_RE.search(cgroup)
    if match is None:
        return None
    return _normalize_service_name(match.group(0))


def _profile_derived_self_names() -> set[str]:
    """Self service names derived from this process's HERMES_HOME.

    Only trusted when HERMES_HOME is the default root or a named profile under
    it. An arbitrary HERMES_HOME (test sandbox, ad-hoc path) makes
    ``get_service_name()`` fall back to a short *hash* suffix, which is a
    fabricated identity rather than a real installed service — returning it
    would make the genuinely-installed ``ai.hermes.gateway`` look like a
    sibling. Fail closed (empty set) in that case.
    """
    try:
        from hermes_cli.gateway import (
            _home_owns_bare_service_name,
            _profile_name_from_home,
            get_hermes_home,
            get_launchd_label,
            get_service_name,
        )
        from hermes_constants import get_default_hermes_root

        home = Path(str(get_hermes_home())).resolve()
        default = Path(str(get_default_hermes_root())).resolve()
        # Same basis `_profile_suffix` uses: anything else gets the hash
        # suffix, i.e. a fabricated identity — fail closed.
        if not (
            _home_owns_bare_service_name(home)
            or _profile_name_from_home(home, default)
        ):
            return set()
        names: set[str] = set()
        label = get_launchd_label()
        if label:
            names.add(_normalize_service_name(label))
        unit = get_service_name()
        if unit:
            names.add(_normalize_service_name(unit))
        return names
    except (MemoryError, RecursionError):
        raise
    except Exception:
        return set()


def _self_gateway_service_names() -> set[str]:
    """Return the launchd labels / systemd units that mean THIS gateway.

    Sources, most authoritative first:

    * ``XPC_SERVICE_NAME`` — launchd tells a supervised job its own label
      verbatim, so when it names a hermes gateway it is definitive and the
      profile-derived launchd label is not consulted.
    * the systemd unit owning this process (``INVOCATION_ID`` + cgroup).
    * the profile-derived names for the current ``HERMES_HOME``.

    An EMPTY set means "identity undeterminable" and every caller must then
    fail closed (keep blocking) — a sibling verdict we cannot justify is worse
    than a false block.

    Note the self *watchdog* job (``ai.hermes.gateway-watchdog`` and profile
    equivalents) is deliberately NOT self: stopping the watchdog does not kill
    the gateway, so it is a legitimate sibling target.
    """
    names: set[str] = set()

    launchd_from_env: Optional[str] = None
    xpc = (os.environ.get("XPC_SERVICE_NAME") or "").strip()
    if xpc:
        candidate = _normalize_service_name(xpc)
        if _LAUNCHD_GATEWAY_LABEL_RE.fullmatch(candidate):
            launchd_from_env = candidate
            names.add(candidate)

    systemd_from_env = _systemd_self_unit()
    if systemd_from_env:
        names.add(systemd_from_env)

    for derived in _profile_derived_self_names():
        is_launchd = derived.startswith("ai.hermes.gateway")
        if is_launchd and launchd_from_env is not None:
            continue
        if not is_launchd and systemd_from_env is not None:
            continue
        names.add(derived)
    return names


def describe_self_gateway_identity() -> str:
    """Human-readable description of this gateway's own service identity."""
    names = sorted(_self_gateway_service_names())
    if not names:
        return ""
    launchd = [n for n in names if n.startswith("ai.hermes.gateway")]
    systemd = [n for n in names if not n.startswith("ai.hermes.gateway")]
    parts: list[str] = []
    if launchd:
        parts.append("launchd job " + ", ".join(launchd))
    if systemd:
        parts.append("systemd unit " + ", ".join(f"{n}.service" for n in systemd))
    return "this gateway runs as " + " / ".join(parts)


def _explicit_gateway_service_names(text: str) -> set[str]:
    """Every FULL gateway label / unit name written literally in *text*."""
    found: set[str] = set()
    for pattern in (_LAUNCHD_GATEWAY_LABEL_RE, _SYSTEMD_GATEWAY_UNIT_RE):
        for match in pattern.finditer(text):
            found.add(_normalize_service_name(match.group(0)))
    return found


def _lifecycle_verb_segment_has_unexpanded_value(text: str) -> bool:
    """True when a shell variable/substitution shares a segment with a verb."""
    for line in text.splitlines() or [text]:
        for segment in _SIBLING_SEGMENT_SPLIT_RE.split(line):
            if not _LIFECYCLE_TOOL_RE.search(segment):
                continue
            if _UNEXPANDED_SHELL_VALUE_RE.search(segment):
                return True
    return False


def _lifecycle_targets_only_sibling_gateways(text: str) -> bool:
    """True when every explicit lifecycle target is a SIBLING gateway.

    All four conditions must hold, otherwise the caller keeps blocking:

    1. this process's own service identity is determinable;
    2. *text* names at least one full gateway label / unit explicitly;
    3. none of those names is one of ours;
    4. no unexpanded shell value sits in the same segment as a lifecycle
       tool (it could expand to our own label).
    """
    self_names = _self_gateway_service_names()
    if not self_names:
        return False
    targets = _explicit_gateway_service_names(text)
    if not targets:
        return False
    if targets & self_names:
        return False
    if _lifecycle_verb_segment_has_unexpanded_value(text):
        return False
    return True


def _match_is_sibling_exemptable(matched: str) -> bool:
    """True for launchd/systemd branch matches eligible for sibling exemption.

    ``launchctl submit`` never qualifies: it registers a BRAND NEW KeepAlive
    job whose label is chosen by whoever writes the command, so the label text
    proves nothing about what the job will do (#62891). Branch A
    (``hermes gateway restart``) is excluded too — it has its own
    profile-aware discrimination (#78028) — as is Branch D (``pkill``), which
    targets by process pattern rather than by service label.
    """
    head = matched.lstrip().lower()
    if not (head.startswith("launchctl") or head.startswith("systemctl")):
        return False
    if _LAUNCHCTL_SUBMIT_MATCH_RE.match(matched):
        return False
    return True


def describe_gateway_lifecycle_command(text: str) -> Optional[str]:
    """Return a one-line description of the FIRST gateway lifecycle command in *text* (which token,
    at which position tripped the guard), or ``None`` when there is none.

    Matches that are ssh-wrapped to a remote (non-loopback) host are
    exempt — restarting a *different* machine's gateway is legitimate fleet
    maintenance and cannot SIGTERM-loop this process (see
    ``_match_is_ssh_remote``).

    Matches in two passes. The first is the raw-text regex above — cheap,
    and the only pass that can fire on non-shell inputs shlex can't
    tokenize (e.g. a Python source string). The second re-runs the same
    pattern against each command segment after shell tokenization, where
    quotes and backslash escapes have already been resolved.

    That second pass exists because a real shell resolves quote-splicing
    (``kick"start"``) and backslash-escaping (``kick\\start``) into one
    literal word — ``kickstart`` — before the command ever runs. The raw
    text still has the quote or backslash sitting between the verb's two
    halves, so the first pass alone lets a spliced verb reach
    ``launchctl``/``systemctl`` untouched while still executing as the
    blocked lifecycle command (#80269, reported against #80260's bootout
    parity fix). Tokenizing closes that gap while keeping the same
    gateway-label anchoring (``_GATEWAY_LIFECYCLE_PATTERN`` still requires
    a ``hermes``/``gateway`` token) — this function is the single choke
    point ``_contains_unsafe_gateway_action`` calls at every recursion
    level, so referenced-script and ``sh -c`` payload scanning inherit the
    fix automatically.
    """
    if not text:
        return None
    # Heredoc bodies that are provably inert data (quoted delimiter, data-sink
    # consumer like `cat > file <<'EOF'`) are masked before scanning (#88336):
    # a runbook line "a human can run: hermes gateway restart" inside such a
    # body is documentation, not a command this shell will execute. The
    # stripper fails open on ANY ambiguity (unquoted delimiter, shell
    # consumer, unterminated body), so executable heredocs are still scanned.
    #
    # Unless the command WRITES and then RUNS (`cat > x.sh <<'EOF' … EOF; bash x.sh`,
    # `printf '<verb>' > x.sh && bash x.sh`): the bytes written are what executes, so
    # neither the heredoc strip nor the quoted-data / text-consumer exemptions below apply
    # (Apollo r2 on t_4fded0bd: the lifecycle verb's own write-then-run passed).
    #
    # ``mask_code_consumers=False`` keeps python/osascript bodies visible: their payload reaches a
    # shell at runtime (``os.system``, ``do shell script``), so masking it here would let an inline
    # lifecycle command hide in the blanked body (#127698). The walk's data-exempted scan reads a
    # python body by its AST instead (``_mask_python_data_strings``).
    from approval.detection.shell_heredoc import strip_inert_heredoc_bodies

    writes_then_runs = _writes_then_runs(text)
    if not writes_then_runs:
        text = strip_inert_heredoc_bodies(text, mask_code_consumers=False)
    # Collapse POSIX shell line-continuations first (#62891) so a multi-line
    # invocation cannot slip past the `[^\\n]*` branches.
    normalized = _SHELL_LINE_CONTINUATION.sub(" ", text)
    for match in _lifecycle_matches(_GATEWAY_LIFECYCLE_PATTERN, normalized):
        # ssh-wrapped remote lifecycle commands are legitimate fleet ops.
        if _match_is_ssh_remote(normalized, match.start()):
            continue
        # Branch A only (`hermes gateway restart|stop`): exempt when the phrase
        # is quoted DATA fed to a text-only consumer (echo/grep/printf/…), not
        # an executed command. Interpreter re-exec (bash -c "…") is NOT exempt.
        matched = match.group(0)
        if matched.lower().startswith("hermes") and not writes_then_runs and _match_is_quoted_data(
            normalized, match.start(), matched
        ):
            continue
        # Self-aware launchd/systemd exemption: a command whose only explicit
        # lifecycle targets are SIBLING gateway services cannot kill this
        # process, so the #30719 rationale does not apply.
        if _match_is_sibling_exemptable(matched) and _lifecycle_targets_only_sibling_gateways(
            normalized
        ):
            continue
        return _describe_hit(normalized, match.start(), matched)
    # Profile-flag form (#78028): `hermes -p <profile> gateway restart|stop`
    # bypasses Branch A because the selector sits between `hermes` and
    # `gateway`. It is only the same foot-gun when the named profile IS the
    # profile running the guard — sibling-profile restarts are legitimate
    # fleet operations and stay allowed.
    profile_match = _first_match(_PROFILE_FLAG_LIFECYCLE_PATTERN, normalized)
    if profile_match:
        named = profile_match.group(1) or profile_match.group(2)
        if named:
            # Profile ids cannot contain quotes (hermes_cli.profiles
            # enforces `^[a-z0-9][a-z0-9_-]{0,63}$`), so a shell-quoted
            # `-p 'zeus'` compares equal to the bare name.
            named = named.strip().strip("\"'")
            if _named_profile_is_current(named):
                return _describe_hit(normalized, profile_match.start(), profile_match.group(0))
    # Token-aware second pass (#80269): re-run the pattern on shell-tokenized
    # segments where quotes/escapes are resolved, closing splice bypasses
    # like `kick"start"`. Runs after the profile-flag check so both passes
    # apply independently. Tokens are additionally re-joined with Python
    # argv-list punctuation ([ ] ,) stripped (#68289): the same command
    # reaches this guard as `subprocess.run(["launchctl", "bootout", ...])`
    # from execute_code, where commas and brackets — not spaces — separate
    # the argv words the OS will actually see.
    #
    # The fork's raw-pass exemptions must hold here too — tokenization
    # RESOLVES the very quotes/ssh-prefixes the exemptions keyed on, so
    # without these guards the second pass re-blocked what the first pass
    # correctly allowed:
    #   * ssh-wrapped remote lifecycle command (non-loopback target) — the
    #     command runs under the REMOTE sshd; re-checked on the joined
    #     segment via the same _SSH_COMMAND_RE/_LOOPBACK_HOST_RE pair.
    #   * Branch-A phrase quoted as DATA to a text-only consumer
    #     (echo/grep/printf/…). Post-tokenization the quotes are gone, so
    #     the consumer identity carries the exemption: the segment's
    #     command must match _TEXT_CONSUMER_RE (which deliberately
    #     excludes every shell interpreter, so `bash -c "…"` stays
    #     blocked) and the match must be the Branch-A `hermes …` form.
    for segment in _iter_command_segments(normalized):
        joined = " ".join(segment)
        if not _NAMES_HERMES_RE.search(joined):
            continue
        if _SSH_COMMAND_RE.search(joined) and not _LOOPBACK_HOST_RE.search(joined):
            continue
        _seg_match = _first_match(_GATEWAY_LIFECYCLE_PATTERN, joined)
        if _seg_match is None:
            stripped = _ARGV_LIST_PUNCTUATION.sub(" ", joined)
            if stripped != joined:
                _seg_match = _first_match(_GATEWAY_LIFECYCLE_PATTERN, stripped)
        if _seg_match is not None:
            if (_seg_match.group(0).lower().startswith("hermes") and not writes_then_runs
                    and _TEXT_CONSUMER_RE.match(joined)):
                continue
            if _match_is_sibling_exemptable(
                _seg_match.group(0)
            ) and _lifecycle_targets_only_sibling_gateways(joined):
                continue
            return f"`{_seg_match.group(0).strip()}` at command position (tokenized segment `{joined[:80]}`)"
    # Order-independent launchctl pass (#77083): a shell loop can build the
    # gateway label from a variable defined in an earlier `;`-separated
    # segment (`label=${item%%:*}; launchctl bootout "gui/$uid/$label"`), so
    # neither the same-span regex nor same-segment tokenization sees verb
    # and label together. Check "verb anywhere AND label anywhere" instead.
    #
    # Parity merge 2026-08-29: this upstream pass runs AFTER the match loop,
    # so it never saw the fork's ssh-remote exemption and re-blocked
    # `ssh macbook 'launchctl kickstart ... ai.hermes.gateway'` -- a remote
    # host's launchd job, which cannot SIGTERM this process (the #30719
    # respawn loop needs a LOCAL restart). Apply the same
    # _SSH_COMMAND_RE/_LOOPBACK_HOST_RE pair the loop and the tokenized
    # second pass already use, per line so a later local segment is still
    # caught by its own line.
    _offset = 0
    for _line in normalized.split("\n"):
        _line_start = _offset
        _offset += len(_line) + 1
        if not _contains_launchctl_gateway_lifecycle(_line):
            continue
        if _SSH_COMMAND_RE.search(_line) and not _LOOPBACK_HOST_RE.search(_line):
            continue
        # 2026-09-25: the line sits inside a quoted remote command that an
        # ssh invocation opened on an EARLIER line — the whole quoted string
        # runs under the remote sshd (same rule as _match_is_ssh_remote).
        _lc = re.search(r"(?i)launchctl", _line)
        if _lc is not None and _match_is_ssh_remote(normalized, _line_start + _lc.start()):
            continue
        # Self-aware exemption (2026-09-19): this pass is deliberately
        # label-BLIND, so it also caught sibling-only lines. Explicit
        # sibling-only targets are exempt; a variable-built label in a
        # lifecycle segment is not (it could expand to our own label).
        if _lifecycle_targets_only_sibling_gateways(_line):
            continue
        return f"`{_line.strip()[:120]}` (launchctl verb and a gateway label on one line)"
    # Branch E (#113667): killers aimed at the interpreter image itself carry no hermes/gateway token.
    if contains_host_interpreter_kill(normalized):
        return "a process killer aimed at the interpreter image hosting this gateway"
    return None


def _describe_hit(text: str, start: int, matched: str) -> str:
    """Name the tripping token and where it sits (line/column in the command text)."""
    line_no = text.count("\n", 0, start) + 1
    col = start - (text.rfind("\n", 0, start) + 1) + 1
    return f"`{matched.strip()[:120]}` at line {line_no}, column {col}"


def contains_gateway_lifecycle_command(text: str) -> bool:
    """Boolean form of :func:`describe_gateway_lifecycle_command`."""
    return describe_gateway_lifecycle_command(text) is not None


_SHELL_EXECUTABLES = frozenset({"sh", "bash", "dash", "ksh", "zsh"})
# `bash -n script` / `sh -n script` parses the script and exits WITHOUT executing it (POSIX sh(1)
# "-n: Read commands but do not execute them"), so the script's lifecycle commands never run; it
# is a syntax check, the same class as `shellcheck script` and `cat script`, which already pass.
# Scanning the operand here refused `bash -n` on every script written FOR a remote host that
# contains `systemctl restart <gateway>` (papercut, 2026-10-06, Apollo). Fail-CLOSED edges kept:
# `-n` combined with `-c` still breaks out below (the -c payload is scanned by the sh -c path),
# and `bash -n script; bash script` is two segments — the second is still walked.
# bash long options that consume the NEXT argument: `bash --rcfile -n script` executes script.
_SHELL_LONG_OPTIONS_WITH_VALUES = frozenset({"--rcfile", "--init-file"})


def _shell_option_noexec(name: str, enable: bool, noexec: bool) -> bool:
    """Apply one `-o NAME` / `+o NAME` / zsh `--NAME` to the noexec state, failing closed.

    zsh folds case and `_` and reads the `exec` name as the inverse of noexec, so `-o exec`,
    `+o NO_EXEC` and `--exec` all clear it. Only the exact `noexec` spelling SETS it: a variant
    that bash rejects must never be the reason the guard skips a script.
    """
    folded = name.lower().replace("_", "")
    if folded == "noexec":
        return True if enable and name == "noexec" else (noexec if enable else False)
    if folded == "exec":
        return False if enable else noexec
    return noexec
def _shell_noexec_state(arguments: list[str]) -> tuple[bool, int, bool]:
    """Effective noexec state of a shell's leading options: ``(noexec, operand_index, saw_c)``.

    The ONE option parser for `bash -n` decisions (the referenced-script walk and the
    write-then-run check both use it), so `+o noexec`, `-n +n`, `-xo errexit` and zsh's
    `--exec` re-enable execution everywhere alike (Prism 1fc8d7bd on #1917, t_9c269c34).
    ``saw_c`` is True when a `-c` cluster ended the scan.
    """
    arg_index = 0
    # Track the EFFECTIVE noexec state: the shell applies options left to right, so
    # `-n +o noexec`, `-n +n` and `-o noexec +o noexec` re-enable execution. In a short
    # cluster (`-xo`, `+eo`) `-` sets and `+` clears each letter, and every `o`/`O`
    # letter consumes the next argument as its value (`-xo errexit script`). zsh also
    # takes `--name` for `-o name` and the inverted `exec` name (`-n -o exec`).
    noexec = False
    while arg_index < len(arguments):
        argument = arguments[arg_index]
        if argument in {"--", "-", "+"}:
            arg_index += 1
            break
        if argument == "--command":
            return noexec, arg_index, True
        if argument.startswith("--"):
            noexec = _shell_option_noexec(argument[2:], True, noexec)
            arg_index += 2 if argument in _SHELL_LONG_OPTIONS_WITH_VALUES else 1
            continue
        if len(argument) < 2 or argument[0] not in "-+":
            break
        letters = argument[1:]
        if argument[0] == "-" and "c" in letters:
            return noexec, arg_index, True   # the -c payload is scanned by the sh -c path
        enable = argument[0] == "-"
        arg_index += 1
        for letter in letters:
            if letter == "n":
                noexec = enable
            elif letter in "oO":
                value = arguments[arg_index] if arg_index < len(arguments) else ""
                arg_index += 1
                if letter == "o":
                    noexec = _shell_option_noexec(value, enable, noexec)
    return noexec, arg_index, False


_MAX_REFERENCED_SCRIPT_BYTES = 1024 * 1024
_MAX_REFERENCED_SCRIPT_DEPTH = 8
_CONTROL_CHARS = frozenset(";&|()")


# FileProvider-backed subtrees (iCloud Drive, ~/Library/CloudStorage); one list shared with the reader.
_CLOUD_PLACEHOLDER_MARKERS = script_reader.CLOUD_PLACEHOLDER_MARKERS


def _resolve_lenient(path: Path) -> Path:
    """``path.resolve(strict=False)``, falling back to *path* on OSError (unreadable/long),
    ValueError (embedded NUL from decoded binary tokenized as a path) or RuntimeError (a symlink
    loop, Python 3.12 and older) — never crash the guard."""
    try:
        return path.resolve(strict=False)
    except RecursionError:
        raise  # also a RuntimeError, but it says nothing about the path
    except (OSError, ValueError, RuntimeError):
        return path


def _is_cloud_placeholder_path(path: Path) -> bool:
    """Return True for paths inside a macOS FileProvider-backed subtree.

    ``O_NONBLOCK`` does not make regular-file reads non-blocking.  Opening an
    evicted FileProvider placeholder below ``~/Library/Mobile Documents``
    (iCloud Drive) or ``~/Library/CloudStorage`` (Dropbox / OneDrive /
    Google Drive and other third-party providers) can therefore wait
    indefinitely for hydration.  The lifecycle guard runs before a terminal
    command's timeout starts, so it must identify this boundary from path
    metadata and fail closed without opening the file.
    """
    parts = path.parts
    return any(
        parts[index - 1] == "Library" and part in _CLOUD_PLACEHOLDER_MARKERS
        for index, part in enumerate(parts)
        if index
    )

def _on_cloud_path(path: Path) -> bool:
    """Lexical OR resolved cloud check: covers direct cloud paths and local symlinks into one."""
    return _is_cloud_placeholder_path(path) or _is_cloud_placeholder_path(_resolve_lenient(path))


# Executables whose arguments are DATA, not commands: search patterns, SQL
# statements, log filters. None of these can execute their argument text, so
# a lifecycle-shaped string inside their arguments (a grep pattern hunting
# for `systemctl restart hermes-gateway` in syslog, a SQL LIKE literal over a
# restart-events table) is diagnostics, not a lifecycle command. Deliberately
# conservative: no `awk` (system()), no `sed` (`s///e`), no `echo`/`printf`
# (routinely piped into a shell), no `mysql` (`\\!` and `system` escapes).
_DATA_SINK_EXECUTABLES = frozenset(
    {"grep", "egrep", "fgrep", "rg", "ag", "ack", "journalctl", "sqlite3", "psql"}
)
# Argument shapes that can smuggle execution back INTO a data sink: command
# and process substitution anywhere, sqlite3 dot-commands (`.shell ...`),
# psql backslash escapes (`\! ...`). Any hit disables masking for the whole
# segment — fail closed to the plain regex verdict.
_UNSAFE_DATA_ARG_MARKERS = ("`", "$(", "<(", ">(", "\\!")
# A leading dot also disables masking, because sqlite3 spells its escapes as
# dot-commands (`.shell`, `.system`, `.import`). But `.`, `./x` and `../x`
# are ordinary path operands, and `grep -r <pattern> .` is a far more common
# shape than any dot-command — treating those as escapes disabled the
# exemption for the single most ordinary way to run a recursive search,
# blocking `grep -r 'systemctl restart hermes-gateway' .` outright. Require a
# dot followed by a NAME character so a relative path stays a path.
_DOT_COMMAND_ARGUMENT = re.compile(r"^\.[A-Za-z]")
# A data sink piped into a shell/interpreter can feed matched lines straight
# to execution (`grep 'systemctl restart hermes-gateway' f | sh`); never mask
# such a line.
_PIPE_TO_INTERPRETER = re.compile(
    r"\|\s*&?\s*(?:sudo\s+)?(?:sh|bash|dash|ksh|zsh|xargs|eval|source)\b"
)

# Heredoc opener: `<<EOF`, `<<-EOF`, `<<'EOF'`, `<<"EOF"`. The delimiter's
# quoting matters — a QUOTED delimiter means the shell performs no expansion on
# the body at all, so `$(…)`/backticks in it are inert literal text.
_HEREDOC_OPEN_RE = re.compile(
    r"<<-?\s*(?:'(?P<q1>[A-Za-z_][A-Za-z0-9_]*)'"
    r"|\"(?P<q2>[A-Za-z_][A-Za-z0-9_]*)\""
    r"|(?P<bare>[A-Za-z_][A-Za-z0-9_]*))"
)


def _heredoc_delimiter(match: re.Match[str]) -> str:
    return match.group("q1") or match.group("q2") or match.group("bare") or ""


# A heredoc whose RECEIVING command is a shell/interpreter executes its body
# (`bash <<EOF` / `sh <<'EOF'`), so such a body is code, never data.
_HEREDOC_TO_INTERPRETER = re.compile(
    r"(?i)(?:^|[|;&]|\s)(?:sudo\s+)?(?:/\S*/)?"
    r"(?:sh|bash|dash|ksh|zsh|eval|source)\b[^\n]*<<"
)

_ReadRemoteScriptFn = Callable[[str], Optional[str]]


def first_gateway_lifecycle_match(text: str) -> Optional[str]:
    """The command-shaped span ``contains_gateway_lifecycle_command`` keys on, for rejection text.

    Covers the raw and shell-tokenized regex passes; None when only the profile-flag, split-label
    launchctl or interpreter-kill pass fired (callers then fall back to a generic message).
    """
    from approval.detection.shell_heredoc import strip_inert_heredoc_bodies

    normalized = _SHELL_LINE_CONTINUATION.sub(" ", strip_inert_heredoc_bodies(text or ""))
    match = _first_match(_GATEWAY_LIFECYCLE_PATTERN, normalized)
    if match:
        return match.group(0)
    for segment in _iter_command_segments(normalized):
        joined = " ".join(segment)
        for candidate in (joined, _ARGV_LIST_PUNCTUATION.sub(" ", joined)):
            match = _first_match(_GATEWAY_LIFECYCLE_PATTERN, candidate)
            if match:
                return match.group(0)
    return None


# Whole-walk work limits. The per-file cap and depth bound above limit one read, not the walk: a
# command can reference arbitrarily many scripts, and the pure-Python shlex pass (quadratic on a
# giant token) once held the GIL for minutes. These caps bound one whole walk and are charged
# BEFORE any text reaches shlex. Exhaustion fails closed (an unscanned script could hide a
# lifecycle command) and is logged at WARNING so an operator can tell it from a real block. Sizes
# sit well above any legitimate wrapper graph; remote reads are a backend roundtrip each, so they
# get a far tighter cap.
# See #78398.
_MAX_LIFECYCLE_SCAN_BYTES = _MAX_REFERENCED_SCRIPT_BYTES  # 1 MiB across the walk
_MAX_LIFECYCLE_SCAN_LINES = 16384
_MAX_LIFECYCLE_SCAN_LINE_BYTES = 64 * 1024
_MAX_LIFECYCLE_SCAN_PATHS = 1024
_MAX_LIFECYCLE_SCAN_REMOTE_READS = 64


class _LifecycleScanBudget:
    """Shared work budget for one complete referenced-script walk. ``refusal`` records why the walk
    failed closed for a reason other than a lifecycle command (budget, size, device, live SQLite,
    cloud placeholder, read time limit) so the caller can tell the model the real reason (#113944)."""

    __slots__ = (
        "accepted_texts",
        "body_levels",
        "bytes_remaining",
        "failed_reads",
        "hit",
        "lines_remaining",
        "local_reads",
        "over",
        "over_walk",
        "paths_remaining",
        "read_texts",
        "refusal",
        "remote_reads_remaining",
        "scanned_bodies",
    )

    def __init__(self, *, local_reads: bool = False) -> None:
        # t_7eff4af6: on the local backend the "remote" callback is an in-process open() of a path
        # the walk already found missing, not a backend roundtrip, so the roundtrip cap does not
        # apply; the unique-path cap (charged first) still bounds those reads. scripts/test-gate
        # names ~71 such paths and was refused at 64 on every direct call.
        self.local_reads = local_reads
        # Read the module constants at construction so tests/operators can lower them at runtime.
        self.bytes_remaining = _MAX_LIFECYCLE_SCAN_BYTES
        self.lines_remaining = _MAX_LIFECYCLE_SCAN_LINES
        self.paths_remaining = _MAX_LIFECYCLE_SCAN_PATHS
        self.remote_reads_remaining = _MAX_LIFECYCLE_SCAN_REMOTE_READS
        # Reads the reader process could not complete in this walk: timed out, crashed, gave no
        # valid result or did not start.
        self.failed_reads = 0
        self.refusal: Optional[str] = None
        # Which token tripped the guard, and where (the FIRST lifecycle hit the walk saw), so the
        # refusal can be diagnosed in one read (card t_4fded0bd: three false positives in one night
        # were only traceable by bisecting the command text).
        self.hit: Optional[str] = None
        # Which text cap the last refused charge_text hit, for the refusal message (t_bb509376).
        self.over: Optional[str] = None
        # True when what ran out is the walk's SHARED byte/line budget, not the per-line cap.
        self.over_walk = False
        self.scanned_bodies: set[str] = set()
        # Text of each path the walk read, for a stronger re-check of the same path (see the walk),
        # and the texts that passed a full charge (only those may be re-scanned).
        self.read_texts: dict[Path, str] = {}
        self.accepted_texts: set[str] = set()
        # (path, heredoc body) -> strongest check level it was scanned at.
        self.body_levels: dict[tuple[Path, str], int] = {}

    def charge_text(self, text: str, *, written_body: bool = False, rescan: bool = False) -> bool:
        """Charge *text* before tokenization; False when it does not fit. A *written_body* is a
        substring of text already charged, so only its first scan is free: one ``tee`` body
        written to many paths is charged again for every further path. A *rescan* is a stronger
        re-check of a file the walk already read: free once if that text passed its own first
        charge, refused if it did not (it never reaches the tokenizer), else charged."""
        if rescan:
            if text not in self.accepted_texts:
                return False
            written_body = True
        if written_body and text not in self.scanned_bodies:
            self.scanned_bodies.add(text)
            return True
        # UTF-8 is >= one byte per code point, so the char count is a free lower bound.
        self.over_walk = True
        if len(text) > self.bytes_remaining:
            self.over = f"{len(text)} chars, over the {self.bytes_remaining} bytes left of the 1 MiB walk cap"
            return False
        encoded = len(text.encode("utf-8", errors="replace"))
        if encoded > self.bytes_remaining:
            self.over = f"{encoded} bytes, over the {self.bytes_remaining} bytes left of the 1 MiB walk cap"
            return False
        lines = text.count("\n") + 1
        if lines > self.lines_remaining:
            self.over = (f"{lines} lines, over the {self.lines_remaining} lines left of the "
                         f"{_MAX_LIFECYCLE_SCAN_LINES}-line walk cap")
            return False
        # One huge token is the quadratic shlex case; bound the longest physical line (chars, a
        # lower bound on bytes — tight enough for a DoS bound without a per-line encode).
        longest = max((len(line) for line in text.split("\n")), default=0)
        if longest > _MAX_LIFECYCLE_SCAN_LINE_BYTES:
            self.over = (f"a {longest}-char line, over the {_MAX_LIFECYCLE_SCAN_LINE_BYTES}-char "
                         "longest-line cap")
            self.over_walk = False
            return False
        self.bytes_remaining -= encoded
        self.lines_remaining -= lines
        if not written_body:
            self.accepted_texts.add(text)
        return True

    def charge_path(self) -> bool:
        """Charge one unique referenced path before any local/remote read."""
        if self.paths_remaining <= 0:
            return False
        self.paths_remaining -= 1
        return True

    def charge_remote_read(self) -> bool:
        """Charge one remote-backend read (a network roundtrip each)."""
        if self.local_reads:
            return True
        if self.remote_reads_remaining <= 0:
            return False
        self.remote_reads_remaining -= 1
        return True


def _capped_read_limit(max_bytes: Optional[int]) -> int:
    """Per-read byte cap: never above the per-file cap, never negative. One definition so local and
    remote reads cannot diverge.

    See #76762, #77703.
    """
    if max_bytes is None:
        return _MAX_REFERENCED_SCRIPT_BYTES
    return min(_MAX_REFERENCED_SCRIPT_BYTES, max(0, int(max_bytes)))


def lifecycle_scan_root_within_budget(text: str) -> bool:
    """Whether *text* may safely enter an optional tokenizer pass (``tools/terminal_tool.py`` gates
    its launchctl pre-scan on this). A FRESH budget, independent of the full guard's walk: the
    pre-scan may pass while the walk later exhausts, still fail-closed — only the friendlier
    launchctl diagnostic is lost. ``False`` is not a verdict: callers must still run the full guard."""
    try:
        return _LifecycleScanBudget().charge_text(text)
    except Exception:
        return False


# t_bb509376: a file a command names is scanned as a script when the guard cannot prove the
# command only READS it; these are the shapes that pass for a read (each one tested).
_TEXT_CAP_WAY_THROUGH = (
    "the guard scans a file the command names as a script unless it can prove the file is only "
    "read. To read it as data: in a python heredoc use only json/re/open/str operations "
    "(`json.load(open(p))`, no sys/os/lambda/other imports), or pass the path as an argument "  # windows-footgun: ok
    "(`python3 - \"$F\" <<'EOF'` and `sys.argv[1]`), or put the script in a .py file and run "
    "`python3 that.py`"
)
# A file the shell itself names (`bash big.sh`, `python3 big.py`) is run, not read: the read-as-data
# shapes above do not apply to it (Prism 8e4887a66a56).
_TEXT_CAP_EXECUTED = (
    "a file the command runs is scanned whole and no line may exceed the longest-line cap: "
    "break that line into shorter ones"
)
# The 1 MiB / 16384-line budget is shared by the command and every file the walk reads, so a
# file can fail it because earlier text used it up: splitting that file does not help.
_TEXT_CAP_EXECUTED_WALK = (
    "the command and every file it runs share one 1 MiB / 16384-line scan budget, and what was "
    "left did not fit this file: run it in a command of its own, or make it smaller"
)
# t_b948c89e: every refusal that names a file too big to scan says how to read a data file.
_DATA_FILE_HINT = (
    "If that file is data, not a script, read it with read_file or execute_code instead of a "
    "terminal command"
)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _printable_path(path: Path) -> str:
    """*path* with control characters replaced, safe for a refusal or a log line."""
    return _CONTROL_CHARS_RE.sub("?", str(path))


def _budget_exhausted(
    budget: _LifecycleScanBudget, what: str, depth: int, source: Optional[Path] = None,
    read_as_data: bool = False,
) -> bool:
    detail = ""
    if what == "text" and budget.over:
        named = f"`{_printable_path(source)}`" if source is not None else "the text"
        detail = f": {named} is {budget.over}"
    logger.warning(
        "lifecycle guard scan budget exhausted (%s at depth %d%s); "
        "failing closed — see _MAX_LIFECYCLE_SCAN_* in cron/lifecycle_guard.py",
        what, depth, detail,
    )
    budget.refusal = f"the scan budget was exhausted ({what} at depth {depth}{detail})"
    if what == "text" and source is not None:
        if read_as_data:
            hint = _TEXT_CAP_WAY_THROUGH
        else:
            hint = _TEXT_CAP_EXECUTED_WALK if budget.over_walk else _TEXT_CAP_EXECUTED
        budget.refusal += f"; {hint}. {_DATA_FILE_HINT}"
    return True


def _refuse_unreadable(budget: _LifecycleScanBudget, path: Path, reason: str) -> bool:
    logger.warning("lifecycle guard cannot scan referenced script %s: %s; failing closed", path, reason)
    budget.refusal = reason
    return True


def _split_logical_lines(text: str) -> list[str]:
    """Split text on newlines that are not inside quotes.

    A newline inside a quoted string (single or double quotes) is data,
    not a command separator. Handles escaped quotes within strings.
    """
    lines = []
    current = []
    in_single = False
    in_double = False
    escape = False

    for ch in text:
        if escape:
            current.append(ch)
            escape = False
            continue
        if ch == "\\":
            escape = True
            current.append(ch)
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            current.append(ch)
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            current.append(ch)
            continue
        if ch == "\n" and not in_single and not in_double:
            lines.append("".join(current))
            current = []
            continue
        current.append(ch)

    if current:
        lines.append("".join(current))
    return lines


def _shlex_tokens(line: str, punctuation_chars: str = ";&|()") -> list[str]:
    """POSIX-tokenize one shell line, honoring quotes and `#` comments; raises ValueError."""
    lexer = shlex.shlex(line, posix=True, punctuation_chars=punctuation_chars)
    lexer.whitespace_split = True
    lexer.commenters = "#"
    return list(lexer)


def _split_segments(tokens: list[str]) -> Iterator[list[str]]:
    """Yield non-empty runs of *tokens* between control-operator tokens."""
    segment: list[str] = []
    for token in tokens:
        if token and set(token) <= _CONTROL_CHARS:
            if segment:
                yield segment
                segment = []
            continue
        segment.append(token)
    if segment:
        yield segment


def _iter_command_segments(command: str) -> Iterator[list[str]]:
    """Yield shell-tokenized command segments, honoring quotes and comments. For what a shell runs, with its
    groups, directories and nested code, use ``lifecycle_shell_walk.shell_commands``.

    A newline inside a quoted token is data, not a command separator.
    First split on logical lines (newlines outside quotes), then tokenize
    each logical line with shlex. If a logical line cannot be tokenized
    (unbalanced quotes), fall back to per-physical-line tokenization for
    that logical line.
    """
    for line in _split_logical_lines(command.replace("\\\n", "")):
        check_time()
        try:
            tokens = _shlex_tokens(line)
        except ValueError:
            for physical_line in line.splitlines():
                check_time()
                try:
                    tokens = _shlex_tokens(physical_line)
                except ValueError:
                    continue
                yield from _split_segments(tokens)
            continue
        yield from _split_segments(tokens)


def _executable_name(token: str) -> str:
    """Return the command name for a tokenized executable token.

    ``Path(token).name`` is right for real paths (``/usr/bin/bash`` →
    ``bash``), but pathlib has no name component for the pure-path tokens
    ``.``, ``..`` and ``/``, so it returns "" for them. The POSIX
    dot-source builtin is spelled ``.``, so keying the sourced-script
    branch on ``Path(token).name`` alone made it unreachable: ``source
    ./helper.sh`` was scanned but its exact synonym ``. ./helper.sh`` was
    not, letting a referenced script carrying a lifecycle command through
    both the cron guard and the in-gateway terminal guard. Fall back to the
    raw token so ``.`` survives.
    """
    return Path(token).name or token


# Prefixes that hand execution straight to their argument tail: the command
# that actually runs sits further right. A guard that reads only the first
# token sees `sudo`/`env`/`nohup` and never inspects what they run, so
# `sudo bash ~/restart.sh` walked past the same walk that stops
# `bash ~/restart.sh`, and `sudo launchctl submit ...` past the
# label-independent submit block (#62891). `_PIPE_TO_INTERPRETER` above
# already reads `sudo ` this way for the pipe case; this generalises that
# reading to the command position.
_TRANSPARENT_COMMAND_PREFIXES = frozenset({
    "sudo", "doas", "env", "nohup", "setsid", "nice", "ionice", "stdbuf",
    "timeout", "exec", "command", "builtin", "eatmydata",
    # Privilege and namespace wrappers. Same shape — options, then the
    # command they hand execution to.
    "pkexec", "su", "runuser", "setpriv", "systemd-run", "nsenter", "unshare",
})

# Options of those wrappers that consume the NEXT token as their value, so a
# value is never mistaken for the wrapped command (`sudo -u deploy bash x.sh`).
_TRANSPARENT_PREFIX_VALUE_OPTIONS = {
    "sudo": {"-u", "-g", "-U", "-C", "-p", "-r", "-t", "-T",
             "--user", "--group", "--prompt"},
    "doas": {"-u", "-C"},
    "env": {"-u", "--unset", "-S", "--split-string", "-C", "--chdir"},
    "nice": {"-n", "--adjustment"},
    "ionice": {"-c", "-n", "-p", "--class", "--classdata"},
    "stdbuf": {"-i", "-o", "-e", "--input", "--output", "--error"},
    "timeout": {"-s", "-k", "--signal", "--kill-after"},
    "pkexec": {"--user"},
    "su": {"-s", "--shell", "-g", "--group", "-G", "--supp-group"},
    "runuser": {"-u", "--user", "-s", "--shell", "-g", "--group",
                "-G", "--supp-group"},
    "setpriv": {"--reuid", "--regid", "--groups", "--inh-caps",
                "--ambient-caps", "--bounding-set", "--selinux-label",
                "--apparmor-profile"},
    "systemd-run": {"-u", "--unit", "-p", "--property", "-E", "--setenv",
                    "--slice", "--description", "--uid", "--gid",
                    "--on-calendar", "--service-type"},
    "nsenter": {"-t", "--target", "-S", "--setuid", "-G", "--setgid",
                "-r", "--root", "-w", "--wd"},
    "unshare": {"--map-user", "--map-group", "--setgroups", "-R", "--root",
                "-w", "--wd"},
}

# Wrappers whose option carries a COMMAND STRING rather than an argv tail.
# The string is shell source and must be re-scanned like `sh -c` — skipping
# it as an opaque option value would hide whatever it runs
# (`env -S 'bash ~/restart.sh'`).
_STRING_COMMAND_OPTIONS = {
    "env": ("-S", "--split-string"),
    "su": ("-c", "--command"),
    "runuser": ("-c", "--command"),
}

# Wrappers whose first non-option operand is a VALUE, not the command
# (`timeout 60 bash x.sh`).
_TRANSPARENT_PREFIX_OPERANDS = {"timeout": 1}

_ENV_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

# Bound the walk: a pathological token run must not spin here.
_MAX_PREFIX_PEELS = 8


def _peel_transparent_prefixes(segment: list[str], index: int) -> int:
    """Return the index of the command a wrapper chain actually executes.

    Returns *index* unchanged when the token there is not a wrapper, and may
    return ``len(segment)`` when a wrapper has no operand — callers must
    bounds-check before indexing.
    """
    for _ in range(_MAX_PREFIX_PEELS):
        if index >= len(segment):
            return index
        name = _executable_name(segment[index])
        if name not in _TRANSPARENT_COMMAND_PREFIXES:
            return index
        value_options = _TRANSPARENT_PREFIX_VALUE_OPTIONS.get(name, frozenset())
        index += 1
        while index < len(segment):
            token = segment[index]
            if token == "--":
                # POSIX end-of-options: the command starts at the next token.
                index += 1
                break
            if token in value_options:
                index += 2
                continue
            if token.startswith("-") or _ENV_ASSIGNMENT.match(token):
                index += 1
                continue
            break
        for _ in range(_TRANSPARENT_PREFIX_OPERANDS.get(name, 0)):
            if index < len(segment) and not segment[index].startswith("-"):
                index += 1
    return index


def _command_token_index(segment: list[str]) -> Optional[int]:
    """Return the executable token index after simple env assignments."""
    for index, token in enumerate(segment):
        if _ENV_ASSIGNMENT.match(token):
            continue
        return index
    return None


def _executed_command_index(segment: list[str]) -> Optional[int]:
    """Index of the command a segment actually executes (env assignments and wrappers peeled)."""
    index = _command_token_index(segment)
    if index is None:
        return None
    index = _peel_transparent_prefixes(segment, index)
    return index if index < len(segment) else None


def contains_launchctl_submit_command(command: str, cwd: "Optional[str] | Dirs" = None) -> bool:
    """Detect an executed ``launchctl submit``/``bootstrap``, not quoted text.

    Label-independent by design: the label of a submitted/bootstrapped job is
    chosen by whoever writes it, so a neutral name (``ai.hermes.svc-reload-tmp``)
    defeats any label-anchored regex (#62891, second reproduction). Both verbs
    register a NEW persistent launchd job (``submit`` jobs get KeepAlive
    semantics; ``bootstrap`` loads an arbitrary plist), which is never safe to
    do from inside the gateway process.
    """
    return next(refused_launchctl_arguments(command, cwd=cwd), None) is not None


LAUNCHCTL_CALL_HIT = " as an executed launchctl call"  # follows the quoted call in a scan's hit


def refused_launchctl_arguments(
    command: str, kind: "TextKind" = "shell", cwd: "Optional[str] | Dirs" = None,
) -> Iterator[list[str]]:
    """The arguments (verb first) of each launchctl call ``contains_launchctl_submit_command`` refuses. A relative
    plist is looked up where the command can run, from *cwd* on, never in this process's own directory."""
    from cron.lifecycle_shell_walk import shell_commands

    for segment, dirs, _in_payload in shell_commands(command, cwd, kind):
        index = _executed_command_index(segment)
        if index is None or _executable_name(segment[index]) != "launchctl":
            continue
        arguments = segment[index + 1 :]
        if not arguments or arguments[0].lower() not in {"submit", "bootstrap"}:
            continue
        if arguments[0].lower() == "bootstrap" and (
            _bootstrap_targets_sibling_plist(arguments[1:])
            or _bootstrap_targets_readable_non_gateway_plist(arguments[1:], dirs)
        ):
            # `launchctl bootstrap gui/<uid> <sibling>.plist` loads a DIFFERENT gateway's job. It
            # cannot restart-loop this process, and it is exactly how a break-glass profile brings a
            # wedged sibling back up. The second predicate covers the much more common case:
            # bootstrapping a plist that is ALREADY on disk and is not a gateway job at all
            # (reloading a fleet daemon after editing it). `submit` stays blocked unconditionally
            # (its label is attacker-chosen, so the text proves nothing about the job it creates).
            continue
        yield arguments


def _bootstrap_targets_sibling_plist(arguments: list[str]) -> bool:
    """True when every plist argument names a SIBLING gateway service.

    Deliberately strict: the arguments must contain at least one ``.plist``
    path, every such path's basename must be a full gateway label that is not
    ours, and no argument may carry an unexpanded shell value.
    """
    self_names = _self_gateway_service_names()
    if not self_names:
        return False
    plists = [argument for argument in arguments if argument.lower().endswith(".plist")]
    if not plists:
        return False
    for argument in arguments:
        if _UNEXPANDED_SHELL_VALUE_RE.search(argument):
            return False
    for plist in plists:
        name = _normalize_service_name(Path(plist).name)
        if not _LAUNCHD_GATEWAY_LABEL_RE.fullmatch(name):
            return False
        if name in self_names:
            return False
    return True


# A launchd plist is a small configuration file; the real ones on this fleet
# are well under 8 KiB. Bound the read so a hostile/oversized file can never
# be streamed into the guard, mirroring `_MAX_REFERENCED_SCRIPT_BYTES`.
_MAX_PLIST_BYTES = 256 * 1024

# Tokens that mean "this job IS a hermes gateway" when they appear in a
# plist's Program / ProgramArguments. The label check alone is not enough: a
# plist can carry a neutral Label (`ai.hermes.svc-reload-tmp`) while its argv
# runs `python -m hermes_cli.main gateway run`, which is the #62891 laundering
# shape with a file instead of a `submit` line.
_PLIST_GATEWAY_ARGV_MARKERS = ("hermes_cli.main", "hermes-gateway", "hermes_gateway")

# `_plist_argv_runs_gateway_lifecycle` scans a plist's argv with the same
# scanner that resolves `launchctl bootstrap <plist>` — so a plist whose argv
# bootstraps another plist re-enters it. Bound the nesting per thread (the
# guard runs on the gateway's request threads) and fail CLOSED at the bound.
_MAX_PLIST_ARGV_SCAN_DEPTH = 2
_PLIST_ARGV_SCAN_STATE = threading.local()


def _plist_program_tokens(payload: dict) -> list[str]:
    """Flatten a plist's Program / ProgramArguments into scannable strings."""
    tokens: list[str] = []
    program = payload.get("Program")
    if isinstance(program, str):
        tokens.append(program)
    arguments = payload.get("ProgramArguments")
    if isinstance(arguments, (list, tuple)):
        tokens.extend(item for item in arguments if isinstance(item, str))
    return tokens


def _plist_argv_runs_gateway_lifecycle(payload: dict) -> bool:
    """True when loading this plist would EXECUTE a gateway-lifecycle command.

    ``_plist_declares_gateway_job`` asks whether the plist *is* a gateway job.
    That is not the question the guard exists to answer: a plist with a wholly
    neutral ``Label`` and a non-entrypoint argv can still run

        /bin/sh -c 'launchctl kickstart -k system/ai.hermes.gateway-daedalus'

    — the #62891 laundering shape with a file instead of a ``submit`` line, and
    it needs no root (``launchctl bootstrap gui/<uid> $TMPDIR/x.plist``). Run
    the flattened argv through the lifecycle scanner that already handles both
    inline commands and commands hidden in a referenced script.

    Each token is scanned on its own (a ``sh -c <payload>`` string is its own
    command text, and a bare script path is a referenced script) AND joined (a
    lifecycle command spelled across separate argv words). ``or`` of the two:
    every extra match is a REFUSAL, which is the safe direction.
    """
    tokens = _plist_program_tokens(payload)
    if not tokens:
        return False
    depth = getattr(_PLIST_ARGV_SCAN_STATE, "depth", 0)
    if depth >= _MAX_PLIST_ARGV_SCAN_DEPTH:
        # A plist whose argv bootstraps another plist re-enters this scan.
        # Two plists can reference each other, so bound it and fail CLOSED:
        # a plist that bootstraps a plist is not the routine maintenance
        # shape this allow-path exists for.
        return True
    _PLIST_ARGV_SCAN_STATE.depth = depth + 1
    try:
        if any(
            contains_gateway_lifecycle_command_or_referenced_script(token)
            for token in tokens
        ):
            return True
        return contains_gateway_lifecycle_command_or_referenced_script(" ".join(tokens))
    finally:
        _PLIST_ARGV_SCAN_STATE.depth = depth


def _plist_declares_gateway_job(payload: dict) -> bool:
    """True when *payload* describes, or drives, a hermes GATEWAY job.

    Three independent tells, any one is enough:

    * ``Label`` is a full hermes gateway label; or
    * ``Program``/``ProgramArguments`` reference a hermes gateway entrypoint
      (``hermes_cli.main ... gateway``, a ``hermes-gateway`` launcher, ...); or
    * that same argv EXECUTES a gateway-lifecycle command, inline or via a
      referenced script (see ``_plist_argv_runs_gateway_lifecycle``).
    """
    label = payload.get("Label")
    if not isinstance(label, str) or not label.strip():
        # No Label at all: launchd would reject it, and we cannot reason
        # about what it registers. Treat as gateway-ish (fail closed).
        return True
    if _LAUNCHD_GATEWAY_LABEL_RE.fullmatch(_normalize_service_name(label)):
        return True
    tokens = [token.lower() for token in _plist_program_tokens(payload)]
    if any(marker in token for token in tokens for marker in _PLIST_GATEWAY_ARGV_MARKERS):
        return True
    # `... -m hermes_cli.main gateway run` spelled across separate argv words.
    if "gateway" in tokens and any("hermes" in token for token in tokens):
        return True
    return _plist_argv_runs_gateway_lifecycle(payload)


def _read_plist_label_payload(path: Path) -> Optional[dict]:
    """Bounded, regular-file-only plist read. ``None`` means "cannot read".

    Fails closed on every ambiguity the caller must not paper over: cloud
    placeholders (an evicted FileProvider read can hang the guard, #88052),
    non-regular files, directories, oversized files, and anything ``plistlib``
    cannot parse into a mapping.
    """
    import plistlib

    if _is_cloud_placeholder_path(path):
        return None
    if _is_cloud_placeholder_path(_resolve_lenient(path)):
        return None
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(path, flags)
    except (OSError, ValueError):
        return None
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            # Directories (`launchctl bootstrap <domain> <dir>` loads EVERY
            # plist inside), FIFOs, devices: nothing we can read once and
            # reason about.
            return None
        if metadata.st_size > _MAX_PLIST_BYTES:
            return None
        data = b""
        while len(data) <= _MAX_PLIST_BYTES:
            chunk = os.read(descriptor, _MAX_PLIST_BYTES + 1 - len(data))
            if not chunk:
                break
            data += chunk
    except OSError:
        return None
    finally:
        os.close(descriptor)
    if len(data) > _MAX_PLIST_BYTES:
        return None
    try:
        payload = plistlib.loads(data)
    except Exception:
        # Malformed / not a plist at all. plistlib raises several unrelated
        # exception types depending on format; none of them mean "safe".
        return None
    return payload if isinstance(payload, dict) else None


def _bootstrap_targets_readable_non_gateway_plist(arguments: list[str], dirs: "Dirs") -> bool:
    """True when every plist argument is an EXISTING, non-gateway plist.

    ``submit`` and ``bootstrap`` are otherwise handled label-independently
    because a NEW job's label is chosen by whoever writes the command
    (#62891). That reasoning holds for ``submit`` (pure text) and for
    bootstrapping a path that does not exist yet — but NOT for a plist already
    on disk: launchd reads ``Label`` out of that file, so the label is a
    readable fact, not an attacker's claim. Refusing those blocked routine
    fleet maintenance (reloading ``ai.hermes.fleetreview-router`` after a
    ``plutil -replace`` edit) and pushed operators onto the deprecated,
    label-gated ``launchctl load -w``.

    Deliberately strict — every condition must hold:

    1. at least one argument looks like a plist path;
    2. no argument carries an unexpanded shell value (the path we read would
       not be the path launchd loads);
    3. every plist argument resolves to a readable regular file within the
       size bound, in at least one of *dirs* and in each that has that file; and
    4. none of those files declares a hermes gateway job (by ``Label`` or by
       entrypoint).
    """
    plists = [argument for argument in arguments if argument.lower().endswith(".plist")]
    if not plists:
        return False
    for argument in arguments:
        if _UNEXPANDED_SHELL_VALUE_RE.search(argument):
            return False
    for plist in plists:
        candidates = plist_candidates(plist, dirs)
        if not candidates:
            return False
        for candidate in candidates:
            payload = _read_plist_label_payload(candidate)
            if payload is None or _plist_declares_gateway_job(payload):
                return False
    return True


def plist_candidates(plist: str, dirs: "Dirs") -> list[Path]:
    """The files *plist* can name for a command that may run in *dirs*: none when it is on disk in none of them, or
    when one of them is not known."""
    path = _expand_candidate_path(plist)
    if path is None or path.is_absolute():
        return [path] if path else []
    if None in dirs:
        return []
    return [Path(directory) / path for directory in dirs if directory and os.path.lexists(Path(directory) / path)]


def _mask_data_sink_arguments(text: str) -> str:
    """Replace data-sink executables' arguments with a neutral placeholder.

    The lifecycle regex is command-shaped, but it cannot tell an EXECUTED
    ``systemctl restart hermes-gateway`` from the same characters appearing
    as *data* — a grep/rg pattern, a journalctl filter, a SQL string literal
    passed to sqlite3/psql. Those diagnostics commands were being rejected
    (false positives blocking legitimate cron prompts), e.g.::

        grep -c 'systemctl restart hermes-gateway' /var/log/syslog
        sqlite3 db "SELECT msg FROM log WHERE msg LIKE '%systemctl restart hermes-gateway%'"

    This masker shell-tokenizes each line and, for command segments whose
    executable is a known data sink (``_DATA_SINK_EXECUTABLES``), replaces
    every argument with ``arg``. The caller then re-runs the lifecycle regex
    on the masked text: a match that survives masking sits OUTSIDE any data
    argument and is a real command.

    Strictly fail-closed: masking is skipped (leaving the original,
    regex-matching text in place) whenever the line pipes into a shell or
    interpreter, any argument carries an execution-capable marker
    (substitution, sqlite3 ``.``-commands, psql ``\\!``), or the line cannot
    be tokenized at all. Masking can therefore only ever ALLOW a command the
    plain regex would have blocked — never block one it would have allowed —
    so it runs solely as a second-pass exemption check.
    """
    if _feeds_executor(text):
        return text
    lines_out: list[str] = []
    changed = False
    for line in text.splitlines() or [text]:
        if _PIPE_TO_INTERPRETER.search(line):
            lines_out.append(line)
            continue
        try:
            lexer = shlex.shlex(line, posix=True, punctuation_chars=";&|()")
            lexer.whitespace_split = True
            lexer.commenters = "#"
            tokens = list(lexer)
        except ValueError:
            lines_out.append(line)
            continue

        segments: list[list[str]] = []
        current: list[str] = []
        for token in tokens:
            if token and set(token) <= _CONTROL_CHARS:
                segments.append(current)
                segments.append([token])
                current = []
                continue
            current.append(token)
        segments.append(current)

        rebuilt: list[str] = []
        for segment in segments:
            if not segment:
                continue
            index = _command_token_index(segment)
            if index is not None and Path(segment[index]).name in _DATA_SINK_EXECUTABLES:
                arguments = segment[index + 1 :]
                if not any(
                    _DOT_COMMAND_ARGUMENT.match(argument)
                    or any(marker in argument for marker in _UNSAFE_DATA_ARG_MARKERS)
                    for argument in arguments
                ):
                    changed = True
                    rebuilt.extend(segment[: index + 1])
                    rebuilt.extend("arg" for _ in arguments)
                    continue
            rebuilt.extend(segment)
        lines_out.append(" ".join(rebuilt))
    if not changed:
        return text
    return "\n".join(lines_out)


# Commands that RE-PARSE a quoted argument as shell/program source. A quoted
# multi-word argument to anything else reaches the program as ONE argv element
# (`hermes kanban create --body "launchctl bootout …"` hands the kanban CLI a
# string; nothing executes it), so the lifecycle words inside it are data.
# Over-inclusive on purpose: an unknown re-parser here is a bypass, an extra
# entry only keeps a quoted argument visible to the raw regex.
_ARGUMENT_REPARSERS = frozenset({
    "sh", "bash", "dash", "ksh", "zsh", "fish", "eval", "exec", "xargs", "parallel",
    "ssh", "autossh", "su", "runuser", "python", "python2", "python3", "pythonw",
    "perl", "ruby", "node", "deno", "bun", "php", "osascript", "awk", "gawk", "mawk",
    "nawk", "sed", "tmux", "screen", "expect", "script", "at", "batch", "watch", "entr",
    "find", "fd", "make", "cmd", "cmd.exe", "powershell", "pwsh",
    # editors run a quoted `+!cmd` / `-c cmd` argument (vim '+!<stop>' +qa!)
    "vim", "vi", "nvim", "ex", "view", "vimdiff", "emacs",
})
_REPARSER_NAME_RE = re.compile(r"^(?:python|pythonw|perl|ruby|node|php)[\d.]*(?:\.exe)?$", re.IGNORECASE)
# Wrappers that only re-parse with a specific option: `env -S "…"`, `sudo -i|-s "…"`.
_REPARSER_OPTION_TOKENS = frozenset({"-S", "--split-string", "-i", "-s", "--login", "--shell"})
_ARG_SEGMENT_SEPARATORS = frozenset(";&|\n(`")
# A line whose quoted data can reach an executor another way: piped into a
# shell/re-parser, process substitution, here-string. No masking on such a line.
_LINE_FEEDS_EXECUTOR_RE = re.compile(
    r"\|&?\s*(?:sudo\s+)?(?:/\S*/)?(?:sh|bash|dash|ksh|zsh|fish|xargs|parallel|eval|source|awk|gawk|mawk|nawk|"
    r"perl|python\d*|ruby|node|osascript|tee)\b|[<>]\(|<<<"
)


def _unquoted_view(text: str) -> str:
    """*text* with the inside of every quoted span and every comment blanked (same length, quotes
    kept). A comment is not shell text: its apostrophe (`# it's`) must not open a quote over the
    commands after it (Prism 707a77ad on #1954)."""
    out: list[str] = []
    q = None
    i = 0
    while i < len(text):
        c = text[i]
        if not q and c == "#" and (i == 0 or text[i - 1] in " \t\n;&|()"):
            end = text.find("\n", i)
            end = len(text) if end == -1 else end
            out.append(" " * (end - i))
            i = end
            continue
        if q:
            if c == q:
                q = None
                out.append(c)
            elif c == "\\" and q == '"' and i + 1 < len(text):
                out.append("  ")
                i += 1
            else:
                out.append(" ")
        elif c in _OPENING_QUOTES:
            q = c
            out.append(c)
        elif c == "\\" and i + 1 < len(text):
            out.append("  ")
            i += 1
        else:
            out.append(c)
        i += 1
    return "".join(out)


# A redirection or `tee` in the command: a quoted value may be written to a file that a later
# segment executes (`printf '<stop>' > x.sh; bash x.sh`), and `printf -v NAME` / `read` store it in
# a variable a later `$NAME` runs. The masker cannot follow either, so it does not apply at all.
# `>`, `>>`, `1>`, `&>`, `>|` are all file writes; `>&2` / `2>&1` / `> /dev/null` are not.
_WRITES_OR_STORES_RE = re.compile(
    r"(?<![<])(?:(?<![&\d])|(?<=\s[1&])|(?<=^[1&]))>(?![(&])\|?(?!\s*/dev/null\b)|\btee\b|"
    r"\bprintf\s+(?:-\S+\s+)*-v|\bread\s"   # `-v NAME` and attached `-vNAME` (Prism ee373214)
)
# Command words that only READ or LINT what they are given: a write followed by one of these is
# not a write-then-run. Anything else at command position after a write (a shell, `source`, an
# interpreter, a path, a bare name found through PATH) may execute the bytes just written.
_INERT_AFTER_WRITE = frozenset({
    "cat", "head", "tail", "less", "more", "grep", "egrep", "fgrep", "rg", "wc", "diff", "cmp",
    "ls", "stat", "file", "echo", "printf", "shellcheck", "chmod", "chown", "touch", "cp", "mv",
    "rm", "md5", "md5sum", "shasum", "sha256sum", "base64", "xxd", "od", "hexdump", "strings",
    "sort", "uniq", "cut", "tr", "column", "nl", "true", "false", ":", "test", "[", "sleep", "cd",
    "mkdir", "ln", "git", "sed", "awk", "jq", "tee",
})


def _drop_heredoc_bodies(text: str) -> str:
    """*text* without heredoc body lines (every heredoc, inert or not): for the segment scan only.
    Only a `<<` the lexer reads as an opener counts: `(( n = 1 << x ))` is a shift, and taking it
    as an opener dropped every later line, a write-then-run included (Prism c1ca725b on #1954)."""
    openers = _heredoc_openers(text) if "<<" in text else {}
    out: list[str] = []
    pending: list[str] = []
    line_start = 0
    for line in text.split("\n"):
        start, line_start = line_start, line_start + len(line) + 1
        if pending:
            if line.strip() == pending[0]:
                pending.pop(0)
            continue
        out.append(line)
        for raw in _HEREDOC_OPEN_RE.finditer(line):
            if start + raw.start() in openers:
                pending.append(_heredoc_delimiter(raw))
    return "\n".join(out)


# Stage heads that execute what is piped (or heredoc'd) into them. Wrappers (`env`, `sudo -u x`,
# `nohup`, `timeout 5`, `exec`, `command`) are peeled first, so `| env bash` is `| bash`
# (Prism 7bdfbaaa on #1917, t_9c269c34: the three pipe regexes only knew `| [sudo ]<shell>`).
_STAGE_EXECUTORS = frozenset({"source", "."})

# ONE shell lexer behind every pipe / group / compound / heredoc-receiver rule. Four review rounds
# on agent#1954 each found a shape a hand-rolled text splitter lost: `2>&1` read as a control `&`,
# `fi` as an ARGUMENT closing an `if`, an apostrophe in a comment opening a quote, `# }` closing a
# group (Apollo r3, t_9c269c34). Tokens: ("word", value with quotes removed), ("op", control
# operator or "\n"), ("redir", redirection operator with its fd prefix; its target is the next
# word). Comments are dropped; heredoc bodies are skipped at the newline ending their opener.
_LEX_CONTROL_OPS = (";;&", "&&", "||", "|&", ";;", ";&", ";", "&", "|", "(", ")")
_LEX_REDIRECT_OPS = ("&>>", "<<<", "<<-", "<<", "<>", "<&", ">>", ">&", ">|", "&>", "<", ">")
_LEX_WORD_BREAK = frozenset(" \t\r\n;&|()<>")
_LEX_FD_PREFIX_RE = re.compile(r"\d+(?=[<>])")
_LEX_CASE_ARM_OPS = frozenset({";;", ";&", ";;&"})
_LEX_COMPOUND_OPENERS = frozenset({"if", "while", "until", "for", "select", "case", "{"})
_LEX_COMPOUND_CLOSERS = frozenset({"fi", "done", "esac", "}"})
_LEX_LEAD_WORDS = frozenset({"then", "do", "else", "elif", "!", "time"})


def _skip_balanced(text: str, i: int, opener: str = "(", closer: str = ")") -> int:
    """Index just past the *closer* matching the *opener* at *text*[i], quotes respected;
    len(text) if none."""
    check_time()  # nested openers each read to the end again
    if opener == "(":
        return min(_substitution_end(text, i + 1) + 1, len(text))
    depth, quote = 0, None
    while i < len(text):
        c = text[i]
        if quote:
            if c == quote:
                quote = None
            elif c == "\\" and quote == '"':
                i += 1
        elif c in _OPENING_QUOTES:
            quote = c
        elif c == "\\":
            i += 1
        elif c == opener:
            depth += 1
        elif c == closer:
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return len(text)


def _lex_word(text: str, i: int) -> tuple[str, int]:
    """The shell word starting at *text*[i] with its quoting removed, and the index after it."""
    n, buf = len(text), []
    while i < n and text[i] not in _LEX_WORD_BREAK:
        c = text[i]
        if c == "\\":
            if i + 1 < n and text[i + 1] != "\n":
                buf.append(text[i + 1])
            i += 2
        elif c == "'":
            end = text.find("'", i + 1)
            end = n if end == -1 else end
            buf.append(text[i + 1:end])
            i = end + 1
        elif text.startswith("$'", i):   # here a backslash can quote the closing quote
            end = _span_end(text, i + 1, "'")
            buf.append(text[i + 2:end - 1])
            i = end
        elif c == '"':
            i += 1
            while i < n and text[i] != '"':
                if text[i] == "\\" and i + 1 < n:
                    buf.append(text[i + 1])
                    i += 2
                elif text.startswith("$(", i):
                    end = _skip_balanced(text, i + 1)
                    buf.append(text[i:end])
                    i = end
                elif text[i] == "`" and (end := _span_end(text, i, "`")) <= n and text[end - 1] == "`" and end > i + 1:
                    buf.append(text[i:end])
                    i = end
                else:
                    buf.append(text[i])
                    i += 1
            i += 1
        elif text.startswith("$(", i):
            end = _skip_balanced(text, i + 1)
            buf.append(text[i:end])
            i = end
        elif text.startswith("$[", i):   # legacy arithmetic: `$[1<<2]` is a shift, not a heredoc
            end = _skip_balanced(text, i + 1, "[", "]")
            buf.append(text[i:end])
            i = end
        elif c == "`":
            end = _span_end(text, i, "`")
            buf.append(text[i:end])
            i = end
        else:
            buf.append(c)
            i += 1
    return "".join(buf), i


def _arithmetic_command_end(text: str, i: int) -> Optional[int]:
    """Index just past the `))` when *text*[i] opens an arithmetic command `(( … ))`, else None.
    Bash's own rule: after `((`, the `)` that balances the second `(` must be followed at once by
    `)`; `((cat <<EOF) )` and `((a)+(b))` are nested subshells, not arithmetic."""
    if not text.startswith("((", i):
        return None
    end = _skip_balanced(text, i + 1)
    return end + 1 if text.startswith(")", end) else None


def _lex_shell(
    text: str, heredocs: Optional[list[tuple[int, int]]] = None, raw: Optional[dict[int, str]] = None,
) -> list[tuple[str, str]]:
    """*text* as shell tokens (see `_LEX_CONTROL_OPS`). When *heredocs* is given, every REAL
    heredoc opener is appended to it as (offset of its `<<`, index of its redir token): a `<<`
    inside quotes, a comment, a heredoc body or arithmetic is not one (Prism 91a25b0a, c1ca725b).
    *raw* gets the text behind a token, by its index: a word as written, a `<<`'s heredoc body."""
    tokens: list[tuple[str, str]] = []
    raw = {} if raw is None else raw
    pending: list[tuple[str, bool, int]] = []   # heredoc (delimiter, strip tabs, index of its `<<`) awaiting a body
    heredoc_op: Optional[str] = None
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c in " \t\r":
            i += 1
        elif c == "\\" and text.startswith("\n", i + 1):
            i += 2
        elif c == "#":
            end = text.find("\n", i)
            i = n if end == -1 else end
        elif c == "\n":
            tokens.append(("op", "\n"))
            i += 1
            for delimiter, strip_tabs, opener in pending:
                body = i
                while i < n:
                    end, start = text.find("\n", i), i
                    line = text[i:] if end == -1 else text[i:end]
                    i = n if end == -1 else end + 1
                    if (line.lstrip("\t") if strip_tabs else line).strip() == delimiter:
                        raw[opener] = text[body:start]
                        break
                else:
                    raw[opener] = text[body:]
            pending.clear()
        elif text.startswith(("<(", ">("), i):
            end = _skip_balanced(text, i + 1)
            raw[len(tokens)] = text[i:end]
            tokens.append(("word", text[i:end]))
            i = end
        elif text.startswith("((", i) and (arith_end := _arithmetic_command_end(text, i)) is not None:
            # `(( y = 1 << 2 ))` is arithmetic, one word: its `<<` is a shift, not a heredoc
            # opener that would swallow every later line (Prism 91a25b0a on #1954).
            raw[len(tokens)] = text[i:arith_end]
            tokens.append(("word", text[i:arith_end]))
            i = arith_end
        else:
            fd = _LEX_FD_PREFIX_RE.match(text, i)
            at = fd.end() if fd else i
            redirect = next((o for o in _LEX_REDIRECT_OPS if text.startswith(o, at)), None)
            control = None if redirect else next((o for o in _LEX_CONTROL_OPS if text.startswith(o, i)), None)
            if redirect is not None:
                heredoc_op = redirect if redirect in ("<<", "<<-") else None
                if heredoc_op is not None and heredocs is not None:
                    heredocs.append((at, len(tokens)))
                tokens.append(("redir", text[i:at] + redirect))
                i = at + len(redirect)
            elif control is not None:
                tokens.append(("op", control))
                i += len(control)
            else:
                start = i
                word, i = _lex_word(text, i)
                raw[len(tokens)] = text[start:i]
                if heredoc_op is not None:
                    pending.append((word, heredoc_op == "<<-", len(tokens) - 1))
                    heredoc_op = None
                tokens.append(("word", word))
    return tokens


def _function_definition_body(tokens: list[tuple[str, str]], i: int) -> Optional[int]:
    """Index of the body when *tokens*[i] (at command position) starts a function definition:
    `name()`, `function name`, `function name()`; None otherwise."""
    if tokens[i][0] != "word":
        return None
    if tokens[i][1] == "function" and i + 1 < len(tokens) and tokens[i + 1][0] == "word":
        j = i + 2
        if tokens[j:j + 2] == [("op", "("), ("op", ")")]:
            j += 2
    elif tokens[i + 1:i + 3] == [("op", "("), ("op", ")")]:
        j = i + 3
    else:
        return None
    while j < len(tokens) and tokens[j] == ("op", "\n"):
        j += 1
    return j


def _shell_functions(tokens: list[tuple[str, str]]) -> dict[str, list[list[str]]]:
    """Every function defined anywhere in *tokens*: name -> the simple commands of its body. Two
    definitions of one name are merged; the guard cannot tell which one a call reaches."""
    functions: dict[str, list[list[str]]] = {}
    for k, (kind, value) in enumerate(tokens):
        at_command = k == 0 or tokens[k - 1][0] == "op" or tokens[k - 1][1] in _LEX_LEAD_WORDS
        body = _function_definition_body(tokens, k) if at_command else None
        if body is not None:
            name = tokens[k + 1][1] if value == "function" else value
            functions.setdefault(name, []).extend(_element_span(tokens, body)[0])
    return functions


def _element_commands(tokens: list[tuple[str, str]], start: int) -> list[list[str]]:
    return _element_span(tokens, start)[0]


def _element_span(tokens: list[tuple[str, str]], start: int) -> tuple[list[list[str]], int]:
    """Every simple command (words, redirections dropped) of the pipeline element that starts at
    *tokens*[start], and the index of the token that ends it (the unconsumed control operator, or
    len(tokens)). An element is one simple command, or a whole `( … )`, `{ …; }`, if / while /
    until / for / select / case compound with every command in its body, trailing redirections
    included (Prism 7f7a1d3f, b74a2fa3). Reserved words count only at command position, so
    `| if true; then echo fi; bash; fi` keeps `bash` inside the `if` (Prism 3a48713a on #1954). A
    function definition's body is walked as part of the element: `| { f() { bash; }; f; }` runs
    the pipe through bash (Prism e7cf8c08 on #1954)."""
    check_time()  # called once per pipe and function, and each can read to the end
    commands: list[list[str]] = []
    words: list[str] = []
    stack: list[str] = []
    command_position, header, pattern, closed = True, False, False, False
    i = start
    while i < len(tokens):
        kind, value = tokens[i]
        if closed and kind != "redir":   # a closed compound takes only trailing redirections
            return commands, i
        i += 1
        if pattern:   # a case arm's pattern list, up to its `)`; `esac` closes the case
            if kind == "op" and value == ")":
                pattern, command_position = False, True
            elif kind == "word" and value == "esac":
                pattern = False
                stack.pop()
                closed = not stack
                command_position = False
            continue
        if kind == "redir":
            i += 1   # skip its target word
            continue
        if kind == "op":
            if words:
                commands.append(words)
                words = []
            if value == "(":
                stack.append("(")
            elif value == ")":
                if not stack or stack[-1] != "(":
                    return commands, i - 1
                stack.pop()
                closed = not stack
                command_position = False
                continue
            elif value in _LEX_CASE_ARM_OPS:
                pattern = bool(stack) and stack[-1] == "case"
            elif not stack:
                return commands, i - 1
            header, command_position = False, True
            continue
        if header:   # `for x in a b`, `case x in`: the words are not commands
            if value == "in" and stack[-1] == "case":
                header, pattern = False, True
            continue
        if command_position:
            body = _function_definition_body(tokens, i - 1)
            if body is not None:
                i = body   # the body (a compound) follows, at command position
                continue
            if value in _LEX_COMPOUND_OPENERS:
                stack.append(value)
                header = value in ("for", "select", "case")
                continue
            if value in _LEX_COMPOUND_CLOSERS:
                if stack:
                    stack.pop()
                closed = not stack
                command_position = False
                continue
            if value in _LEX_LEAD_WORDS:
                continue
        words.append(value)
        command_position = False
    if words:
        commands.append(words)
    return commands, i


def _commands_execute(commands: list[list[str]], functions: dict[str, list[list[str]]]) -> bool:
    """Some command in *commands* runs its stdin: directly, or as a call to a function defined in
    the same text whose body does (`f() { bash; }; echo … | f`, Prism e7cf8c08 on #1954)."""
    pending, seen = list(commands), set()
    while pending:
        words = pending.pop()
        if _words_execute(words):
            return True
        index = _command_token_index(words)
        name = words[index] if index is not None else None
        if name in functions and name not in seen:
            seen.add(name)
            pending.extend(functions[name])
    return False


def _words_execute(words: list[str]) -> bool:
    """The simple command *words* runs its stdin (a shell, an interpreter, `source`, `xargs`)."""
    index = _command_token_index(words)
    if index is None:
        return False
    index = _peel_transparent_prefixes(words, index)
    if index >= len(words):
        return _executable_name(words[-1]) in _TRANSPARENT_COMMAND_PREFIXES  # `| sudo` alone
    name = _executable_name(words[index]).lower()
    return bool(name in _ARGUMENT_REPARSERS or name in _STAGE_EXECUTORS or _REPARSER_NAME_RE.match(name))


def _feeds_executor(text: str) -> bool:
    """Some pipe in *text* hands its stream to an executor: a bare stage, a stage behind
    redirections (`| 2>&1 bash`, Prism 974f0b3f), or any command inside a grouped or compound
    stage. A pipe continues across newlines and comments (Prism 31197de5, 707a77ad)."""
    tokens = _lex_shell(text)
    functions = _shell_functions(tokens)
    for k, (kind, value) in enumerate(tokens):
        if kind != "op" or value not in ("|", "|&"):
            continue
        j = k + 1
        while j < len(tokens) and tokens[j] == ("op", "\n"):
            j += 1
        if _commands_execute(_element_commands(tokens, j), functions):
            return True
    return False


def _ends_in_pipe(line: str) -> bool:
    tokens = _lex_shell(line)
    return bool(tokens) and tokens[-1][0] == "op" and tokens[-1][1] in ("|", "|&")


def _heredoc_receiver_executes(tokens: list[tuple[str, str]], redir: int) -> bool:
    """The command receiving the heredoc whose `<<` is *tokens*[redir] is a SHELL-like executor
    (`env bash <<EOF`, `sudo -u x sh <<EOF`, `bash 2>&1 <<EOF`, `<<EOF bash`). A Python body is
    not shell text: it is scanned by the AST path in `_contains_unsafe_gateway_action`, so python
    receivers are left to it."""
    # The receiver is the WHOLE element owning the `<<`, words AFTER the redirection included:
    # `<<'EOF' bash` runs bash (Prism 22612976 P0 on #1954), and `(bash; :) <<EOF` feeds the group,
    # whose first command reads the body (Prism af4c69a0), not just the `:` after the `;`.
    start, commands = 0, []
    while start < len(tokens):
        commands, end = _element_span(tokens, start)
        if end > redir or end >= len(tokens):
            break
        start, commands = end + 1, []
    if len(commands) == 1:
        index = _executed_command_index(commands[0])
        if index is not None and re.match(r"^pythonw?[\d.]*$", _executable_name(commands[0][index]).lower()):
            return False
    return _commands_execute(commands, _shell_functions(tokens))


def _pipes_into_unknown_program(text: str) -> bool:
    """Some pipe in *text* feeds a program that may run its input although its name looks inert: a
    path outside the system directories (`| ./grep` is whatever that file is) or a filter given a
    command to run (`sort --compress-program=sh`, `rg --pre CMD`)."""
    tokens = _lex_shell(text)
    for k, token in enumerate(tokens):
        if token not in (("op", "|"), ("op", "|&")):
            continue
        for words in _element_commands(tokens, k + 1):
            index = _executed_command_index(words)
            if index is None:
                continue
            if "/" in words[index] and not re.match(r"/(?:usr/(?:local/)?|opt/homebrew/)?s?bin/[^/]+$", words[index]):
                return True
            if any(re.match(r"--(?:compress-prog|pre(?:=|$))", word) for word in words[index + 1:]):
                return True
    return False


def _heredoc_openers(text: str) -> dict[int, tuple[list[tuple[str, str]], int]]:
    """Every REAL heredoc opener in *text*: offset of its `<<` -> (the token list it was lexed in,
    index of its redir token). A `$( … )` body is lexed on its own, so the receiver of
    `git commit -m "$(cat <<'EOF' … )"` is `cat` inside the substitution."""
    openers: dict[int, tuple[list[tuple[str, str]], int]] = {}
    _collect_heredoc_openers(text, 0, openers)
    return openers


def _collect_heredoc_openers(text: str, base: int, openers: dict) -> None:
    found: list[tuple[int, int]] = []
    tokens = _lex_shell(text, found)
    for at, index in found:
        openers[base + at] = (tokens, index)
    i, in_double = 0, False
    while i < len(text):
        c = text[i]
        if c == "'" and not in_double:
            end = text.find("'", i + 1)
            i = len(text) if end == -1 else end + 1
            continue
        if c == '"':
            in_double = not in_double
        elif text.startswith("$(", i) and not text.startswith("$((", i):
            end = _skip_balanced(text, i + 1)
            _collect_heredoc_openers(text[i + 2:max(end - 1, i + 2)], base + i + 2, openers)
            i = end
            continue
        i += 2 if c == "\\" else 1


def _writes_then_runs(text: str) -> bool:
    """The command WRITES bytes (a redirect, `tee`, a heredoc to a file, `printf -v`, `read`) and a
    LATER segment executes something that is not an inert reader: the written content may be what
    runs, so no data exemption (quoted argument, text consumer, inert heredoc) may hide it. Apollo
    r2 on t_4fded0bd: `printf '<lifecycle verb>' > x.sh && bash x.sh` passed through every one."""
    # Drop heredoc bodies BEFORE locating the write: `cat <<EOF > notes.md` opens the heredoc
    # ahead of the redirect, so slicing at the `>` would keep the body as if it were commands.
    dropped = _drop_heredoc_bodies(text)
    match = _WRITES_OR_STORES_RE.search(_unquoted_view(dropped))
    if match is None:
        return False
    tail = dropped[match.start():]
    for segment in list(_iter_command_segments(tail))[1:]:
        index = _command_token_index(segment)
        if index is None:
            continue
        name = _executable_name(segment[index]).lower()
        rest = segment[index + 1:]
        operands = [t for t in rest if not t.startswith("-")]
        if rest and not operands and not any(t in ("-c", "-e", "-m", "-x") for t in rest):
            continue   # `python3 -V`, `bash --version`: options only, nothing to run
        if name in _INERT_AFTER_WRITE and "/" not in segment[index]:
            if name == "sed" and any(re.search(r"(?:^|/)e$|^-\w*E?e", t) for t in rest):
                return True
            if name == "git" and any(t == "-c" or t.startswith(("!", "--exec")) or t == "-x" for t in rest):
                return True
            if name == "awk" and any("system(" in t for t in rest):
                return True
            continue
        if name in _SHELL_EXECUTABLES:
            noexec, _, saw_c = _shell_noexec_state(segment[index + 1:])
            if noexec and not saw_c:
                continue
        return True
    return False


# Shell syntax words that may precede the executed command in a `;`/`&&`-split segment
# (`if true; then kill N; fi`). Peeled only for the PID check; shlex has already dropped quotes, so a
# quoted `'then' kill N` peels too — a harmless over-block of a command that sends nothing.
_PID_SCAN_SYNTAX_PREFIXES = frozenset({"then", "do", "else", "elif", "if", "while", "until", "!", "{", "time"})
# A redirection operator, longest first: a partial `<<` match on `<<<` would leave the here-string
# word (`kill <<< -0 N`) to be read as an argument. Operator-only tokens also consume the next word.
_REDIRECT_OPERATOR_RE = re.compile(r"\d*(?:<<<|<<-|<<|<>|>>|>\||<|>)")
_KILL_LISTING_OPTIONS = frozenset({"-l", "-L", "--list", "--table"})
_KILL_SIGNAL_VALUE_OPTIONS = frozenset({"-s", "-n", "--signal"})
# Signals that leave the gateway running: 0 sends nothing, and SIGUSR2 is the documented
# faulthandler stack dump (registered with chain=False in gateway/run_startup.py).
_NONLETHAL_KILL_SIGNALS = frozenset({"0"} | ({"USR2", str(int(signal.SIGUSR2))} if hasattr(signal, "SIGUSR2") else set()))


def _is_nonlethal_signal(spec: str) -> bool:
    return spec.upper().removeprefix("SIG") in _NONLETHAL_KILL_SIGNALS


def _is_nonlethal_signal_option(arg: str) -> bool:
    """``-0`` / ``-s0`` / ``--signal=0``, ``-USR2`` / ``-SIGUSR2`` / ``-sUSR2`` / ``-12`` (Linux numbering)."""
    return arg[:1] == "-" and (
        _is_nonlethal_signal(arg.removeprefix("--signal=").lstrip("-"))
        or (arg[:2] in ("-s", "-n") and _is_nonlethal_signal(arg[2:]))
    )


def _is_pid_operand(token: str, pid: int, *, group: bool = False) -> bool:
    """*token* names *pid*: ``N``, ``+N``, or (when *group*) the process-group target ``-N`` — the
    supervised gateway leads its own process group, so a group kill reaches it too."""
    if token[:1] == "+" or (group and token[:1] == "-"):
        token = token[1:]
    # Text compare: int() raises past 4300 digits, which would abort the whole walk.
    return token.isascii() and token.isdecimal() and token.lstrip("0") == str(pid)


def _kill_targets_pid(args: list[str], pid: int) -> bool:
    """Whether POSIX/procps ``kill`` with *args* signals literal *pid* (listings and signal-0 probes
    send nothing). A ``-N`` is a signal number until a signal or ``--`` was given; after that it is
    a process-group target."""
    position = 0
    signal_given = False
    while position < len(args):
        arg = args[position]
        if arg == "--":
            return any(_is_pid_operand(token, pid, group=True) for token in args[position + 1:])
        # Only before a signal was given: after one, `-0` / `-12` are process-group targets.
        if arg in _KILL_LISTING_OPTIONS or (not signal_given and _is_nonlethal_signal_option(arg)):
            return False
        if arg in _KILL_SIGNAL_VALUE_OPTIONS:
            if _is_nonlethal_signal(args[position + 1] if position + 1 < len(args) else ""):
                return False
            signal_given = True
            position += 2
            continue
        if _is_pid_operand(arg, pid, group=signal_given):
            return True
        if redirect := _REDIRECT_OPERATOR_RE.match(arg):  # `kill 2>/dev/null -0 N`: not an operand
            position += 2 if redirect.end() == len(arg) else 1
            continue
        if not arg.startswith("-"):
            # The first operand ends option parsing: every later word is a target, so in
            # `kill 99 -N` the `-N` is a process group and `kill 99 -s 0 N` still signals N.
            return any(_is_pid_operand(token, pid, group=True) for token in args[position + 1:])
        signal_given = True
        position += 1
    return False


_STOP_PROCESS_VALUE_PARAMS = frozenset({"-id", "-name", "-n", "-processname", "-inputobject"})
_WHATIF_SWITCHES = frozenset({"-whatif", "-wi", "-whatif:$true", "-wi:$true"})
# Stop-Process parameters that take no argument: a `-WhatIf` right after one of these (or after a
# colon-bound `-X:v`) is a switch; after any other `-X` it may be X's value (`-ErrorVariable -WhatIf`).
_STOP_PROCESS_SWITCHES = _WHATIF_SWITCHES | frozenset(
    {"-force", "-passthru", "-confirm", "-cf", "-verbose", "-vb", "-debug", "-db"}
)
_WHATIF_PREVIEW_COMMANDS = frozenset({"stop-process", "spps", "kill"})
# Fail-closed: any of these ANYWHERE in the raw command, quoted or not, turns the preview exemption
# off. Line breaks other than space/tab (CR, LF, NEL, U+2028/U+2029, NBSP, ...), statement and pipeline
# separators, call/background `&`, blocks, (sub)expressions, splats, backtick escapes, comments,
# redirections, `--`/`--%`, Unicode dashes/quotes, and a nested powershell/pwsh (-c / -EncodedCommand).
_WHATIF_PREVIEW_DISQUALIFIER_RE = re.compile(r"(?i)[^\S \t]|[;|&{}()@$#`,%\\<>\u2010-\u201f]|--|powershell|pwsh")
# A colon-bound WhatIf (or a prefix of it): only `:$true` is a preview, `:$false` / `:0` run the stop.
_WHATIF_BOUND_RE = re.compile(r"(?i)-(?:wh[a-z]*|wi):")


def _preview_words(command: str) -> Optional[list[tuple[str, bool]]]:
    """Space/tab-separated words of *command*, each with whether it contains a quote; None when a
    quote is unbalanced."""
    words: list[tuple[str, bool]] = []
    current: list[str] = []
    quote, quoted = "", False
    for ch in command:
        if quote or ch not in " \t":
            if not quote and ch in "'\"":
                quote, quoted = ch, True
            elif ch == quote:
                quote = ""
            current.append(ch)
        elif current:
            words.append(("".join(current), quoted))
            current, quoted = [], False
    if quote:
        return None
    if current:
        words.append(("".join(current), quoted))
    return words


def _is_stop_process_whatif_preview(command: str) -> bool:
    """Whether the WHOLE raw *command* is one ``Stop-Process … -WhatIf`` statement, i.e. a preview that
    signals nothing. Exempt only when: no disqualifier (``_WHATIF_PREVIEW_DISQUALIFIER_RE``) appears
    anywhere; the first word is Stop-Process/spps/kill; every colon-bound WhatIf is ``:$true``; and
    ``-WhatIf`` / ``-wi`` (optionally ``:$true``) is an unquoted word that does not follow a
    parameter which takes a value. ``$`` is a disqualifier too, so ``-WhatIf:$true`` is the only word
    that may carry one."""
    words = _preview_words(command)
    if not words or words[0][1] or words[0][0].lower() not in _WHATIF_PREVIEW_COMMANDS:
        return False
    # Words split on space/tab only, so every other separator stays inside a word and is seen here.
    others = [word for word, _ in words if word.lower() not in _WHATIF_SWITCHES]
    if any(_WHATIF_BOUND_RE.search(word) or _WHATIF_PREVIEW_DISQUALIFIER_RE.search(word) for word in others):
        return False
    for (previous, _), (word, quoted) in pairwise(words):
        previous = previous.lower()
        # `-X: v` binds the NEXT word to X even when it looks like a parameter (`-ErrorVariable: -WhatIf`).
        after_value_param = previous[:1] == "-" and (
            previous.endswith(":") or ":" not in previous and previous not in _STOP_PROCESS_SWITCHES
        )
        if not quoted and word.lower() in _WHATIF_SWITCHES and not after_value_param:
            return True
    return False


def _windows_killer_targets_pid(name: str, args: list[str], pid: int, *, whatif_preview: bool = False) -> bool:
    """``taskkill /PID n`` (local only: ``/S`` names another host) or ``Stop-Process -Id n`` —
    also ``/PID:n`` / ``-Id:n``, comma lists split across spaces, and Stop-Process's positional Id.
    *whatif_preview*: the whole command is a ``-WhatIf`` preview (``_is_stop_process_whatif_preview``)."""
    # `-Id 1, 2` tokenizes as `1,` `2`: rejoin comma lists before reading values.
    args = re.sub(r"\s*,\s*", ",", " ".join(args)).split()
    lowered = [arg.lower() for arg in args]
    # PowerShell's WhatIf switch previews Stop-Process without signaling the target. Decided on the
    # raw command, not these shlex args: shlex drops quotes and `{`/`}`/CR boundaries, so a -WhatIf
    # bound to a scriptblock, a later CR statement or a -ErrorVariable value would look like a switch.
    if name == "stop-process" and whatif_preview:
        return False
    if name == "taskkill" and "/s" in lowered:
        return False
    flags = ("/pid", "-pid") if name == "taskkill" else ("-id",)
    values: list[str] = []
    position = 0
    while position < len(args):
        flag, colon, inline = lowered[position].partition(":")
        if flag in flags:
            values.append(inline if colon else (args[position + 1] if position + 1 < len(args) else ""))
        elif name == "stop-process" and not lowered[position].startswith("-"):
            # The positional operand binds to -Id. A bare token after an unlisted option
            # (`-ErrorAction Stop -Id N`) may be that option's value, so keep scanning.
            values.append(args[position])
        if name == "stop-process" and flag in _STOP_PROCESS_VALUE_PARAMS and not colon:
            position += 1
        position += 1
    return any(_is_pid_operand(part, pid) for value in values for part in value.split(","))


# Wrappers whose payload is a command STRING run in the same PID namespace; their joined operands
# are re-scanned for the literal-PID check.
_PID_SCAN_STRING_RUNNERS = {"eval": None, "powershell": ("-c", "-command"), "pwsh": ("-c", "-command"),
                            "cmd": ("/c", "/k")}


def _string_runner_payload(name: str, args: list[str]) -> Optional[str]:
    """Command text ``eval …`` / ``powershell -c …`` / ``cmd /c …`` hands to a parser, else None."""
    flags = _PID_SCAN_STRING_RUNNERS[name]
    if flags is None:
        return " ".join(args)
    lowered = [arg.lower() for arg in args]
    return next((" ".join(args[i + 1:]) for i, flag in enumerate(lowered) if flag in flags), None)


# Command-substitution bodies (backtick and `$(…)`, including inside double quotes) run as commands.
# Matched on raw text, so a single-quoted literal over-blocks — harmless for a gateway-PID kill.
_PID_SCAN_SUBSTITUTION_RE = re.compile(r"`([^`]*)`|\$\(([^()]*)\)")


def _targets_gateway_pid(
    command: str, gateway_pid: int, *, depth: int = 0, rescan: Optional[Callable[[str], bool]] = None,
) -> bool:
    """An executed ``kill`` / ``taskkill`` / ``Stop-Process`` whose LITERAL PID operand is the gateway's
    own (#149944). Dynamic PIDs (``$(pgrep …)``, ``$PPID``) are not resolved. ``sh -c`` payloads and
    referenced scripts reach this through the recursive walk; ``eval`` / ``powershell -c`` / ``cmd /c``
    payloads go to *rescan* (the walk passes its own ``recurse``, so they open ``sh -c`` payloads and
    scripts too). Command substitutions are matched on raw text, quotes included, so they are re-scanned
    by this check alone: the full walk would fail closed on an inert ``'$(bash /dev/null)'``."""
    from approval.detection.shell_heredoc import strip_inert_heredoc_bodies

    rescan = rescan or (lambda text: _targets_gateway_pid(text, gateway_pid, depth=depth + 1))
    # Only the top-level command can be a preview: a nested payload / script / substitution never is.
    whatif_preview = depth == 0 and _is_stop_process_whatif_preview(command)
    command = strip_inert_heredoc_bodies(command)
    if depth < _MAX_REFERENCED_SCRIPT_DEPTH:
        for match in _PID_SCAN_SUBSTITUTION_RE.finditer(command):
            body = match.group(1) if match.group(1) is not None else match.group(2)
            if _targets_gateway_pid(body, gateway_pid, depth=depth + 1):
                return True
    for segment in _iter_command_segments(command):
        offset = 0
        while offset < len(segment):
            token = segment[offset]
            if token in _PID_SCAN_SYNTAX_PREFIXES:
                offset += 2 if token == "time" and segment[offset + 1:offset + 2] == ["-p"] else 1
            elif redirect := _REDIRECT_OPERATOR_RE.match(token):  # `>/dev/null kill N`
                offset += 2 if redirect.end() == len(token) else 1  # `> f kill` vs `>f kill`
            else:
                break
        segment = segment[offset:]
        index = _executed_command_index(segment)
        if index is None:
            continue
        name = _executable_name(segment[index]).lower().removesuffix(".exe")
        name = "stop-process" if name == "spps" else name  # PowerShell's built-in Stop-Process alias
        args = segment[index + 1:]
        if name == "kill" and _kill_targets_pid(args, gateway_pid):
            return True
        if name in ("taskkill", "stop-process") and _windows_killer_targets_pid(
            name, args, gateway_pid, whatif_preview=whatif_preview,
        ):
            return True
        if name in _PID_SCAN_STRING_RUNNERS and depth < _MAX_REFERENCED_SCRIPT_DEPTH:
            payload = _string_runner_payload(name, args)
            if payload and rescan(payload):
                return True
    return False


_PROGRAM_VALUE_OPTION_RE = re.compile(
    r"(?:^|\s)(?:\+!|-c\b|-e\b|-x\b|-o\s|--to-command|--checkpoint-action|--exec\b|-exec\b|-execdir\b|"
    r"--pre\b|--pager\b|--compress-program|-I\s|-O\b|--ext-diff|--textconv|--filter\b|-S\b|--split-string)"
)


def _segment_command_reparses(prefix: str) -> Optional[bool]:
    """Whether the command the quoted argument belongs to re-parses it. ``None`` when the
    quoted span is itself at command position (no command word before it)."""
    try:
        tokens = shlex.split(prefix, posix=True)
    except ValueError:
        tokens = prefix.split()
    tokens = [t for t in tokens if t and not (set(t) <= _CONTROL_CHARS)]
    if not tokens:
        return None
    # `C='<stop>'; $C` / `cmd="..."; eval "$cmd"`: the assignment's value is what a later segment
    # runs, so it is never a content argument (fail closed, same as the hermes-home stop guard).
    if _ENV_ASSIGNMENT.match(tokens[0]):
        return True
    # A Python argv list (`subprocess.run(["kill", "…"])`) reaches this scan as shell-shaped text
    # whose "command" is list punctuation; its elements are argv the OS will see, never data.
    # Only UNQUOTED brackets/commas count: a quoted JSON value (`--coverage '{"items": [...]}'`)
    # is one argument, and must not turn the next quoted value into "argv" (Apollo r1, t_4fded0bd).
    unquoted = _unquoted_view(prefix)
    if "[" in unquoted or re.search(r",(?:\s|$)", unquoted):
        return None
    for token in tokens:
        name = _executable_name(token).lower()
        if name in _ARGUMENT_REPARSERS or _REPARSER_NAME_RE.match(name):
            return True
        if token in _REPARSER_OPTION_TOKENS:
            return True
    return not _is_content_argument_command(tokens)


# Commands whose quoted multi-word argument is CONTENT handed over as one argv element and never
# run, stored, matched against processes or deferred: the ONLY segments the quoted-argument view
# may mask. An allowlist, not a denylist: #1917 masked everything not on `_ARGUMENT_REPARSERS`, and
# every executor or store missing from that list became a bypass (gdb -ex, pkill -f, trap, for ..
# in, export/declare/set --, shell functions, git config alias, Prism on #1917, t_9c269c34).
# An unknown command keeps its quoted text visible, exactly as before #1917.
_CONTENT_ARGUMENT_COMMANDS = frozenset({
    "echo", "printf", "grep", "egrep", "fgrep", "rg", "ag", "ack", "jq", "journalctl",
    "sqlite3", "psql",
})
# Multi-word commands: only these subcommands take content (`hermes kanban comment --body`,
# `git commit -m`, `gh pr create --body`). `git config`, `gh alias set` and the rest store a
# value something else later runs.
_CONTENT_ARGUMENT_SUBCOMMANDS = {
    "hermes": frozenset({"kanban"}),
    # `git grep -O<cmd>` / `--open-files-in-pager` (any unique abbreviation) runs a program and
    # `git log|show --output=` writes a file: not content consumers (Prism 22612976 P0 on #1954).
    "git": frozenset({"commit", "tag", "notes"}),
    "gh": frozenset({"pr", "issue", "release", "api"}),
}


def _is_content_argument_command(tokens: list[str]) -> bool:
    if not tokens or "/" in tokens[0]:
        return False
    name = tokens[0].lower()
    if name in _CONTENT_ARGUMENT_COMMANDS:
        # `printf -v NAME '…'` / `printf -vNAME '…'` store the value; `_WRITES_OR_STORES_RE`
        # also refuses both (Prism ee373214: the attached form was masked as content).
        return not (name == "printf" and any(t.startswith("-v") for t in tokens[1:]))
    subcommands = _CONTENT_ARGUMENT_SUBCOMMANDS.get(name)
    if subcommands is None:
        return False
    rest = [t for t in tokens[1:] if not t.startswith("-")]
    return bool(rest) and rest[0] in subcommands


def _mask_quoted_argument_data(text: str) -> str:
    """Blank quoted ARGUMENT values that the shell hands over as one word.

    Three false positives in one night (card t_4fded0bd) were lifecycle words
    inside a `--body`/`--reason`/`--coverage` value: the guard read the whole
    tool-call text, not the command position. A single- or double-quoted span
    containing whitespace is masked when (1) it is an ARGUMENT (a command word
    precedes it in its segment), (2) that segment's command is not a known
    re-parser (`bash -c`, `ssh`, `xargs`, `python -c`, …), and (3) a
    double-quoted span carries no command substitution (`$(` / backtick DO run
    inside double quotes -- the 2026-10-04 `--handoff` incident). Everything
    else is left exactly as written, so this view can only ever ALLOW.
    """
    if "'" not in text and '"' not in text:
        return text
    # The view cannot follow a value into a file or a variable: `printf '<stop>' > x.sh; bash
    # x.sh` was ALLOWED by the first version while base blocked it (regression, Apollo r1 probe).
    if _writes_then_runs(text):
        return text
    # Any option that hands its value to a program (`vim '+!cmd'`, `git -c alias.x='!cmd'`,
    # `tar --to-command=`, `rsync -e`, `find -exec`): keep the text whole.
    if _PROGRAM_VALUE_OPTION_RE.search(_unquoted_view(text)):
        return text
    if _feeds_executor(text):
        return text
    out: list[str] = []
    i, n = 0, len(text)
    seg_start = 0
    changed = False
    line_unmaskable = bool(_LINE_FEEDS_EXECUTOR_RE.search(text[: text.find("\n") if "\n" in text else n]))
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            out.append(text[i:i + 2])
            i += 2
            continue
        if ch == "#" and (i == 0 or text[i - 1].isspace() or text[i - 1] in _ARG_SEGMENT_SEPARATORS):
            # A comment runs to end of line and swallows any quote in it; copying it verbatim keeps
            # a stray apostrophe (`# don't`) from opening a span over the next command line.
            end = text.find("\n", i)
            end = n if end == -1 else end
            out.append(text[i:end])
            i = end
            continue
        if ch in _ARG_SEGMENT_SEPARATORS:
            out.append(ch)
            i += 1
            seg_start = i
            if ch == "\n":
                nl = text.find("\n", i)
                line_unmaskable = bool(_LINE_FEEDS_EXECUTOR_RE.search(text[i: n if nl == -1 else nl]))
            continue
        if text.startswith("$(", i):
            out.append("$(")
            i += 2
            seg_start = i
            continue
        if ch in _OPENING_QUOTES:
            check_time()  # each quoted word reads its command again, from the start
            end = i + 1
            while end < n:
                if ch == '"' and text[end] == "\\":
                    end += 2
                    continue
                if text[end] == ch:
                    break
                end += 1
            if end >= n:  # unterminated: leave the tail alone
                out.append(text[i:])
                break
            inner = text[i + 1:end]
            multi_word = any(c.isspace() for c in inner)
            expands = ch == '"' and ("$(" in inner or "`" in inner)
            # A quoted operand that is itself an ESCAPE the receiving program executes is never
            # data: sqlite3 dot-commands (`".shell <verb>"`, `".system …"`) and psql `\!`. The
            # data-sink masker has always refused these (`_DOT_COMMAND_ARGUMENT`); the quoted-
            # argument view must refuse them too, or sqlite3 (not a re-parser) hides the verb
            # (Apollo r5 on t_4fded0bd: 3 cases of test_gateway_restart_loop.py regressed).
            escape_operand = bool(_DOT_COMMAND_ARGUMENT.match(inner)) or "\\!" in inner
            reparses = _segment_command_reparses(text[seg_start:i]) if multi_word else None
            if (
                multi_word
                and not expands
                and not escape_operand
                and not line_unmaskable
                and reparses is False
            ):
                out.append(ch + "quoted-argument" + ch)
                changed = True
            else:
                out.append(text[i:end + 1])
            i = end + 1
            continue
        out.append(ch)
        i += 1
    return "".join(out) if changed else text


def _mask_heredoc_bodies(text: str) -> str:
    """Replace HEREDOC BODY lines with a neutral placeholder, fail-closed.

    A heredoc body is DATA being fed to a command's stdin — a README being
    written, a Python program's string literals, a commit message. When the
    delimiter is quoted (``<<'EOF'``) the shell performs no expansion at all, and
    even unquoted the body is still just stdin bytes. So a lifecycle phrase that
    appears only inside a heredoc body is prose, not an invocation::

        python3 - <<'PYEOF'
        s = "you may still need to restart the gateway"
        PYEOF

    That exact shape was blocked in production (papercut pc-fccd2771: patching a
    README through a python heredoc was refused because the literal WORDS
    "restart"/"stop" appeared in the quoted document text).

    STRICTLY FAIL-CLOSED — masking is skipped, leaving the original
    regex-matching text in place, whenever the body could actually be EXECUTED:

    * the heredoc feeds a shell/interpreter (``bash <<EOF``, ``sh <<EOF``), or
    * the opening line pipes the heredoc into one (``cat <<EOF | bash``), or
    * the delimiter is UNQUOTED and the body contains command substitution
      (``$(…)`` / backticks), which the shell WOULD expand before delivery.

    Like `_mask_data_sink_arguments`, this can only ever ALLOW something the
    plain regex would have blocked — never block something it would have allowed
    — so it runs solely as a second-pass exemption check.
    """
    if "<<" not in text:
        return text
    # Only a `<<` the lexer reads as a heredoc opener starts a body: not one in arithmetic
    # (`(( n = 1 << EOF ))`, `$[1<<EOF]`), quotes or a comment (Prism 91a25b0a, c1ca725b on #1954).
    openers = _heredoc_openers(text)
    lines = text.splitlines()
    starts, offset = [], 0
    for raw in lines:
        starts.append(offset)
        offset += len(raw) + 1
    out: list[str] = []
    changed = False
    i = 0
    while i < len(lines):
        check_time()  # a line that opens a heredoc may read the rest of the text
        line = lines[i]
        line_start = starts[i]
        out.append(line)
        i += 1
        match = next((m for m in _HEREDOC_OPEN_RE.finditer(line)
                      if line_start + m.start() in openers), None)
        if not match:
            continue
        quoted = bool(match.group("q1") or match.group("q2"))
        delimiter = _heredoc_delimiter(match)
        if not delimiter:
            continue

        # Collect the body up to the terminator (or EOF if never terminated).
        body: list[str] = []
        end = i
        while end < len(lines) and lines[end].strip() != delimiter:
            body.append(lines[end])
            end += 1
        terminator = lines[end] if end < len(lines) else None

        # Fail-closed conditions: the body may actually be executed. The receiver is the whole
        # element owning the `<<`, read from the lexed text so functions defined earlier count.
        feeds_interpreter = bool(_HEREDOC_TO_INTERPRETER.search(line)) or _heredoc_receiver_executes(
            *openers[line_start + match.start()])
        # A `|` after the opener continues the pipeline on the line AFTER the terminator
        # (`cat <<'EOF' |` … `EOF` / `bash`, Prism a3c0cfc0 on #1954): judge the whole rest.
        pipeline = "\n".join(lines[i - 1:]) if _ends_in_pipe(line) else line
        piped_to_interpreter = bool(_PIPE_TO_INTERPRETER.search(line)) or _feeds_executor(
            pipeline) or _pipes_into_unknown_program(line)
        expands = (not quoted) and any(
            marker in "\n".join(body) for marker in ("$(", "`")
        )
        if feeds_interpreter or piped_to_interpreter or expands:
            out.extend(body)
        else:
            changed = changed or bool(body)
            out.extend("heredoc-data" for _ in body)
        if terminator is not None:
            out.append(terminator)
        i = end + 1 if terminator is not None else end
    if not changed:
        return text
    return "\n".join(out)


def _describe_lifecycle_command_with_data_exemption(text: str) -> Optional[str]:
    """Lifecycle-regex scan that exempts matches living inside data arguments; names the hit.

    Two-pass: the cheap regex first (the overwhelmingly common no-match case
    pays nothing extra); on a raw match, re-scan with data-sink arguments and
    heredoc bodies masked out. Only a match that survives masking — i.e. one in
    actual command position — blocks.
    """
    if describe_gateway_lifecycle_command(text) is None:
        return None
    if _writes_then_runs(text):
        return describe_gateway_lifecycle_command(text)   # the written bytes run: no data view
    normalized = _SHELL_LINE_CONTINUATION.sub(" ", text)
    masked = _mask_data_sink_arguments(
        _mask_heredoc_bodies(_mask_quoted_argument_data(normalized))
    )
    return describe_gateway_lifecycle_command(masked)


def _lifecycle_command_scan_with_data_exemption(text: str) -> bool:
    return _describe_lifecycle_command_with_data_exemption(text) is not None


@quotes_only_secret_free
def _describe_direct_lifecycle_scan(
    command: str, quote_call: bool = True, kind: "TextKind" = "shell", cwd: "Optional[str] | Dirs" = None,
) -> Optional[str]:
    """Pure-string direct scans: lifecycle regex (data-exempted) + submit. Names the hit.
    ``quote_call=False`` leaves a launchctl call's arguments out: *command* is the text of a file the
    model's backend may not be able to read."""
    hit = _describe_lifecycle_command_with_data_exemption(command)
    if hit is not None:
        return hit
    arguments = next(refused_launchctl_arguments(command, kind, cwd), None)
    if arguments is None:
        return None
    call = shlex.join(["launchctl", *arguments]) if quote_call else ""
    return f"`{call if 0 < len(call) <= 1000 else 'launchctl submit|bootstrap'}`{LAUNCHCTL_CALL_HIT}"


def _direct_lifecycle_scan(command: str) -> bool:
    return _describe_direct_lifecycle_scan(command) is not None


def _expand_candidate_path(candidate: str) -> Optional[Path]:
    """Sanitize a tokenized path candidate at the ingestion boundary.

    Candidate tokens come from shlex-splitting arbitrary command text —
    including text recursively decoded from binaries or remote reads — so
    they can carry NUL bytes or other junk no real filesystem path can
    contain. Every OS-facing ``Path`` operation downstream (``expanduser``,
    ``os.open``, ``resolve``) raises a *different* exception for the same
    junk (``ValueError: embedded null byte``, ``RuntimeError: Could not
    determine home directory`` when HOME is unset under launchd, OSError
    for over-long paths). Rejecting here — once, before any OS call — is
    the whole-class fix; catching per-syscall was the whack-a-mole that
    produced #76762, #77703, #77780, and #78256.

    Returns ``None`` for candidates that cannot be a real path (nothing to
    scan), otherwise the ``expanduser()``-expanded ``Path``.
    """
    if not candidate or "\x00" in candidate:
        return None
    try:
        return Path(candidate).expanduser()
    except RecursionError:
        raise  # also a RuntimeError, but it says nothing about the path
    except (ValueError, RuntimeError, OSError):
        return None


def _resolve_terminal_script_path(candidate: str, cwd: Optional[str]) -> Optional[Path]:
    path = _expand_candidate_path(candidate)
    if path is None:
        return None
    if not path.is_absolute():
        try:
            path = Path(cwd or Path.cwd()) / path
        except OSError:
            # Path.cwd() can raise when the process cwd was deleted.
            return None
    return path


def _iter_option_values(
    segment: list[str], start: int, option: str
) -> Iterator[str]:
    """Yield values given to *option*, in both ``--opt v`` and ``--opt=v`` form."""
    prefix = option + "="
    for position in range(start + 1, len(segment)):
        token = segment[position]
        if token == option and position + 1 < len(segment):
            yield segment[position + 1]
        elif token.startswith(prefix):
            yield token[len(prefix):]


def _is_unscannable_non_executable_file(path: Path) -> bool:
    """True when *path* is an OVERSIZED regular file lacking the execute bit.

    Two facts have to hold together before the guard may drop a reference:

    * The shell could not execute it at command position — ``./file`` on a
      0644 regular file is "Permission denied", never a script run.
    * It is unscannable, so keeping the reference means fail-closing rather
      than scanning. A *scannable* non-executable file is still scanned: a
      ``chmod +x x.sh && ./x.sh`` one-liner is scanned while the file is
      still 0644, so skipping every non-executable file would be a bypass.

    The cloud-placeholder refusal is repeated here, BEFORE any syscall, so an
    evicted FileProvider path is never stat'ed on the way to this answer
    (#88052 contract). A placeholder returns False, leaving the reference for
    ``_read_referenced_script`` to fail closed lexically.

    Anything else — directories, missing paths, FIFOs, devices, symlink loops,
    unreadable parents — returns False and keeps its existing behaviour.
    """
    if _is_cloud_placeholder_path(path):
        return False
    if _is_cloud_placeholder_path(_resolve_lenient(path)):
        return False
    try:
        metadata = os.stat(path)
    except (OSError, ValueError):
        return False
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o111:
        return False
    return metadata.st_size > _MAX_REFERENCED_SCRIPT_BYTES


def _references_at(
    segment: list[str], index: int, cwd: Optional[str], keep_oversized: bool = False
) -> Iterator[tuple[Path, bool]]:
    """Yield ``(script, by_shell)`` for the scripts the token at *index* executes, if any.
    *by_shell* is True when a shell (``bash X``, ``source X``) runs the file, which ignores its
    shebang. ``keep_oversized``: the text is a python body, not shell, so the x-bit test below says
    nothing (t_94a8d819)."""
    if index >= len(segment):
        return
    executable = segment[index]
    executable_name = _executable_name(executable)

    if executable_name in {".", "source"}:
        if len(segment) > index + 1:
            resolved = _resolve_terminal_script_path(segment[index + 1], cwd)
            if resolved is not None:
                yield resolved, True
        return

    if executable_name in _SHELL_EXECUTABLES:
        arguments = segment[index + 1 :]
        noexec, arg_index, _ = _shell_noexec_state(arguments)
        if noexec:
            return
        if arg_index < len(arguments) and arguments[arg_index] not in {
            "-c",
            "--command",
        }:
            resolved = _resolve_terminal_script_path(arguments[arg_index], cwd)
            if resolved is not None:
                yield resolved, True
        return

    # A bare "/" token is pathlib's division operator in Python sources
    # (e.g. `Path.home() / ".hermes"`), not an executable reference.
    # Resolving it walks to the filesystem root and fails the
    # regular-file check below, hard-blocking innocent .py scripts
    # (#77131). Skip pure-separator tokens.
    if executable.strip("/"):
        if "/" in executable or executable.endswith((".sh", ".bash", ".zsh")):
            resolved = _resolve_terminal_script_path(executable, cwd)
            # A regular file WITHOUT the execute bit cannot be run at command
            # position (`./file` → "Permission denied"), so when it is also
            # too large to scan it is not a script reference — it is a data
            # file, and fail-closing on it blocked every command that merely
            # NAMES one inside a nested script or heredoc. A
            # `sqlite3.connect(os.path.expanduser('~/.hermes/kanban.db'))`
            # line parses to a lone path token at command position, and the
            # 31 MB DB (no shebang, no binary magic, over the size cap) came
            # back "oversized script" → blocked. Same class as the bare `/`
            # token (#77131) and the directory token (pc-fb1bd018).
            # Deliberately narrow: an oversized EXECUTABLE file still fails
            # closed (the real unscannable-script case), a scannable
            # non-executable file is still scanned (`chmod +x x.sh && ./x.sh`
            # is scanned while x.sh is still 0644), and this branch is the
            # ONLY one affected — `bash file` and `source file` execute
            # without the x bit and must keep being scanned.
            if resolved is not None and (
                keep_oversized or not _is_unscannable_non_executable_file(resolved)
            ):
                yield resolved, False


def _cwd_after_cd(segment: list[str], index: int, effective_cwd: Optional[str]) -> Optional[str]:
    """The directory after the ``cd`` at *index*. ``cd`` with no argument goes $HOME; ``cd -``, or a
    relative ``cd`` from a directory not known, leads to one not known. ``..`` is resolved by name, as the shell does.
    Options (``-L``, ``-P``, ``-e``, ``-@``) and the ``--`` end marker are skipped: the directory is
    the first operand (Prism 40a3a2a5fa2f)."""
    check_time()  # every relative `cd` makes the path longer
    position = index + 1
    while position < len(segment) and segment[position].startswith("-") and segment[position] != "-":
        position += 1
        if segment[position - 1] == "--":
            break
    if position >= len(segment):
        return str(Path.home())
    target = segment[position]
    if target == "-" and segment[position - 1] != "--":
        return None
    path = _expand_candidate_path(target)
    if path is None or not (path.is_absolute() or effective_cwd):
        return None
    return os.path.normpath(Path(effective_cwd or "") / path)


def _shell_cwds(command: str, cwd: "Optional[str] | Dirs", kind: "TextKind" = "shell") -> "Dirs":
    """*cwd* and every directory the commands of *command* can run in or ``cd`` to.
    A python heredoc body runs in one of them (Prism ecbd1c8f1080, t_94a8d819)."""
    from cron.lifecycle_shell_walk import as_dirs, dirs_after_cd, shell_commands

    seen = dict.fromkeys(as_dirs(cwd))
    for segment, dirs, _in_payload in shell_commands(command, cwd, kind):
        seen.update(dict.fromkeys(dirs))
        index = _command_token_index(segment)
        if index is not None and _executable_name(segment[index]) == "cd":
            seen.update(dict.fromkeys(dirs_after_cd(segment, index, dirs)))
    return tuple(seen)


def _iter_referenced_shell_scripts(
    command: str,
    *,
    cwd: "Optional[str] | Dirs" = None,
    keep_oversized: bool = False,
    kind: "TextKind" = "shell",
) -> Iterator[tuple[Path, bool]]:
    """Yield ``(script, by_shell)`` for scripts executed directly or through a POSIX shell
    (*by_shell*: see ``_references_at``).

    Each command comes with the directories it may run in, so a relative script reference after a
    directory change resolves against the directory the shell would
    actually be in, and against each other one it could be in. Without this, ``cd /path/proj && ./proj ...``
    resolved ``./proj`` against the *original* cwd, landing on the
    project directory ``/path/proj`` itself — a non-regular file — and
    the fail-closed read hard-blocked every launcher-script invocation
    of that common shape with a bogus gateway-lifecycle error.

    Each segment is read twice: once at the token the walk has always used,
    and again at the command a wrapper chain hands off to. Additive on
    purpose — peeling must never REMOVE a reference the un-peeled read would
    have found. A local script named ``./timeout`` is a script, not the
    coreutils wrapper, and reading only the peeled index would skip it.
    """
    from cron.lifecycle_shell_walk import shell_commands

    for segment, dirs, _in_payload in shell_commands(command, cwd, kind):
        index = _command_token_index(segment)
        if index is None:
            continue
        if _executable_name(segment[index]) == "cd":
            continue
        peeled = _peel_transparent_prefixes(segment, index)
        yield from dict.fromkeys(
            reference for at in dict.fromkeys((index, peeled)) for directory in dirs
            for reference in _references_at(segment, at, directory, keep_oversized))


def _command_string_payloads(segment: list[str]) -> Iterator[str]:
    """The shell text one command runs: through ``sh|bash|... -c``, ``eval``, ``trap`` or a wrapper's option."""
    index = _command_token_index(segment)
    if index is None:
        return
    # Command-string options are read at the ORIGINAL token: peeling past
    # `su`/`env` would discard the very option carrying the command.
    for option in _STRING_COMMAND_OPTIONS.get(_executable_name(segment[index]), ()):
        yield from _iter_option_values(segment, index, option)
    index = _peel_transparent_prefixes(segment, index)
    if index >= len(segment):
        return
    arguments = segment[index + 1 :]
    if segment[index] == "eval":
        yield " ".join(arguments)
    if segment[index] == "trap":
        operands = arguments[1:] if arguments[:1] == ["--"] else arguments
        if len(operands) > 1 and not operands[0].startswith("-"):  # `trap -p`, `trap - EXIT` run nothing
            yield operands[0]
    if _executable_name(segment[index]) not in _SHELL_EXECUTABLES:
        return
    for arg_index, argument in enumerate(arguments[:-1]):
        if argument in {"-c", "--command"}:
            yield arguments[arg_index + 1]
            break


def _iter_shell_command_payloads(
    command: str, cwd: "Optional[str] | Dirs" = None, kind: "TextKind" = "shell", *, nested: bool = True,
) -> Iterator[tuple[str, "Dirs"]]:
    """``(text, directories)`` of each shell text the commands of *command* run (``_command_string_payloads``). Without
    *nested*, one inside another is left to the scan of the outer one."""
    from cron.lifecycle_shell_walk import shell_commands

    for segment, dirs, in_payload in shell_commands(command, cwd, kind):
        if nested or not in_payload:
            yield from ((payload, dirs) for payload in _command_string_payloads(segment))


def _iter_payloads(
    command: str, shell_command: str, cwd: "Optional[str] | Dirs", kind: "TextKind",
) -> Iterator[tuple[str, "Dirs"]]:
    """``(text, directories)`` of the shell text *command* runs through a shell's ``-c``, ``eval`` or ``trap``, or starts as a process
    from a python heredoc body. The body runs in one of the directories the shell's ``cd``s move through."""
    from cron.lifecycle_read_only_bodies import python_process_commands

    yield from dict.fromkeys(_iter_shell_command_payloads(shell_command, cwd, kind, nested=False))
    for payload in python_process_commands(command):
        yield payload, _shell_cwds(shell_command, cwd, kind)


def _resolve_script_directory(script_path: str) -> Optional[str]:
    """Return the directory *script_path* resolves to, handling relative names."""
    try:
        path = _resolve_script_path(script_path)
        if path is not None and path.is_absolute():
            return str(path.parent)
    except (MemoryError, RecursionError):
        raise
    except Exception:
        pass
    return None


# Shebang interpreters whose scripts are not shell. CLOSED on purpose: an unknown or unparsed
# shebang keeps main's reading of the file as shell, so a mistake here can only fail toward main.
_NON_SHELL_INTERPRETER_RE = re.compile(r"(?:node(?:js)?|deno|bun|tsx|ts-node|python[\d.]*|pypy[\d.]*)")
_ENV_OPTIONS_WITH_VALUES = frozenset({"-u", "--unset", "-C", "--chdir"})
# `env` options that take no value. Any other option, including clusters (`-iu NAME`), glued values
# and `--argv0`, keeps main's shell reading: guessing where its value ends could excuse a shell.
_ENV_FLAGS = frozenset({"-", "-i", "--ignore-environment", "-0", "--null", "-S", "--split-string", "-v", "--debug"})
# A file non-shell code names with no shebang is a script only when it looks like one: a shell
# suffix, or the exec bit without a non-shell suffix. Data it reads (`files.txt`) and modules it
# imports (`import("./chunk.js")`) are not run as shell, so their paths stay soft references.
_SHELL_SUFFIXES = frozenset({".sh", ".bash", ".zsh", ".ksh"})
_NON_SHELL_SUFFIXES = frozenset({
    ".js", ".mjs", ".cjs", ".jsx", ".ts", ".mts", ".cts", ".tsx", ".json", ".map", ".py", ".pyi", ".pyw",
})


def _interpreter_is_shell(script_text: str) -> bool:
    """Whether the kernel would hand *script_text* to a POSIX shell when it is executed.

    A missing shebang counts as shell: ``execve`` fails with ENOEXEC and the caller's shell runs the
    file itself. A shebang naming a known non-shell interpreter (``node``, ``python3`` …), directly
    or through ``env`` (``-S`` and other options skipped), means the text is that language, not
    shell: tokenizing it as shell turns string literals and ``import … from "./x.js"`` specifiers
    into fake command words. Paths found there are still read and scanned by the walk, but as
    mentions, which never fail closed."""
    if not script_text.startswith("#!"):
        return True
    words = script_text[2:].split("\n", 1)[0].split()
    interpreter = _executable_name(words[0]) if words else ""
    if interpreter == "env":
        interpreter = _env_interpreter(words[1:])
    return _NON_SHELL_INTERPRETER_RE.fullmatch(interpreter) is None


def _env_interpreter(words: list[str]) -> str:
    """The program a shebang's ``env`` runs, or "" when an option is not one we can read exactly."""
    rest = iter(words)
    for word in rest:
        if word in _ENV_OPTIONS_WITH_VALUES:
            next(rest, None)
        elif word.startswith("-"):
            if word not in _ENV_FLAGS:
                return ""
        elif "=" not in word:
            return _executable_name(word)
    return ""


def _script_kind(path: Path, text: str) -> "TextKind":
    """How the text of a referenced file is read. A ``.py`` file that parses as Python has no shell groups or
    backticks (its docstrings quote commands), so it is read line by line even where a shell is handed it. So is
    Markdown, whose backticks quote names."""
    from approval.detection.bounded_scan import parse_python

    if path.suffix.lower() == ".md":
        return "not shell"
    if path.suffix.lower() != ".py":
        return "shell"
    try:
        parse_python(text)
    except (SyntaxError, ValueError):
        return "shell"
    return "not shell"


def _soft_target_is_shell(path: Path, text: str, *, written: bool = False) -> bool:
    """Whether a file non-shell code names is a shell script it may run: by its shebang, else by a
    shell suffix, else by the exec bit on a file without a non-shell suffix. A *written* heredoc
    body's file may not exist yet (or gain its exec bit later in the command), so a suffixless
    one counts as a script."""
    if text.startswith("#!"):
        return _interpreter_is_shell(text)
    suffix = path.suffix.lower()
    if suffix in _SHELL_SUFFIXES or (written and not suffix):
        return True
    if suffix in _NON_SHELL_SUFFIXES:
        return False
    try:
        return bool(path.stat().st_mode & 0o111)
    except (OSError, ValueError):
        return False


def _heredoc_write_targets(unit: str) -> Iterator[str]:
    """Paths a ``cat``/``tee`` heredoc command line writes its body to (``cat > P <<'EOF'``,
    ``cat <<'EOF' | tee -a P``). Redirect operators tokenize apart from words, so attached
    spellings (``cat >P<<'EOF'``, ``cat <<'EOF'>P``) yield P too."""
    try:
        tokens = _shlex_tokens(unit, ";&|()<>")
    except ValueError:
        return
    for segment in _split_segments(tokens):
        index = _executed_command_index(segment)
        if index is None or _executable_name(segment[index]) not in {"cat", "tee"}:
            continue
        operator = None
        for token in segment[index + 1:]:
            if operator is not None:
                if operator in {">", ">>", ">|", "&>", "&>>"}:
                    yield token
                operator = None
            elif set(token) <= set("<>|&"):
                operator = token
            elif _executable_name(segment[index]) == "tee" and not token.startswith("-"):
                yield token


def _collect_heredoc_written_scripts(
    command: str, cwd: "Optional[str] | Dirs", written: Optional[dict[Path, list[str]]], kind: "TextKind" = "shell",
) -> dict[Path, list[str]]:
    """Add every body a heredoc in *command* writes to a path to *written*. The file does not exist
    yet when the guard runs, so a later ``bash P`` / ``systemd-run P`` can only be scanned through
    the body text (#148561). EVERY body is kept, not the last: the script may run between two
    writes (``>`` then run then overwrite) or hold several appended bodies (``>>``)."""
    from approval.detection.shell_heredoc import iter_heredoc_bodies

    written = {} if written is None else written
    cwds: "Optional[Dirs]" = None
    for unit, body in iter_heredoc_bodies(command):
        # The walk resolves a candidate under the `cd`s before it, so register the body under each.
        cwds = _shell_cwds(command, cwd, kind) if cwds is None else cwds
        for target in _heredoc_write_targets(unit):
            check_time()  # once more under every `cd`
            for path in dict.fromkeys(_resolve_terminal_script_path(target, base) for base in cwds):
                if path is None:
                    continue
                bodies = written.setdefault(_resolve_lenient(path), [])
                if body not in bodies:
                    bodies.append(body)
    return written


def _walk_candidates(
    command: str, shell_command: str, python_bodies: tuple[str, ...], masked_bodies: list[str],
    cwd: "Optional[str] | Dirs", executed: bool, soft: bool, kind: "TextKind",
) -> list[tuple[Path, bool, bool, bool]]:
    """``(path, executed, by_shell, soft)`` per referenced script: executed-view paths first, then
    paths only mentioned in masked bodies. *shell_command* is *command* with its inert heredoc bodies
    masked; *python_bodies* are the python ones and *masked_bodies* the same bodies without the paths
    they provably only read. A heredoc body written to a candidate path is that script's text (see
    the walk); a body that is only written stays documentation (#88336)."""
    body_cwds = _shell_cwds(shell_command, cwd, kind)
    candidates = [
        (path, executed, by_shell, soft)
        for path, by_shell in chain(
            _iter_referenced_shell_scripts(shell_command, cwd=cwd, kind=kind),
            _iter_referenced_shell_scripts("\n".join(masked_bodies), cwd=body_cwds, kind="not shell"))
    ]
    # t_94a8d819: `_references_at` drops an OVERSIZED file without the x bit, because the shell
    # cannot run it at command position. A python body is not shell: `exec(open(p).read())` runs
    # it whatever its mode, and the same body naming a 147 KB file is scanned (and refused on the
    # line cap). So a path a body still names after the
    # read-only mask is kept whatever its size, and one too large to scan fails closed below with
    # the refusal `bash <file>` gets. Not a literal the body only stats or hands to sqlite3.connect.
    kept = {candidate[0] for candidate in candidates}
    # The body runs in whichever directory the shell's `cd`s left it in; check under every one
    # of them, so neither the exemption nor the candidate is read in the wrong place (Prism
    # ecbd1c8f1080, round 2).
    for body, masked in zip(python_bodies, masked_bodies):
        if not _python_body_can_run(body):
            continue  # it only reads what it opens: a big log read as data is not the hazard
        unread_literals, other_literals = _python_literal_uses(body)

        def _keys(literals: set[str]) -> set[str]:
            return {
                _same_file_key(resolved) for resolved in (
                    _resolve_terminal_script_path(literal, body_cwd)
                    for literal in literals for body_cwd in body_cwds
                ) if resolved is not None
            }

        # By file, not spelling: `os.stat('/w/big')` must not exempt `open('./big')`.
        unread = _keys(unread_literals) - _keys(other_literals)
        for path, by_shell in _iter_referenced_shell_scripts(
                masked, cwd=body_cwds, keep_oversized=True, kind="not shell"):
            if path not in kept and _same_file_key(path) not in unread:
                kept.add(path)
                candidates.append((path, executed, by_shell, soft))
    if shell_command != command:
        # Fork: a path `mask_read_only_python_paths` removed is a file the body provably only
        # READS as data (#1017/#1348) — its contents are never executed, so it is not even a
        # mention. Everything else named in the raw command stays a mention candidate.
        masked_away: set = set()
        for body, masked in zip(python_bodies, masked_bodies):
            if masked != body:
                masked_away |= (
                    {path for path, _ in _iter_referenced_shell_scripts(body, cwd=cwd, kind="not shell")}
                    - {path for path, _ in _iter_referenced_shell_scripts(masked, cwd=cwd, kind="not shell")}
                )
        candidates += [
            (path, False, by_shell, False)
            for path, by_shell in _iter_referenced_shell_scripts(command, cwd=cwd, kind="not shell")
            if path not in masked_away
        ]
    return candidates


# How thoroughly a path has been checked: a later reference needing a stronger check rescans it, so
# a mention, a soft reference from non-shell code, or an interpreter-semantics run never stands in
# for a real run (or a shell run) of the file.
_CHECKED_AS_MENTION, _CHECKED_AS_SOFT, _CHECKED_AS_RUN, _CHECKED_AS_SHELL = 0, 1, 2, 3


def _claim_visit(visited: dict, key: object, need: int) -> bool:
    """Record a check of *key* at level *need*; False when an equal or stronger check covered it."""
    if visited.get(key, -1) >= need:
        return False
    visited[key] = need
    return True


def _pending_written_bodies(
    written: dict[Path, list[str]], checked: dict, resolved: Path, need: int,
) -> list[str]:
    """Bodies written to *resolved* not yet scanned at level *need*. Bodies are kept (never consumed),
    so a mention's scan cannot stand in for a later run's stronger one."""
    return [body for body in written.get(resolved, []) if _claim_visit(checked, (resolved, body), need)]


# --- referenced-script reading ----------------------------------------------------------------

_READER_REASONS = {
    script_reader.REASON_SIZE: f"is larger than the scan cap ({_MAX_REFERENCED_SCRIPT_BYTES} bytes) or the remaining walk budget",
    script_reader.REASON_SPECIAL: "is not a regular file (a device, FIFO or socket)",
    script_reader.REASON_CLOUD: "lives on a cloud-synced path (iCloud Drive / ~/Library/CloudStorage) that the guard refuses to open",
}


def _reader_refusal(path: Path, code: bytes) -> str:
    """Why the reader refused *path*; a size refusal also says how large the file is."""
    reason = f"`{path}` {_READER_REASONS[code]}"
    if code == script_reader.REASON_SIZE:
        try:
            reason += f": it is {os.stat(path).st_size} bytes"
        except OSError:
            pass
    return reason


def _reader_argv(path: Path, byte_limit: int) -> list[str]:
    """The reader process's command line (tests swap it for a child that misbehaves)."""
    return [sys.executable, "-I", "-S", "-B", script_reader.__file__, str(path), str(byte_limit)]


def _read_referenced_script(
    path: Path, *, max_bytes: Optional[int] = None
) -> tuple[Optional[str], bool]:
    """``(text, unsafe)`` for *path*; see :func:`_read_referenced_script_checked`."""
    text, unsafe, _reason = _read_referenced_script_checked(path, max_bytes=max_bytes)
    return text, unsafe


def _read_referenced_script_checked(
    path: Path, *, max_bytes: Optional[int] = None, budget: Optional[_LifecycleScanBudget] = None,
) -> tuple[Optional[str], bool, Optional[str]]:
    """``(text, unsafe, reason)``. Cloud paths and live SQLite paths are refused without being
    opened; missing paths and directories are nothing to scan; anything else is read by a reader
    process under a per-read time limit. *reason* names why an unsafe read was refused."""
    from hermes_cli.sqlite_safe_read import has_live_connection

    try:
        if _on_cloud_path(path):
            return None, True, f"`{path}` {_READER_REASONS[script_reader.REASON_CLOUD]}"
        if has_live_connection(path):
            return None, True, f"`{path}` is a SQLite database open in this gateway process"
        # Avoid spawning a reader for missing paths or directories. The reader still checks its
        # actual descriptor: the path can change between here and open().
        try:
            metadata = path.stat()
        except (FileNotFoundError, NotADirectoryError):
            return None, False, None
        except OSError:
            metadata = None  # Let the reader try; a metadata lookup and an open can differ.
    except ValueError:
        return None, False, None  # Invalid paths (including embedded NULs) are not scripts.
    if metadata is not None and stat.S_ISDIR(metadata.st_mode):
        return None, False, None
    return _read_referenced_script_isolated(path, max_bytes=max_bytes, budget=budget)


def _reader_failed(budget: Optional[_LifecycleScanBudget], reason: str) -> tuple[None, bool, str]:
    """The result of a read the reader process could not complete, counted on the walk's budget."""
    if budget is not None:
        budget.failed_reads += 1
    return None, True, reason


def _read_referenced_script_isolated(
    path: Path, *, max_bytes: Optional[int] = None, budget: Optional[_LifecycleScanBudget] = None,
) -> tuple[Optional[str], bool, Optional[str]]:
    """Read *path* in a reader process (``cron/script_reader.py``). A point-in-time registry check
    is not enough for an in-process open/read/close: a connection opened during the read would lose
    its POSIX locks at our close. The child's close cannot touch this process's locks, and no
    stalled file syscall holds the shared registry lock. The result is the child's stdout; its exit
    status is never trusted (see the reader's docstring)."""
    from hermes_cli._subprocess_compat import bounded_probe_run

    timed_out = f"`{path}` could not be read within the {_WORKER_TIMEOUT_S:g} s scan time limit"
    try:
        result = bounded_probe_run(
            _reader_argv(path, _capped_read_limit(max_bytes)), timeout=_WORKER_TIMEOUT_S, text=False,
            raise_on_spawn_failure=True,
        )
    except Exception:
        # Deliberate catch-all: any spawn failure, not only OSError, must fail closed.
        logger.warning("lifecycle guard could not start its script reader", exc_info=True)
        return _reader_failed(budget, f"`{path}` could not be checked: the guard's reader process failed to start")
    if result is None:
        return _reader_failed(budget, timed_out)
    output = result.stdout or b""
    if not output.endswith(script_reader.END):
        return _reader_failed(budget, f"`{path}` could not be checked: the guard's reader process failed")
    tag, payload = output[:1], output[1:-1]
    if tag == script_reader.TEXT:
        return payload.decode("utf-8", errors="replace"), False, None
    if tag == script_reader.SKIP and not payload:
        return None, False, None
    if tag == script_reader.UNSAFE and payload in _READER_REASONS:
        return None, True, _reader_refusal(path, payload)
    return _reader_failed(budget, f"`{path}` could not be checked: the guard's reader process failed")


def _sanitize_remote_script_text(
    text: Optional[str], *, max_bytes: Optional[int] = None
) -> tuple[Optional[str], bool]:
    """Apply the local-read contract to text from a ``read_remote_script`` callback.

    The recursion boundary must not trust its callbacks: any backend (SSH,
    Modal, Daytona, or a future one) can hand back raw binary bytes decoded
    as text, or arbitrarily large output. Mirror
    ``_read_referenced_script``'s semantics exactly — NUL bytes mean binary
    (nothing to scan, checked first, #77703), oversized text fails closed
    like an oversized local file (#76762) — so remote and local reads can
    never diverge again. The size check re-encodes to compare *bytes*
    (matching the local read and the ``head -c`` wire bound): a >1 MiB
    multibyte file truncated at the byte cap decodes to fewer characters
    than bytes, and a character-count check would scan the truncated text
    instead of failing closed. Enforced here rather than inside each
    callback so the guarantee holds for every callback, not just the ones
    we hardened.
    """
    if not text:
        return None, False
    if "\x00" in text:
        return None, False
    byte_limit = _capped_read_limit(max_bytes)
    if len(text.encode("utf-8", errors="replace")) > byte_limit:
        return None, True
    return text, False


# Whole-body allowlist for ``lifecycle_read_only_bodies.mask_read_only_python_paths``. A deny-list of
# rebinding shapes cannot close "a spelling is not an identity": a trusted
# object can be mutated IN PLACE through a Load-context call that binds
# nothing. So the mask is granted only when every node of the body is
# recognised; anything else keeps the conservative shell-reference scan.
#
# Soundness argument: with no class/def/lambda, no dunder access, no
# reflective builtins, no import beyond json/subprocess/pathlib.Path, imported
# names loaded ONLY as the callee of an allowlisted call, and callback keywords
# limited to constants/pure data builtins, every value in the body is a
# built-in data value (str/list/dict/set/file/CompletedProcess), so the
# allowlisted methods below are data operations and cannot reach or replace a
# callable the loop recognizer trusts.
_MASK_SAFE_NODE_TYPES = (
    ast.Module, ast.Import, ast.ImportFrom, ast.alias,
    ast.Assign, ast.AugAssign, ast.Expr, ast.For, ast.If, ast.Try,
    ast.ExceptHandler, ast.Continue, ast.Break, ast.Pass, ast.With, ast.withitem,
    ast.Name, ast.Load, ast.Store, ast.Constant, ast.Attribute,
    ast.Subscript, ast.Slice, ast.Call, ast.keyword,
    ast.List, ast.Tuple, ast.Dict, ast.Set,
    ast.JoinedStr, ast.FormattedValue,
    ast.BoolOp, ast.BinOp, ast.UnaryOp, ast.Compare, ast.IfExp,
    ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp, ast.comprehension,
    ast.boolop, ast.operator, ast.unaryop, ast.cmpop,
)
_MASK_SAFE_MODULES = frozenset({"json", "re", "subprocess"})
# t_bb509376: `json.load(fp)` only calls `fp.read()` (its hooks are callback keywords, held to
# constants below), and the `re` searches return str/Match data. 18 of the 22 "text at depth 1"
# refusals in 24 h to 11-22 12:20 PT were `d = json.load(open(<spillover>.txt))` bodies, 13 of
# them with `import json,re`; the 100-314 KB single-line spillover JSON then hit the 64 KiB
# longest-line cap as a "script". Not `re.sub`/`re.subn` (the repl may be a callable) and not
# `re.compile` (its Pattern methods are not data methods here).
_MASK_SAFE_MODULE_CALLS = frozenset({
    ("json", "loads"), ("json", "load"), ("json", "dumps"), ("json", "dump"), ("subprocess", "run"),
    ("re", "search"), ("re", "match"), ("re", "fullmatch"), ("re", "finditer"), ("re", "findall"),
    ("re", "split"), ("re", "escape"),
})
# `re.M` etc.: an int flag, the one non-call load of an imported module the mask allows.
_MASK_SAFE_MODULE_CONSTANTS = frozenset(
    ("re", flag) for flag in ("I", "M", "S", "X", "A", "IGNORECASE", "MULTILINE", "DOTALL", "VERBOSE", "ASCII")
)
# `open(<literal>, <mode>)`: reading is data; WRITING is data too (a review's JSON built in a
# python heredoc and written to a file, Apollo r1 on t_4fded0bd) UNLESS the written path is
# named again in the surrounding shell text, where a later segment could execute it -- the
# caller (`_contains_unsafe_gateway_action`) keeps the body visible in that case.
_MASK_OPEN_READ_MODES = frozenset({"r", "rb", "rt"})
_MASK_OPEN_WRITE_MODES = frozenset({"w", "wt", "a", "at", "x", "xt"})
_MASK_SAFE_BUILTINS = frozenset({
    "open", "reversed", "len", "print", "set", "list", "dict", "tuple",
    "sorted", "str", "int", "float", "bool", "min", "max", "sum", "abs",
    "round", "enumerate", "range", "zip", "any", "all", "isinstance",
})
_MASK_SAFE_EXCEPTIONS = frozenset({
    "Exception", "ValueError", "KeyError", "TypeError", "IndexError",
    "AttributeError", "OSError", "FileNotFoundError", "UnicodeDecodeError",
})
_MASK_SAFE_METHODS = frozenset({
    "read", "read_text", "read_bytes", "splitlines", "split", "rsplit",
    "strip", "lstrip", "rstrip", "lower", "upper", "startswith", "endswith",
    "replace", "join", "get", "items", "keys", "values", "add", "append",
    "extend", "count", "find", "encode", "decode", "isdigit", "write",
    # re.Match accessors (t_bb509376): return str/int/tuple data.
    "group", "groups", "start", "end", "span",
})
_MASK_SUBPROCESS_KEYWORDS = frozenset({"capture_output", "text", "check", "timeout", "encoding", "errors"})
# Keywords whose value is CALLED by the callee (sorted/min/max key, json hooks,
# print file=). Allowed values: a constant or one of the pure data builtins.
_MASK_CALLBACK_KEYWORDS = frozenset({
    "key", "default", "cls", "object_hook", "object_pairs_hook",
    "parse_float", "parse_int", "parse_constant", "file", "opener",
})
_MASK_PURE_CALLBACKS = frozenset({
    "len", "str", "int", "float", "bool", "abs", "round", "sorted",
    "list", "tuple", "set", "dict", "min", "max", "sum",
})
_MASK_FORBIDDEN_NAMES = frozenset({
    "sys", "builtins", "importlib", "types", "object", "type", "os",
    "getattr", "setattr", "delattr", "exec", "eval", "compile",
    "globals", "locals", "vars", "__import__", "__builtins__",
})


def _is_dunder(name: str) -> bool:
    return name.startswith("__") and name.endswith("__")


def _python_body_is_mask_safe(tree: ast.AST) -> bool:
    """Return True only when EVERY node of *tree* is in the enumerated safe set."""
    statements = list(getattr(tree, "body", ()))
    # The extracted heredoc range ends with its delimiter line (``PY``/``EOF``),
    # which parses as a trailing bare-name expression. Python never sees it
    # (the shell consumes the delimiter), and a bare name load calls nothing.
    if (statements and isinstance(statements[-1], ast.Expr)
            and isinstance(statements[-1].value, ast.Name)
            and not _is_dunder(statements[-1].value.id)
            and statements[-1].value.id not in _MASK_FORBIDDEN_NAMES):
        tree = ast.Module(body=statements[:-1], type_ignores=[])
    imported: set[str] = set()
    bound: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, _MASK_SAFE_NODE_TYPES):
            return False
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name not in _MASK_SAFE_MODULES or alias.asname is not None:
                    return False
                imported.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.module != "pathlib" or node.level or any(
                alias.name != "Path" or alias.asname is not None for alias in node.names
            ):
                return False  # also refuses ``from x import *``
            imported.add("Path")
        elif isinstance(node, ast.ExceptHandler) and node.name is not None:
            bound.add(node.name)
        elif isinstance(node, ast.With):
            # `with open(<literal>) as f:` only: `__enter__` on a file handle returns the handle.
            # Any other context expression could run arbitrary enter/exit code.
            for item in node.items:
                ctx = item.context_expr
                if not (isinstance(ctx, ast.Call) and isinstance(ctx.func, ast.Name)
                        and ctx.func.id == "open"):
                    return False
                if item.optional_vars is not None and not isinstance(item.optional_vars, ast.Name):
                    return False
        elif isinstance(node, ast.Name):
            if _is_dunder(node.id) or node.id in _MASK_FORBIDDEN_NAMES:
                return False
            if isinstance(node.ctx, ast.Store):
                bound.add(node.id)
        elif isinstance(node, ast.Attribute):
            if _is_dunder(node.attr) or not isinstance(node.ctx, ast.Load):
                return False
        elif isinstance(node, ast.Subscript):
            if not isinstance(node.ctx, ast.Load):
                return False
    protected = _MASK_SAFE_BUILTINS | _MASK_SAFE_EXCEPTIONS | _MASK_SAFE_MODULES | {"Path"}
    if bound & protected:
        return False
    known = bound | imported | _MASK_SAFE_BUILTINS | _MASK_SAFE_EXCEPTIONS
    # An imported name may be loaded ONLY as the callee of an allowlisted call:
    # ``Path(...)`` or the receiver of ``json.loads``/``json.dumps``/
    # ``subprocess.run``. Anywhere else it leaks a callable as a value
    # (``sorted(out, key=subprocess.os.system)``, ``s = subprocess``).
    callee_uses: set[int] = set()
    for node in ast.walk(tree):
        if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                and isinstance(node.ctx, ast.Load)
                and (node.value.id, node.attr) in _MASK_SAFE_MODULE_CONSTANTS):
            callee_uses.add(id(node.value))
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name) and func.id == "Path":
            callee_uses.add(id(func))
        elif (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)
              and (func.value.id, func.attr) in _MASK_SAFE_MODULE_CALLS):
            callee_uses.add(id(func.value))
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id not in known:
            return False
        if (isinstance(node, ast.Name) and node.id in imported
                and id(node) not in callee_uses):
            return False
        if not isinstance(node, ast.Call):
            continue
        # Every call's keywords: no ``**`` splat, and a callback keyword gets a
        # constant or a pure data builtin, never a callable reference.
        for kw in node.keywords:
            if kw.arg is None:
                return False
            if kw.arg in _MASK_CALLBACK_KEYWORDS and not (
                isinstance(kw.value, ast.Constant)
                or (isinstance(kw.value, ast.Name) and kw.value.id in _MASK_PURE_CALLBACKS)
            ):
                return False
        func = node.func
        if isinstance(func, ast.Name):
            if func.id == "Path":
                if "Path" not in imported:
                    return False
            elif func.id not in _MASK_SAFE_BUILTINS:
                return False
            if func.id == "open" and not (
                1 <= len(node.args) <= 2
                and all(
                    isinstance(arg, ast.Constant)
                    and arg.value in (_MASK_OPEN_READ_MODES | _MASK_OPEN_WRITE_MODES)
                    for arg in node.args[1:]
                )
                and all(kw.arg in {"encoding", "errors"} for kw in node.keywords)
            ):
                return False
            continue
        if not isinstance(func, ast.Attribute):
            return False
        receiver = func.value
        if isinstance(receiver, ast.Name) and receiver.id in imported:
            if (receiver.id, func.attr) not in _MASK_SAFE_MODULE_CALLS:
                return False
            if (receiver.id, func.attr) == ("subprocess", "run") and not (
                len(node.args) == 1
                and isinstance(node.args[0], (ast.List, ast.Tuple))
                and all(
                    isinstance(item, ast.Constant) and isinstance(item.value, str)
                    for item in node.args[0].elts
                )
                and all(
                    kw.arg in _MASK_SUBPROCESS_KEYWORDS and isinstance(kw.value, ast.Constant)
                    for kw in node.keywords
                )
            ):
                return False
            continue
        if func.attr not in _MASK_SAFE_METHODS or (func.attr == "replace" and len(node.args) < 2):
            return False  # `s.replace(old, new)` is text; with one argument it is `Path.replace`, which moves a file
        root = receiver
        while isinstance(root, (ast.Attribute, ast.Subscript)):
            root = root.value
        if isinstance(root, ast.Name) and root.id in imported:
            return False
    return True


def _python_written_paths(body: str) -> Optional[set[str]]:
    """Literal paths a (mask-safe) python body opens for WRITING; empty when none or unparsable.

    ``None`` when a writable ``open`` names its file through anything but a string literal
    (`p = "/tmp/x.sh"; open(p, "w")`): the destination is unknown, so it may be what the shell
    runs next (Prism e63acd19 on #1917, t_9c269c34)."""
    try:
        tree = parse_python(body)
    except SyntaxError:
        return set()
    out: set[str] = set()
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "open"
                and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant)
                and node.args[1].value in _MASK_OPEN_WRITE_MODES):
            if not (isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)):
                return None
            out.add(node.args[0].value)
    return out


# Files a shell reads on its own at startup (`bash -i`, a login shell, zsh): a write to one runs
# later without its path ever appearing in the command (Prism 52fa2744 on #1917, t_9c269c34).
_SHELL_STARTUP_FILE_NAMES = frozenset({
    ".bashrc", ".bash_profile", ".bash_login", ".profile", ".bash_logout", ".zshrc", ".zshenv",
    ".zprofile", ".zlogin", ".zlogout", ".kshrc", ".shrc", ".envrc",
})


def _python_write_may_run(body: str, shell_only: str) -> bool:
    """A file the body WRITES may be executed: the shell text names it again, its path is not a
    literal, it is a shell startup file, or the body itself runs a process (`subprocess.run`
    after the write, Prism b963b1c8). Then the strings written are not data."""
    paths = _python_written_paths(body)
    if paths is None:
        return True
    if not paths:
        return False
    if re.search(r"\bsubprocess\s*\.\s*run\b", body):
        return True
    return any(
        p in shell_only or Path(p).name in shell_only or Path(p).name in _SHELL_STARTUP_FILE_NAMES
        or "/etc/profile" in p or "/etc/bash" in p or "/etc/zsh" in p
        for p in paths
    )


def _mask_python_data_strings(body: str) -> str:
    """In a mask-safe Python body (see ``_python_body_is_mask_safe``), replace every string
    constant with ``"data"`` EXCEPT the elements of a ``subprocess.run([...])`` argv list.

    A mask-safe body cannot reach a callable, so a string there is only ever printed, sliced,
    searched or written -- `print("systemctl --user disable --now x")` is prose. The argv list is
    the one allowlisted execution path and stays visible to the lifecycle scan. Anything the
    allowlist refuses keeps the whole body visible (fail closed).
    """
    # AST columns are UTF-8 BYTE offsets: splice the encoded body so a non-ASCII runbook line
    # (em dash, arrows) masks at the right place instead of failing closed (t_75fdedd4).
    try:
        tree = parse_python(body)
    except SyntaxError:
        return body
    if not _python_body_is_mask_safe(tree):
        return body
    raw = body.encode("utf-8")
    lines = raw.splitlines(keepends=True)
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))
    executed: set[int] = set()
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and (node.func.value.id, node.func.attr) == ("subprocess", "run")
                and node.args and isinstance(node.args[0], (ast.List, ast.Tuple))):
            executed.update(id(item) for item in node.args[0].elts)
    skip: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.JoinedStr, ast.FormattedValue)):
            skip.update(id(child) for child in ast.walk(node))
    spans = []
    for node in ast.walk(tree):
        if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                and id(node) not in executed and id(node) not in skip
                and node.end_lineno is not None and node.end_col_offset is not None):
            spans.append((offsets[node.lineno - 1] + node.col_offset,
                          offsets[node.end_lineno - 1] + node.end_col_offset))
    for start, end in sorted(spans, reverse=True):
        raw = raw[:start] + b'"data"' + raw[end:]
    return raw.decode("utf-8")


def _dotted_name(node: ast.AST) -> Optional[str]:
    """``os.path.getsize`` for that Attribute chain, ``None`` for anything else."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    parts.append(node.id)
    return ".".join(reversed(parts))


# t_94a8d819: calls that open a file without handing its bytes to the interpreter. A literal used
# only here names a file no python body runs, so an oversized one is not refused: the database of
# sqlite3.connect (#36a78f6a) and the stat family (`Path(p).stat().st_size`, #110422).
_PY_PATH_WRAPPERS = frozenset({"str", "Path", "os.path.expanduser"})
_PY_UNREAD_PATH_CALLS = frozenset({
    "sqlite3.connect", "os.stat", "os.lstat", "os.path.getsize", "os.path.getmtime",
    "os.path.exists", "os.path.isfile", "os.path.isdir", "os.path.islink",
})
_PY_UNREAD_PATH_METHODS = frozenset({"stat", "lstat", "exists", "is_file", "is_dir", "is_symlink"})


def _python_literal_uses(body: str) -> tuple[set[str], set[str]]:
    """``(unread, other)``: string literals *body* uses as the path of a call in
    ``_PY_UNREAD_PATH_CALLS`` or the receiver of a ``_PY_UNREAD_PATH_METHODS`` call (each optionally
    under ``_PY_PATH_WRAPPERS``), and literals it uses any other way. A literal can be in both.
    The caller compares them by the FILE they name, not the spelling (Prism ecbd1c8f1080).
    Unparseable body: no unread literals (fail closed)."""
    try:
        tree = parse_python(body)
    except (SyntaxError, ValueError):
        return set(), set()
    parent = {id(child): node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    unread: set[str] = set()
    other: set[str] = set()
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
            continue
        use = node
        up = parent.get(id(use))
        while (isinstance(up, ast.Call) and up.args and up.args[0] is use and len(up.args) == 1
               and not up.keywords and _dotted_name(up.func) in _PY_PATH_WRAPPERS):
            use, up = up, parent.get(id(up))
        is_unread = (
            isinstance(up, ast.Call) and up.args and up.args[0] is use
            and _dotted_name(up.func) in _PY_UNREAD_PATH_CALLS
        ) or (
            isinstance(up, ast.Attribute) and up.value is use and up.attr in _PY_UNREAD_PATH_METHODS
            and isinstance(parent.get(id(up)), ast.Call) and parent[id(up)].func is up
        )
        (unread if is_unread else other).add(node.value)
    return unread, other


# t_94a8d819 (operator round): what lets a python body RUN a file or hand it to something that
# does. A body with none of these only reads what it opens, so a file too large to scan is not
# refused: reading a big log as data is not the hazard this guard exists for.
_PY_RUNNER_MODULES = frozenset({"subprocess", "runpy", "importlib", "pty", "pickle", "code", "builtins"})
_PY_RUNNER_BUILTINS = frozenset({"exec", "eval", "compile", "__import__", "getattr", "__builtins__"})
_PY_RUNNER_ATTRS = frozenset({"create_subprocess_exec", "create_subprocess_shell"})


def _is_os_runner(name: str) -> bool:
    return name in {"system", "popen", "startfile"} or name.startswith(("exec", "spawn", "posix_spawn"))


def _python_body_can_run(body: str) -> bool:
    """True when *body* can execute a file or pass it to a process: exec/eval/compile/getattr,
    runpy, importlib, subprocess, pty, pickle, os.system/popen/exec*/spawn*, asyncio subprocesses.
    An aliased ``os`` or an unparseable body: True (fail closed)."""
    try:
        tree = parse_python(body)
    except (SyntaxError, ValueError):
        return True
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(alias.name.split(".")[0] in _PY_RUNNER_MODULES
                   or (alias.name == "os" and alias.asname is not None) for alias in node.names):
                return True
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module.split(".")[0] in _PY_RUNNER_MODULES or any(
                (module == "os" and _is_os_runner(alias.name)) or alias.name in _PY_RUNNER_ATTRS
                for alias in node.names
            ):
                return True
        elif isinstance(node, ast.Name):
            if node.id in _PY_RUNNER_BUILTINS:
                return True
        elif isinstance(node, ast.Attribute):
            if node.attr in _PY_RUNNER_ATTRS or (
                isinstance(node.value, ast.Name) and node.value.id == "os" and _is_os_runner(node.attr)
            ):
                return True
    return False


def _same_file_key(path: Path) -> str:
    """One key per file however it is spelled: ``./x``, ``a/../x`` and a symlink to x agree."""
    try:
        return os.path.realpath(path)
    except (OSError, ValueError):
        return str(path)


def _read_walk_candidate(
    script_path: Path, candidate_executed: bool, budget: _LifecycleScanBudget,
    read_remote_script: Optional[_ReadRemoteScriptFn], depth: int, read_as_data: bool = False,
    soft: bool = False,
) -> tuple[Optional[str], Optional[bool]]:
    """``(text, stop)`` for one walk candidate (*read_as_data*: only a python heredoc body named it). *stop* None: use *text* (None = nothing to scan);
    True/False: the walk's verdict on a refusal or exhausted budget (False ends the mention walk)."""
    if not budget.charge_path():
        if candidate_executed:
            return None, _budget_exhausted(budget, "paths", depth)
        return None, False
    # Never read more than the walk can still afford to tokenize; a file larger than the
    # remainder fails closed exactly like an oversized one.
    failed_before = budget.failed_reads
    script_text, unsafe, reason = _read_referenced_script_checked(
        script_path, max_bytes=budget.bytes_remaining, budget=budget)
    if unsafe:
        if _unsafe_read_refuses(budget, failed_before, candidate_executed):
            reason = reason or f"`{script_path}` could not be read"
            if "scan cap" in reason:
                reason += (f"; {_TEXT_CAP_WAY_THROUGH}" if read_as_data else "") + f". {_DATA_FILE_HINT}"
            return None, _refuse_unreadable(budget, script_path, reason)
        return None, None
    if script_text is None and read_remote_script is not None:
        # Local path missing; the remote backend's output crosses the same trust boundary as a
        # local read — sanitize identically (binary skip + size fail-closed).
        if not budget.charge_remote_read():
            # Fork: a path named by a script that runs refuses here even when that script is not
            # shell (*soft*); past the cap nothing it names on the backend has been looked at.
            if candidate_executed or soft:
                return None, _budget_exhausted(budget, "remote reads", depth)
            return None, False
        script_text, unsafe = _sanitize_remote_script_text(
            read_remote_script(str(script_path)), max_bytes=budget.bytes_remaining
        )
        if unsafe:
            if candidate_executed:
                return None, _refuse_unreadable(
                    budget, script_path,
                    f"`{script_path}` read from the backend exceeds the scan cap "
                    f"({_MAX_REFERENCED_SCRIPT_BYTES} bytes) or the remaining walk budget",
                )
            return None, None
    return script_text, None


# --- recursive walk ---------------------------------------------------------------------------

def _unsafe_read_refuses(budget: _LifecycleScanBudget, failed_before: int, executed: bool) -> bool:
    """Whether an unsafe read refuses the command: always for a script the command runs; for a
    mention only when the reader process failed (other unreadable mentions, such as oversized or
    special files, stay "nothing to scan", as on main)."""
    return executed or budget.failed_reads > failed_before


def _scan_written_bodies(
    bodies: list[str], recurse: Callable[..., bool], cwd: "Optional[str] | Dirs", executed: bool,
) -> bool:
    """Scan the heredoc bodies written to one run path. Each body is one possible file version (an
    overwrite replaces the last); their concatenation is the file ``>>`` appends build. Joined
    overwrites can form a masked ``cat <<'DOC'`` around a command the file really runs, so the join
    is never scanned alone. A body is a substring of charged text (charge_text frees its first
    scan only); the join is new text, so it is charged like any other. A script built from large
    ``>>`` appends therefore costs about twice its size: one near half the walk budget fails
    closed on the budget refusal."""
    bodies = list(dict.fromkeys(filter(None, bodies)))
    if any(recurse(body, cwd, executed, charge=False, kind="shell") for body in bodies):
        return True
    return len(bodies) > 1 and recurse("".join(bodies), cwd, executed, kind="shell")


def _contains_unsafe_gateway_action(
    command: str, *, cwd: "Optional[str] | Dirs", depth: int, visited: dict[Path, int], budget: _LifecycleScanBudget,
    read_remote_script: Optional[_ReadRemoteScriptFn] = None, executed: bool = True,
    source: Optional[Path] = None, read_as_data: bool = False,
    written: Optional[dict[Path, list[str]]] = None, charge: bool = True,
    gateway_pid: Optional[int] = None, soft_refs: bool = False, rescan: bool = False, output_runs: bool = False,
    kind: "TextKind" = "shell",
) -> bool:
    """``output_runs``: what *command* prints may be run by the text that called it. ``kind``: how its commands are
    read (``lifecycle_shell_walk``); text that no shell runs is always read as "not shell".
    ``source`` is the referenced file *command* was read from (None for command text);
    ``read_as_data`` says only a python heredoc body named it (the refusal's way through).
    ``executed=False`` means *command* is the content of a file that is only MENTIONED in inert
    (masked) text: it is still scanned for a literal lifecycle command, but "could not scan" (budget,
    depth, size, device, live SQLite, cloud) is "nothing to scan" there, never a block (#113944);
    a read the reader process cannot complete refuses even there.

    *written* maps paths to the heredoc bodies written to them anywhere in the walk so far. It is
    shared by every depth so a nested ``sh -c 'bash P'`` / ``systemd-run bash -c P`` payload still
    resolves P to the body its parent wrote. ``charge=False`` is only for such a body: it is a
    substring of text already charged, so its first scan is free and any repeat is charged.
    ``soft_refs=True`` marks *command* as non-shell code (a node/python script): the paths it names
    are soft references. A soft reference that cannot be read (size, device, budget) is nothing to
    scan, but a readable one that is shell text is checked as a run, PID check included."""
    # Charge BEFORE _direct_lifecycle_scan: every scan in it tokenizes with shlex.
    if not budget.charge_text(command, written_body=not charge, rescan=rescan):
        return _budget_exhausted(budget, "text", depth, source, read_as_data) if executed else False
    # Before the PID check: a kill payload it rescans (`sh -c 'bash P'`) resolves P to its written body.
    if soft_refs or not executed:  # `if "/x/y" in names` in a python or node script is not a command
        kind = "not shell"
    written = _collect_heredoc_written_scripts(command, cwd, written, kind)

    from approval.detection.shell_heredoc import inert_python_heredoc_bodies, strip_inert_heredoc_bodies
    from cron.lifecycle_read_only_bodies import (
        output_may_run, without_paths_only_read, without_read_only_python_bodies)

    output_runs = output_runs or output_may_run(command)

    def recurse(
        text: str, cwd: "Optional[str] | Dirs", executed: bool, charge: bool = True, soft_refs: bool = False,
        rescan: bool = False, source: Optional[Path] = None, read_as_data: bool = False, kind: "TextKind" = "shell",
    ) -> bool:
        unsafe = _contains_unsafe_gateway_action(
            text, cwd=cwd, depth=depth + 1, visited=visited, budget=budget,
            read_remote_script=read_remote_script, executed=executed, source=source,
            read_as_data=read_as_data, written=written,
            charge=charge, gateway_pid=gateway_pid, soft_refs=soft_refs, rescan=rescan,
            output_runs=output_runs, kind=kind,
        )
        budget.hit = budget.hit if source else quotable_hit(budget.hit, command)
        return unsafe

    # Scripts are read from this host first, also for a remote backend whose model cannot see them.
    quote_call = depth == 0 or budget.local_reads
    hit = _describe_direct_lifecycle_scan(command, quote_call, kind, cwd)
    if hit is not None:
        budget.hit = budget.hit or hit + ("" if depth == 0 else f" (in a referenced script, depth {depth})")
        return True
    if (
        executed and gateway_pid is not None
        and _targets_gateway_pid(command, gateway_pid, depth=depth, rescan=lambda text: recurse(text, cwd, True))
    ):
        budget.hit = budget.hit or f"a kill of this gateway's own PID {gateway_pid}"
        return True
    if depth >= _MAX_REFERENCED_SCRIPT_DEPTH:
        return executed

    # Python stdin is executable Python source, but not a sequence of shell
    # commands. Scan its lifecycle-shaped calls like a .py file, then exclude
    # its path strings from the shell's referenced-script walk.
    python_bodies = inert_python_heredoc_bodies(command, semicolon_chain=True)
    shell_only = strip_inert_heredoc_bodies(command, python_semicolon_chain=True)
    for body in python_bodies:
        masked_body = _mask_python_data_strings(body)
        # a file the body WRITES and the shell text names again may be executed next: the
        # strings going into it are not data (write-then-run class, R6)
        if masked_body != body and _python_write_may_run(body, shell_only):
            masked_body = body
        hit = _describe_direct_lifecycle_scan(masked_body, quote_call, "not shell", cwd)
        if hit is not None:
            budget.hit = budget.hit or quotable_hit(hit + " (inside a python heredoc body)", command)
            return True
    # The walks below must see the same masked view `_direct_lifecycle_scan` sees (#110422): a
    # path or `sh -c` payload inside a provably-inert heredoc body is never shell-executed, and an
    # oversized data file mentioned there otherwise fails closed as a "script".
    walked = without_read_only_python_bodies(command) if depth == 0 else command
    python_bodies = inert_python_heredoc_bodies(walked, semicolon_chain=True)
    shell_command = strip_inert_heredoc_bodies(walked, python_semicolon_chain=True, keep_terminators=True)
    masked_bodies = without_paths_only_read(command, python_bodies, output_runs)

    for payload, payload_cwd in _iter_payloads(command, shell_command, cwd, kind):
        if recurse(payload, payload_cwd, executed):
            return True

    # Files the shell itself names; feeds only the refusal wording (read-as-data vs executed), so
    # it is computed after the payload walk and can never change a verdict (Apollo, #529).
    try:
        shell_named = {path for path, _ in _iter_referenced_shell_scripts(shell_command, cwd=cwd, kind=kind)}
    except Exception:
        shell_named = set()

    # Paths named only inside a masked body are still READ: an interpreter body that hands
    # `/x/restart.sh` to os.system() executes it. Only the fail-closed verdicts (cloud placeholder,
    # oversized/binary, budget) stay restricted to the executed view — a mere data mention must not
    # trip them. Executed candidates come first so a mention never starves a real script's budget.
    for script_path, candidate_executed, by_shell, soft in _walk_candidates(
        walked, shell_command, python_bodies, masked_bodies, cwd, executed and not soft_refs, soft_refs, kind,
    ):
        resolved = _resolve_lenient(script_path)
        named_as_data = script_path not in shell_named  # refusal wording only
        # A soft reference runs written bodies when any version looks like a script (see above): an
        # overwrite can turn a python-shebang file into shell text before the code runs it.
        body_run = candidate_executed or (
            soft and any(_soft_target_is_shell(resolved, body, written=True) for body in written.get(resolved, [])))
        bodies = _pending_written_bodies(written, budget.body_levels, resolved, int(body_run))
        if _scan_written_bodies(bodies, recurse, cwd, body_run):
            return True
        # Do not touch a FileProvider path even to discover whether the file is hydrated.
        if _on_cloud_path(script_path):
            if candidate_executed:
                return _refuse_unreadable(
                    budget, script_path, f"`{script_path}` {_READER_REASONS[script_reader.REASON_CLOUD]}")
            continue
        if candidate_executed:
            need = _CHECKED_AS_SHELL if by_shell else _CHECKED_AS_RUN
        else:
            need = _CHECKED_AS_SOFT if soft else _CHECKED_AS_MENTION
        if not _claim_visit(visited, resolved, need):
            continue
        # A stronger re-check of a file a mention already read re-walks that text: no second read,
        # and its first re-scan is free if that text passed its own first charge (see charge_text).
        script_text = budget.read_texts.get(resolved)
        rescan = script_text is not None
        if not rescan:
            if budget.local_reads and not os.path.lexists(script_path):
                continue  # most of the directories a command may run in do not hold the file: not a path to charge
            script_text, stop = _read_walk_candidate(
                script_path, candidate_executed, budget, read_remote_script, depth, named_as_data, soft)
            if stop is not None:
                if stop:
                    return True
                break  # remaining candidates are all soft references or mentions
            if not script_text:
                continue
            budget.read_texts[resolved] = script_text
        # Relative references inside a script resolve against that script's directory, not the cwd.
        # A shell launcher (`bash X`, `source X`) ignores X's shebang; a direct run follows it; a
        # file non-shell code names is read by its shebang, else its suffix. Shell text that runs
        # is checked as a run; in non-shell code every path is a soft reference.
        if by_shell:
            as_shell = True
        elif soft:
            as_shell = _soft_target_is_shell(resolved, script_text)
        else:
            as_shell = _interpreter_is_shell(script_text)
        run = candidate_executed or (soft and as_shell)
        if run and as_shell:
            visited[resolved] = _CHECKED_AS_SHELL
        if recurse(script_text, _resolve_script_directory(str(resolved)) or cwd, run,
                   rescan=rescan, soft_refs=(candidate_executed or soft) and not as_shell,
                   source=script_path, read_as_data=named_as_data, kind=_script_kind(resolved, script_text)):
            return True
    return False


def scan_gateway_lifecycle(
    command: str,
    *,
    cwd: Optional[str] = None,
    read_remote_script: Optional[_ReadRemoteScriptFn] = None,
    gateway_pid: Optional[int] = None,
    kind: "TextKind" = "shell",
) -> tuple[bool, Optional[str]]:
    """``(unsafe, refusal)``: *refusal* names a non-lifecycle reason the walk failed closed (budget,
    size, device, live SQLite, cloud, read time limit) so callers can tell the model; ``None`` when
    the verdict is a real lifecycle command or the command is allowed. *gateway_pid* additionally
    refuses executed literal-PID kills of that process; pass it only when the command runs in this
    PID namespace. :func:`scan_gateway_lifecycle_detail` adds WHICH token tripped it.

    Total by construction: this function returns a verdict for *every*
    input and never raises. The direct scans below are pure string
    operations; the referenced-script walk touches the filesystem, remote
    backends, and shlex on arbitrary decoded bytes, so it is best-effort
    defense-in-depth — any unexpected failure inside it is logged and
    treated as "walk found nothing" rather than crashing the caller.

    This is the contract #76762 established ("a guarded path must never
    crash the guard") enforced at the boundary instead of per-syscall: a
    guard crash propagates out of ``tools/terminal_tool.py`` and breaks
    every terminal command until the gateway restarts (#77780, #78256),
    which is strictly worse than either verdict.
    """
    unsafe, refusal, _hit = scan_gateway_lifecycle_detail(
        command, cwd=cwd, read_remote_script=read_remote_script, gateway_pid=gateway_pid, kind=kind,
    )
    return unsafe, refusal


def scan_gateway_lifecycle_detail(
    command: str,
    *,
    cwd: Optional[str] = None,
    read_remote_script: Optional[_ReadRemoteScriptFn] = None,
    read_remote_script_is_local: bool = False,
    gateway_pid: Optional[int] = None,
    kind: "TextKind" = "shell",
) -> tuple[bool, Optional[str], Optional[str]]:
    """``(unsafe, refusal, hit)``: :func:`scan_gateway_lifecycle` plus *hit*, a one-line
    description of the token and position that tripped the guard (``None`` when allowed or when
    the verdict is a non-lifecycle refusal). ``read_remote_script_is_local``: the callback reads
    the host filesystem in-process (local backend), so its reads are not charged to the
    roundtrip cap ``_MAX_LIFECYCLE_SCAN_REMOTE_READS``; every other cap still applies. A scan that uses
    up the CPU time of one approval check (``parser_budget.SCAN_CPU_SECONDS``) refuses."""
    return scan_within_limit(lambda: _scan_gateway_lifecycle(
        command, cwd, read_remote_script, read_remote_script_is_local, gateway_pid, kind))


def _scan_gateway_lifecycle(
    command: str, cwd: Optional[str], read_remote_script: Optional[_ReadRemoteScriptFn],
    read_remote_script_is_local: bool, gateway_pid: Optional[int], kind: "TextKind",
) -> tuple[bool, Optional[str], Optional[str]]:
    budget = _LifecycleScanBudget(local_reads=read_remote_script_is_local)
    try:
        # Includes the direct regex/submit scans at depth 0.
        unsafe = _contains_unsafe_gateway_action(
            command, cwd=cwd, depth=0, visited={}, budget=budget,
            read_remote_script=read_remote_script, gateway_pid=gateway_pid, kind=kind,
        )
        if not unsafe:
            return False, None, None
        return True, budget.refusal, None if budget.refusal else budget.hit
    except (ScanTimeExceeded, MemoryError, RecursionError):
        raise  # the weaker scans below must not answer for it
    except Exception:
        logger.warning(
            "lifecycle guard referenced-script walk failed; "
            "falling back to direct-scan verdict",
            exc_info=True,
        )
        # Pure string scans of the top-level command — cannot raise.
        try:
            hit = _describe_direct_lifecycle_scan(command, True, kind, cwd)
            if hit is None and gateway_pid is not None and _targets_gateway_pid(command, gateway_pid):
                hit = f"a kill of this gateway's own PID {gateway_pid}"
            return hit is not None, None, hit
        except (ScanTimeExceeded, MemoryError, RecursionError):
            raise
        except Exception:  # health: allow BLE001 -- moved as-is; the raw scan below is the last resort
            # The data-argument masker tokenizes arbitrary text; if even
            # that fails, fall to the raw regex + submit scan so the guard
            # stays total.
            hit = describe_gateway_lifecycle_command(command)
            if hit is None and contains_launchctl_submit_command(command):
                hit = f"`launchctl submit|bootstrap`{LAUNCHCTL_CALL_HIT}"
            return hit is not None, None, hit


def contains_gateway_lifecycle_command_or_referenced_script(
    command: str,
    *,
    cwd: Optional[str] = None,
    read_remote_script: Optional[_ReadRemoteScriptFn] = None,
) -> bool:
    """Detect lifecycle/submit commands, including bounded nested scripts (see
    ``scan_gateway_lifecycle`` for the contract)."""
    return scan_gateway_lifecycle(command, cwd=cwd, read_remote_script=read_remote_script)[0]


def _resolve_script_path(script_path: str) -> Optional[Path]:
    """Resolve a cron ``script`` value the same way the scheduler does.

    The scheduler (``cron.scheduler``) resolves a bare/relative script path
    under ``<HERMES_HOME>/scripts/`` and only accepts absolute paths as-is.
    We MUST mirror that here so the guard scans the file that will actually
    run — otherwise a job whose script lives at the scheduler's real location
    (``~/.hermes/scripts/restart.sh``) but is passed as the bare name
    ``restart.sh`` would read as a nonexistent relative path and silently
    scan prompt-only content, letting the command through.

    Returns ``None`` for values that cannot be a real path (NUL bytes,
    unexpandable ``~``) — the same ingestion contract as
    ``_expand_candidate_path``; such a value can never name a file the
    scheduler would execute, so there is nothing to scan.
    """
    from hermes_constants import get_hermes_home

    raw = _expand_candidate_path(script_path)
    if raw is None:
        return None
    if raw.is_absolute():
        return raw
    try:
        return get_hermes_home() / "scripts" / raw
    except RecursionError:
        raise
    except (RuntimeError, OSError):
        # get_hermes_home() falls back to Path.home(), which raises when
        # neither HERMES_HOME nor HOME is resolvable (launchd/systemd
        # environments) — same ingestion contract: nothing to scan.
        return None


def _read_script_for_scanning(script_path: str) -> tuple[str, Optional[str]]:
    """``(text, refusal)``: read a cron script with the bounded scanner. Non-regular/oversized/live
    SQLite inputs fail closed with a NAMED *refusal* (never a lifecycle-shaped verdict); missing or
    unreadable paths stay empty so scheduler validation reports them."""
    resolved = _resolve_script_path(script_path)
    if resolved is None:
        return "", None
    script_text, unsafe, reason = _read_referenced_script_checked(resolved)
    if unsafe:
        return "", reason
    return script_text or "", None


def _raise_out_of_room() -> None:
    raise GatewayLifecycleBlocked(
        "Blocked: the lifecycle guard ran out of memory or stack before it had read this cron job to the end. "
        "Try again, or use a smaller, simpler script.")


@refuse_without_room(_raise_out_of_room)
def check_gateway_lifecycle(
    prompt: Optional[str],
    script: Optional[str] = None,
) -> None:
    """Raise ``GatewayLifecycleBlocked`` if *prompt* or *script* contains a
    gateway-lifecycle command pattern.

    ``prompt`` is scanned directly.  ``script``, when supplied, is read from
    disk and concatenated for the scan.  Both are considered together so a
    job cannot slip through by splitting the command across the prompt and
    the script.

    Callers should let the exception propagate when they want the create to
    fail with a ``ValueError``-shaped error (the agent's ``cronjob`` tool
    surfaces this as a tool error; the CLI prints it in red and exits 1).
    """
    combined = prompt or ""
    python_script, script_text = False, ""
    refusal: Optional[str] = None
    if script:
        resolved_script = _resolve_script_path(script)
        if resolved_script is not None and _on_cloud_path(resolved_script):
            # Attribute the refusal correctly: the script is not known to
            # contain a lifecycle command — it lives on a cloud-synced
            # FileProvider path (iCloud Drive / ~/Library/CloudStorage)
            # that the guard refuses to open because an evicted
            # placeholder can hang preflight indefinitely (#88052).
            # Fail closed with the real reason instead of implying a
            # dangerous lifecycle command.
            raise GatewayLifecycleBlocked(
                "Blocked: the cron script lives on a cloud-synced path "
                "(iCloud Drive / ~/Library/CloudStorage). Opening an "
                "evicted FileProvider placeholder can hang the guard's "
                "preflight scan indefinitely, so it is refused without "
                "being read. Move the script to a local, non-cloud path "
                "(e.g. ~/.hermes/scripts/) and recreate the job."
            )
        python_script = resolved_script is not None and resolved_script.suffix == ".py"
        script_text, refusal = _read_script_for_scanning(script)
        if script_text:
            combined = f"{combined}\n{script_text}"

    if refusal:
        unsafe = True
    elif python_script:
        # Python is executed by the interpreter, never through a POSIX
        # shell: the shell-script reference walk is a false-positive
        # generator on Python sources (pathlib's "/" operator resolves to
        # the filesystem root and trips the regular-file check, blocking
        # every innocent .py cron script, #77131). The direct command
        # regex below still scans the full text, so a literal
        # `hermes gateway restart` embedded in a .py script is still
        # blocked. Non-regular/oversized script files fail closed above
        # (named refusal). The data-exemption masker tokenizes with shlex,
        # so it is charged against the walk budget (#78398).
        budget = _LifecycleScanBudget()
        if not budget.charge_text(combined):
            unsafe = _budget_exhausted(budget, "text", 0)
            refusal = budget.refusal
        else:
            unsafe, refusal, _hit = scan_within_limit(
                lambda: (_lifecycle_command_scan_with_data_exemption(combined), None, None))
    else:
        script_dir = _resolve_script_directory(script) if script else None
        # The prompt is prose for a model: a `command` it quotes does not run. The script does.
        unsafe, refusal = scan_gateway_lifecycle(combined, cwd=script_dir, kind="not shell")
        if not unsafe and script_text and _interpreter_is_shell(script_text):
            unsafe, refusal = scan_gateway_lifecycle(script_text, cwd=script_dir, kind="shell")
    if unsafe and refusal:
        raise GatewayLifecycleBlocked(
            f"Blocked: the lifecycle guard could not scan this cron job or referenced script: {refusal}. "
            "Nothing in the job is known to contain a gateway lifecycle command, but a script "
            "the job executes must be scannable (a regular text file under 1 MiB, at most 16384 "
            "lines, no line over 65,536 characters) before it can run."
        )
    if unsafe:
        raise GatewayLifecycleBlocked(
            "Blocked: cron job contains a gateway lifecycle command or persistent "
            "launchctl submit operation. This is blocked to prevent agent-driven "
            "SIGTERM-respawn loops under launchd/systemd supervision "
            "(#30719). Run `hermes gateway restart` from a shell outside "
            "the running gateway instead."
        )
