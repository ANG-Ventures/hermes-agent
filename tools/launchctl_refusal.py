"""What the supervised gateway says when it refuses ``launchctl submit`` / ``launchctl bootstrap``.

Wording only: ``cron.lifecycle_guard`` has already decided. The text names the reason and the form that
passes, so the model fixes its line instead of asking the owner to run it.
"""

import os
import re
import shlex
from typing import TYPE_CHECKING, Optional

from approval.detection.bounded_scan import scan_clock
from approval.detection.parser_budget import ScanTimeExceeded
from hermes_constants import get_default_hermes_root

if TYPE_CHECKING:
    from cron.lifecycle_shell_walk import Dirs

_BOOTSTRAP_FORM = (
    "launchctl bootstrap passes here when the guard can read the plist: write the uid and the full path out "
    "(no $VAR, no $(...)), with the plist already on disk from an earlier call, and not a gateway job. "
    "Example: `launchctl bootstrap gui/501 /Users/me/Library/LaunchAgents/com.example.job.plist`"
)
# The call as ``cron.lifecycle_guard`` quotes it (``LAUNCHCTL_CALL_HIT``).
_BOOTSTRAP_CALL_RE = re.compile(r"`(launchctl bootstrap .*)` as an executed launchctl call", re.DOTALL | re.IGNORECASE)
_OUTSIDE_SHELL = "Perform authorized LaunchAgent maintenance from a separate shell outside the gateway"


def launchctl_refusal(command: str, *, local_backend: bool, cwd: Optional[str] = None) -> str:
    """The refusal of *command*, run in *cwd*, whose own text holds a refused launchctl call."""
    verb, reason, gateway_job = _first_refused_within_limits(command, local_backend, cwd)
    if verb == "submit":
        return (
            "Blocked: launchctl submit is restricted inside a supervised gateway regardless of the job label, to "
            "prevent indirect gateway restart loops. This guard does not inspect the job's KeepAlive settings or "
            f"determine whether it is independent of Hermes. {_OUTSIDE_SHELL}, not by switching launchctl verbs "
            f"to bypass this rejection.{_detached_runner_route()}"
        )
    because = f": {reason}" if reason else ""
    outside = f" {_OUTSIDE_SHELL}." if gateway_job else ""
    return (
        f"Blocked: this launchctl {verb} is refused inside a supervised gateway{because}. "
        f"{_BOOTSTRAP_FORM}.{outside}{_detached_runner_route()}"
    )


def launchctl_in_script_hint(hit: str, *, local_backend: bool) -> str:
    """Added when the refused launchctl call is inside a script the command runs; *hit* quotes that call."""
    call = _BOOTSTRAP_CALL_RE.match(hit)
    reason = _first_refused_within_limits(call[1], local_backend)[1] if call else None
    because = f"The bootstrap is refused: {reason}. " if reason else ""
    return (
        f"{because}{_BOOTSTRAP_FORM}. The same holds inside a script; launchctl submit never passes."
        f"{_detached_runner_route()}"
    )


def _detached_runner_route() -> str:
    """The detached runner, only on an install that has it: it is an operator's script, not shipped with Hermes."""
    runner = get_default_hermes_root() / "scripts" / "detached-run.py"
    if not os.path.isfile(runner):  # False, not an error, for a directory this user cannot read
        return ""
    return (
        f" Sanctioned route: put the literal launchctl line in a script and queue it with {shlex.quote(str(runner))} <name> <script> "
        "(runs outside the gateway, reports once). Do not ask the user to run it."
    )


def _first_refused_within_limits(
    command: str, local_backend: bool, cwd: Optional[str] = None,
) -> tuple[str, Optional[str], bool]:
    """``_first_refused``; the wording is optional, the refusal is not, so a limit leaves the reason out."""
    try:
        with scan_clock():
            return _first_refused(command, local_backend, cwd)
    except (ScanTimeExceeded, MemoryError, RecursionError):
        return "submit/bootstrap", None, False


