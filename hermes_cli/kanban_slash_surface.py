"""Where a ``/kanban`` was typed: a terminal, a gateway chat or the browser web chat.

Some flags are the operator's and are refused to a chat sender. Each refusal used to read the process it ran
in, and with the board on another computer that process is a plain one on the board's home: neither a gateway
nor a web chat, so every such flag passed. The asking side now says which surface the text came from
(:func:`slash_surface`) and the home runs it as that surface (:func:`forwarded_slash`). The claim can only
narrow what the call may do: a terminal claims nothing.
"""
from __future__ import annotations

import argparse
import contextvars
import os
from typing import Optional

# Set by ``kanban.run_slash`` for a ``/kanban`` typed in the CLI or TUI (never
# the gateway, which is classified first). Not ``HERMES_INTERACTIVE``: agent
# subprocesses (-q runs, workers) inherit that env flag.
HAND_TYPED_SLASH: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "kanban_hand_typed_slash", default=False
)
# Set on the board's home while it runs a ``/kanban`` that a gateway chat on another computer sent there.
FORWARDED_GATEWAY_SLASH: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "kanban_forwarded_gateway_slash", default=False
)
# False while ``kanban.run_slash`` runs for a chat member who may not have files of this computer sent or stop a worker.
WRITER_NAMES_FILES: contextvars.ContextVar[bool] = contextvars.ContextVar("kanban_writer_names_files", default=True)
GATEWAY, WEB_CHAT = "gateway", "web_chat"


def handoff_payload(kind: str, payload: Optional[dict]) -> Optional[dict]:
    """``payload`` of a handoff event, marked when its writer may not name files: the notifier then attaches none."""
    if WRITER_NAMES_FILES.get() or kind not in ("completed", "review_requested", "edited"):
        return payload
    return {**{key: value for key, value in (payload or {}).items() if key != "artifacts"}, "deliver_files": False}


def handoff_metadata(metadata: Optional[dict]) -> Optional[dict]:
    """A run's ``metadata`` without the files an approval would send on (``routed_artifacts``), when its writer may
    not name files: the approver's ``completed`` event would vouch for them."""
    if WRITER_NAMES_FILES.get() or not isinstance(metadata, dict):
        return metadata
    return {key: value for key, value in metadata.items() if key != "routed_artifacts"}


class WorkerStopRefused(ValueError):
    """An archive by a chat member would stop a running worker; ``reclaim`` takes an admin there too."""


def refuse_worker_stop(task_id: str, status: Optional[str], worker_pid: Optional[int]) -> None:
    """Called in the archive's own transaction, so a worker that started since the member looked is seen."""
    if not WRITER_NAMES_FILES.get() and (worker_pid or status == "running"):
        raise WorkerStopRefused(f"{task_id} has a running worker, and stopping one is admin-only here. Archive it once "
                                "the worker is done, or ask an admin.")


def slash_surface() -> Optional[str]:
    """The surface of a ``/kanban`` being run in this process: ``gateway``, ``web_chat`` or None (a terminal)."""
    from hermes_cli import kanban, kanban_db as kb
    if kb._process_is_gateway():
        return GATEWAY
    return WEB_CHAT if kanban.WEB_CHAT_SURFACE.get() else None


def operator_flag_refusal(verb: str, args: argparse.Namespace) -> Optional[str]:
    """Why ``create``/``edit`` refuses an override of one of its body checks: those are for a terminal, never for a
    gateway chat, a browser ``/kanban`` or a CLI child run for a browser request. None: no such flag, or a terminal."""
    from hermes_cli import kanban, kanban_db as kb
    if not (kb.asked_from_gateway() or kanban.WEB_CHAT_SURFACE.get()
            or (os.environ.get(kanban.WEB_CHAT_ENV) or "").strip() not in ("", "0")):
        return None
    for dest in ("requires_unknown_ok", "studio_pin_ok", "retired_repo_ok"):
        if (getattr(args, dest, None) or "").strip():
            return f"kanban {verb}: --{dest.replace('_', '-')} is an operator CLI flag; run it from a terminal"
    return None


def forwarded_slash(rest: str, *, surface: Optional[str], session_id: Optional[str] = None,
                    chat_admin: Optional[bool] = None, chat_admin_key: Optional[str] = "allow_admin_from",
                    host_paths: bool = True) -> str:
    """On the board's home (``kanban_coordinator.READERS``): ``kanban.run_slash`` for a ``/kanban`` typed on
    another computer, as the surface it was typed on. A surface this code does not know runs nothing."""
    from hermes_cli import kanban
    if surface not in (None, GATEWAY, WEB_CHAT):
        return f"kanban: /kanban from the surface {surface!r} is not known on the board's home; nothing was run"
    gateway = FORWARDED_GATEWAY_SLASH.set(surface == GATEWAY)
    web_chat = kanban.WEB_CHAT_SURFACE.set(surface == WEB_CHAT)
    try:
        return kanban.run_slash(rest, session_id=session_id, chat_admin=chat_admin, chat_admin_key=chat_admin_key,
                                host_paths=host_paths)
    finally:
        kanban.WEB_CHAT_SURFACE.reset(web_chat)
        FORWARDED_GATEWAY_SLASH.reset(gateway)


def forwarded_slash_created(rest: str, *, surface: Optional[str], homes: Optional[dict] = None, **kw) -> list:
    """:func:`forwarded_slash` as ``[text, id of the card a create made or None]`` (reader ``slash-created``).
    ``homes``: the chat of the session ``rest`` names (``kanban_coordinator._named_homes``)."""
    from functools import partial
    from gateway import kanban_home_route
    kanban_home_route.forwarded_rows = homes or {}
    from hermes_cli.kanban_output import with_created
    return with_created(partial(forwarded_slash, rest, surface=surface, **kw))
