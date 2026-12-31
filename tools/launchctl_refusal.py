"""What the supervised gateway says when it refuses ``launchctl submit`` / ``launchctl bootstrap``.

Wording only: ``cron.lifecycle_guard`` has already decided. The text names the reason and the form that
passes, so the model fixes its line instead of asking the owner to run it.
"""

from typing import Optional

from approval.detection.bounded_scan import scan_clock
from approval.detection.parser_budget import ScanTimeExceeded
from hermes_constants import get_default_hermes_root

_BOOTSTRAP_FORM = (
    "launchctl bootstrap passes here when the guard can read the plist: write the uid and the full path out "
    "(no $VAR, no $(...)), with the plist already on disk from an earlier call, and not a gateway job. "
    "Example: `launchctl bootstrap gui/501 /Users/me/Library/LaunchAgents/com.example.job.plist`"
)
_OUTSIDE_SHELL = "Perform authorized LaunchAgent maintenance from a separate shell outside the gateway"


def launchctl_refusal(command: str) -> str:
    """The refusal of *command*, whose own text holds a refused launchctl call."""
    try:
        with scan_clock():
            verb, reason, gateway_job = _first_refused(command)
    except (ScanTimeExceeded, MemoryError, RecursionError):
        verb, reason, gateway_job = "bootstrap", None, False  # the wording is optional, the refusal is not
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
        f"Blocked: this launchctl bootstrap is refused inside a supervised gateway{because}. "
        f"{_BOOTSTRAP_FORM}.{outside}{_detached_runner_route()}"
    )


def launchctl_in_script_hint() -> str:
    """Added when the refused launchctl call is inside a script the command runs."""
    return f"{_BOOTSTRAP_FORM}. The same holds inside a script; launchctl submit never passes.{_detached_runner_route()}"


def _detached_runner_route() -> str:
    """The detached runner, only on an install that has it: it is an operator's script, not shipped with Hermes."""
    runner = get_default_hermes_root() / "scripts" / "detached-run.py"
    if not runner.is_file():
        return ""
    return (
        f" Sanctioned route: put the literal launchctl line in a script and queue it with {runner} <name> <script> "
        "(runs outside the gateway, reports once). Do not ask the user to run it."
    )


def _first_refused(command: str) -> tuple[str, Optional[str], bool]:
    """(verb, reason, whether the reason is that the plist is a gateway job) of the first refused call."""
    from cron.lifecycle_guard import refused_launchctl_arguments

    # None: the plist was written between the decision and this second look.
    verb, *arguments = next(refused_launchctl_arguments(command), None) or ("",)
    if not verb:
        return "bootstrap", None, False
    if verb.lower() == "submit":
        return "submit", None, False
    unreadable = _unreadable_reason(arguments)
    if unreadable:
        return "bootstrap", unreadable, False
    return "bootstrap", _gateway_job_reason(arguments), True


def _unreadable_reason(arguments: list[str]) -> Optional[str]:
    from cron.lifecycle_guard import _UNEXPANDED_SHELL_VALUE_RE, _expand_candidate_path, _read_plist_label_payload

    for argument in arguments:
        # The tokenizer cuts an unquoted `gui/$(id -u)` at the parenthesis, which leaves `gui/$`.
        if _UNEXPANDED_SHELL_VALUE_RE.search(argument) or argument.endswith("$"):
            return f"`{argument}` is a variable or a command substitution, which the guard cannot read"
    plists = [argument for argument in arguments if argument.lower().endswith(".plist")]
    if not plists:
        return "it names no .plist file"
    for plist in plists:
        path = _expand_candidate_path(plist)
        if path is None or _read_plist_label_payload(path) is None:
            return f"`{plist}` is not on disk yet, or is not a readable plist"
    return None


def _gateway_job_reason(arguments: list[str]) -> Optional[str]:
    """Which part of a readable plist makes it a gateway job (``_plist_declares_gateway_job``)."""
    from cron.lifecycle_guard import (
        _LAUNCHD_GATEWAY_LABEL_RE,
        _expand_candidate_path,
        _normalize_service_name,
        _plist_declares_gateway_job,
        _plist_program_tokens,
        _read_plist_label_payload,
        scan_gateway_lifecycle_detail,
    )

    for plist in arguments:
        path = _expand_candidate_path(plist) if plist.lower().endswith(".plist") else None
        payload = _read_plist_label_payload(path) if path else None
        if payload is None or not _plist_declares_gateway_job(payload):
            continue
        label = payload.get("Label")
        if not isinstance(label, str) or not label.strip():
            return f"`{plist}` has no Label"
        if _LAUNCHD_GATEWAY_LABEL_RE.fullmatch(_normalize_service_name(label)):
            return f"`{plist}` is a gateway job (Label {label})"
        tokens = _plist_program_tokens(payload)
        for text in (*tokens, " ".join(tokens)):
            unsafe, refusal, hit = scan_gateway_lifecycle_detail(text)
            if unsafe and hit:
                return f"the program of `{plist}` holds a gateway lifecycle command, {hit}"
            if unsafe and refusal:
                return f"the program of `{plist}` could not be scanned: {refusal}"
        return f"the program of `{plist}` is a Hermes gateway or loads one"
    return None