def _first_refused(command: str, local_backend: bool, cwd: Optional[str]) -> tuple[str, Optional[str], bool]:
    """(verb, reason, whether the reason is that the plist is a gateway job) of the first refused call.

    The guard reads the plist on this host. Without *local_backend* the model cannot, so a reason that
    rests on the file is left out."""
    from cron.lifecycle_guard import _shell_cwds, refused_launchctl_arguments

    # None: the plist was written between the decision and this second look.
    verb, *arguments = next(refused_launchctl_arguments(command, cwd=cwd), None) or ("",)
    if not verb:
        return "bootstrap", None, False
    if verb.lower() == "submit":
        return "submit", None, False
    reason = _unreadable_argument_reason(arguments)
    if reason is None and local_backend:
        reason = _unreadable_plist_reason(arguments, _shell_cwds(command, cwd))
    if reason or not local_backend:
        return "bootstrap", reason, False
    return "bootstrap", _gateway_job_reason(arguments, _shell_cwds(command, cwd)), True


def _unreadable_argument_reason(arguments: list[str]) -> Optional[str]:
    from cron.lifecycle_guard import _UNEXPANDED_SHELL_VALUE_RE

    for argument in arguments:
        if _UNEXPANDED_SHELL_VALUE_RE.search(argument):
            return f"`{argument}` is a variable or a command substitution, which the guard cannot read"
    if not any(argument.lower().endswith(".plist") for argument in arguments):
        return "it names no .plist file"
    return None


def _unreadable_plist_reason(arguments: list[str], dirs: "Dirs") -> Optional[str]:
    from cron.lifecycle_guard import _read_plist_label_payload, plist_candidates

    for plist in arguments:
        if not plist.lower().endswith(".plist"):
            continue
        paths = plist_candidates(plist, dirs)
        if not paths or any(_read_plist_label_payload(path) is None for path in paths):
            return f"`{plist}` is not on disk yet, or is not a readable plist"
    return None


def _gateway_job_reason(arguments: list[str], dirs: "Dirs") -> Optional[str]:
    """Which part of a readable plist makes it a gateway job (``_plist_declares_gateway_job``)."""
    from cron.lifecycle_guard import (
        _LAUNCHD_GATEWAY_LABEL_RE,
        _normalize_service_name,
        _plist_declares_gateway_job,
        _plist_program_tokens,
        _read_plist_label_payload,
        plist_candidates,
        scan_gateway_lifecycle_detail,
    )
    from cron.lifecycle_substitutions import quotable_hit

    for plist, path in [
            (plist, path) for plist in arguments if plist.lower().endswith(".plist")
            for path in plist_candidates(plist, dirs)]:
        payload = _read_plist_label_payload(path)
        if payload is None or not _plist_declares_gateway_job(payload):
            continue
        label = payload.get("Label")
        if not isinstance(label, str) or not label.strip():
            return f"`{plist}` has no Label"
        if _LAUNCHD_GATEWAY_LABEL_RE.fullmatch(_normalize_service_name(label)):
            return f"`{plist}` is a gateway job (Label {label})"
        tokens = _plist_program_tokens(payload)
        for text in (*tokens, " ".join(tokens)):
            unsafe, refusal, hit = scan_gateway_lifecycle_detail(text, read_remote_script_is_local=True)
            if unsafe and hit:
                # One argument is read at a time: the secret's mark can be in another one, or elsewhere in the plist.
                # The quoted form keeps a password of several words in one piece.
                hit = quotable_hit(hit, f"{payload}\n{' '.join(tokens)}\n{shlex.join(tokens)}")
                return f"the program of `{plist}` holds a gateway lifecycle command, {hit}"
            if unsafe and refusal:
                return f"the program of `{plist}` could not be scanned: {refusal}"
        return f"the program of `{plist}` is a Hermes gateway or loads one"
    return None
