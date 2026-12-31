"""The flags of ``hermes sessions set-model`` and ``/model-batch``, parsed into one ``BatchRequest``."""

from __future__ import annotations

import argparse
import re
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, NoReturn, Optional

WHERE_KEYS = ("platform", "profile", "provider", "model", "active", "title")
DEFAULT_ACTIVE_HOURS = 24.0
_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


class BatchRefused(ValueError):
    """The whole request is refused; nothing was changed. The text is for the person who asked."""


@dataclass(frozen=True)
class BatchRequest:
    session_ids: tuple[str, ...] = ()
    where: tuple[tuple[str, tuple[str, ...]], ...] = ()
    all_active: bool = False
    model: str = ""
    provider: str = ""
    effort: str = ""
    compress: bool = False
    reason: str = ""
    pin_sub: str = ""
    allow_flagship: str = ""
    until: Optional[float] = None
    revert: bool = False
    status: bool = False
    batch: str = ""
    dry_run: bool = False
    yes: bool = False

    def filter(self, key: str) -> tuple[str, ...]:
        return dict(self.where).get(key, ())

    def to_params(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_params(cls, params: dict[str, Any]) -> "BatchRequest":
        """The request as the control socket carried it."""
        data = {name: params[name] for name in cls.__dataclass_fields__ if name in params}
        data["session_ids"] = tuple(str(s) for s in data.get("session_ids") or ())
        data["where"] = tuple((str(k), tuple(str(v) for v in values)) for k, values in data.get("where") or ())
        return checked(cls(**data))


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("session_ids", nargs="*", metavar="session", help="Session ids or session keys. Omit with --where/--all-active")
    parser.add_argument("--where", nargs="+", action="extend", metavar="KEY=VALUE",
                        help="Select live chats: platform, profile, provider, model (what the chat runs now), title "
                             "(text in it), active (hours, default 24). Comma = any of; several keys = all of")
    parser.add_argument("--all-active", action="store_true", help="Select every chat active in the last 24 hours")
    parser.add_argument("--model", default="", help="Model, with --provider unless it is an alias that names a lane. Omit to move only the lane")
    parser.add_argument("--provider", default="", help="Lane, or one pinned seat (claude-apx-N, needs --pin-sub)")
    parser.add_argument("--effort", default="", metavar="LEVEL", help="Also set the reasoning effort")
    parser.add_argument("--compress", action="store_true", help="Compact each chat before its switch")
    parser.add_argument("--reason", default="", help="Why; posted in every moved chat. Required for a switch")
    parser.add_argument("--until", default="", metavar="TS", help="Revert by itself at this time: +6h, epoch seconds or ISO-8601")
    parser.add_argument("--revert", action="store_true", help="Put the chats of the last batch (or --batch) back")
    parser.add_argument("--status", action="store_true", help="Show the last batch (or --batch)")
    parser.add_argument("--batch", default="", metavar="ID", help="Batch for --revert or --status")
    parser.add_argument("--pin-sub", default="", metavar="REASON", help="Allow a provider that pins one subscription seat")
    parser.add_argument("--allow-flagship", default="", metavar="REASON", help="Allow a flagship model")
    parser.add_argument("--dry-run", action="store_true", help="List what would change and change nothing")
    parser.add_argument("--yes", action="store_true", help="Go ahead although the model has a cost or data-use warning")


class _ChatParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise BatchRefused(message)


def parse_tokens(tokens: list[str]) -> BatchRequest:
    """A typed ``/model-batch`` line. Phones turn ``--`` into a dash; it still means ``--``."""
    parser = _ChatParser(prog="/model-batch", add_help=False)
    add_arguments(parser)
    return from_namespace(parser.parse_args([re.sub("^[\u2012-\u2015]", "--", token) for token in tokens]))


def from_namespace(args: argparse.Namespace) -> BatchRequest:
    fields = {name: getattr(args, name) for name in BatchRequest.__dataclass_fields__
              if name not in ("session_ids", "where", "until")}
    return checked(BatchRequest(session_ids=tuple(args.session_ids), where=_parse_where(args.where or []),
                                until=parse_until(args.until), **fields))


def _parse_where(clauses: list[str]) -> tuple[tuple[str, tuple[str, ...]], ...]:
    where: dict[str, list[str]] = {}
    for clause in clauses:
        key, _, raw = clause.partition("=")
        key = key.strip().lower()
        if key not in WHERE_KEYS:
            raise BatchRefused(f"unsupported --where {clause!r}; use KEY=VALUE with {', '.join(WHERE_KEYS)}")
        values = [raw.strip()] if key == "title" else [v.strip() for v in raw.split(",")]
        if not all(values):
            raise BatchRefused(f"--where {key} needs a value")
        where.setdefault(key, []).extend(values)
    return tuple((key, tuple(values)) for key, values in where.items())


def active_seconds(request: BatchRequest) -> float:
    values = request.filter("active")
    if not values:
        return DEFAULT_ACTIVE_HOURS * 3600
    return max(map(_window, values))  # any of them: the widest holds the others


def _window(value: str) -> float:
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([smhd]?)", value.lower())
    if not match or not float(match[1]):
        raise BatchRefused(f"--where active={value} is not a time; give hours, or 30m, 6h, 2d")
    return float(match[1]) * _SECONDS[match[2] or "h"]


def parse_until(raw: str, *, now: Optional[float] = None) -> Optional[float]:
    raw = raw.strip()
    if not raw:
        return None
    now = time.time() if now is None else now
    if match := re.fullmatch(r"\+(\d+)([smhd])", raw.lower()):
        when = now + int(match[1]) * _SECONDS[match[2]]
    elif re.fullmatch(r"\d+(\.\d+)?", raw):
        when = float(raw)
    else:
        try:  # without an offset: this machine's local time
            when = datetime.fromisoformat(raw).timestamp()
        except ValueError:
            raise BatchRefused(f"--until {raw!r} is not a time; use +6h, epoch seconds or ISO-8601") from None
    if when <= now:
        raise BatchRefused(f"--until {raw} is in the past")
    return when


def checked(request: BatchRequest) -> BatchRequest:
    """*request*, or :class:`BatchRefused` for a combination that has no meaning."""
    selectors = bool(request.where or request.all_active)
    if request.revert or request.status:
        if request.revert and request.status:
            raise BatchRefused("give --revert or --status, not both")
        if selectors or request.model or request.provider or request.effort or request.compress or request.until:
            raise BatchRefused("--revert and --status take only --batch and session ids")
        return request
    if request.batch:
        raise BatchRefused("--batch goes with --revert or --status")
    if request.session_ids and selectors:
        raise BatchRefused("give session ids OR a selector (--where/--all-active), not both")
    if not request.session_ids and not selectors:
        raise BatchRefused("name session ids, --where KEY=VALUE or --all-active")
    if not request.model and not request.provider:
        raise BatchRefused("name a --model, a --provider, or both")
    if not request.reason.strip() and not request.dry_run:
        raise BatchRefused("--reason is required: every moved chat is told why")
    active_seconds(request)
    if request.effort:
        _check_effort(request.effort)
    return request


def _check_effort(effort: str) -> None:
    from hermes_constants import VALID_REASONING_EFFORTS, canonical_reasoning_word

    # "persistent" is a person's own choice for one session (/reasoning persistent), never a batch's.
    levels = ["none", *(level for level in VALID_REASONING_EFFORTS if level != "persistent")]
    if canonical_reasoning_word(effort.strip().lower()) not in levels:
        raise BatchRefused(f"unknown --effort {effort!r}; use {', '.join(levels)}")
