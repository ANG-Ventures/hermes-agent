"""Classic CLI slash commands on the shared gateway, beyond the view's own controls.

``GatewayChatView.command`` answers the controls it owns (/stop /approve /answer /discard
/branch /model /compress /yolo /quit). This module adds the session commands main's classic
CLI ran in-process, mapped onto what the owner serves -- the mapping Ink uses
(``ui-tui/src/app/slash/canonicalSessionCommands.ts``):

- ``/title <name>`` -> ``session.mutate rename``; bare ``/title`` -> the owner's report
- ``/undo`` / ``/retry`` -> ``session.mutate rewind`` to the newest user turn (``/undo`` puts the
  removed text back in the composer, ``/retry`` resubmits it); ``/undo N`` from 2 up counts
  half-turns, as ``hermes chat`` does; ``/undo`` asks the classic CLI's confirmation first (fork)
- ``/redo [N]`` -> ``session.mutate restore`` of what this view's last N rewinds removed (fork)
- ``/new [title]`` / ``/reset`` -> ``session.create`` with this session's frozen launch request
- ``/usage`` -> the owner's session report plus this view's last committed turn
- ``/tools`` -> the toolsets frozen at launch
- every other registry command -> ``slash.exec``: the owner runs its reviewed reads and
  refuses the rest, which prints where the command stands (the parity table below).
"""
import contextlib
import sys
import uuid

from hermes_cli.gateway_client import GatewayClientError

PARITY_DOC = "https://hermes-agent.nousresearch.com/docs/developer-guide/gateway-command-parity"

# Registry command (canonical name) -> how the classic view answers it itself. Every other
# registry command goes to the owner through ``slash.exec``. Read by the parity inventory
# (scripts/gen_gateway_command_parity.py).
VIEW_ROUTES = {
    "quit": "detach", "stop": "session.interrupt", "approve": "approval.respond (prompt id)",
    "branch": "session.mutate branch", "model": "session.mutate model", "compress": "session.mutate compress",
    "yolo": "config.set yolo", "help": "local",
    "title": "session.mutate rename", "undo": "session.mutate rewind",
    "redo": "session.mutate restore", "retry": "session.mutate rewind + resubmit",
    "new": "session.create", "clear": "session.create", "usage": "slash.exec + last-turn receipt",
    "tools": "session.info launch toolsets",
}


def refusal(name):
    return f"/{name} is not available on the shared gateway yet. Parity table: {PARITY_DOC}"


def _user_turns(snapshot, requests=False):
    """Human-authored live user rows (``row_id`` = durable ``messages.id``), oldest first: no display-only
    kind other than a typed /steer, never a compaction handoff carrier, never a row a compression
    archived (shown in the snapshot's history, not a turn to rewind to). *requests* (/retry): also a
    row a wake or a continuation opened a turn with, which a gateway stores with its display kind."""
    from session_rules.turns import user_originated_turn_view
    from session_rules.origin import reader_batch
    from session_rules.retry import as_opener
    from session_rules.display_kinds import AUTO_CONTINUE_DISPLAY_KIND
    kinds = (None, "", "steer", *((AUTO_CONTINUE_DISPLAY_KIND,) if requests else ()))
    with reader_batch():
        return [row for row in (map(as_opener, snapshot.get("messages", [])) if requests else snapshot.get("messages", []))
                if type(row.get("row_id")) is int and row.get("display_kind") in kinds
                and not row.get("archived") and user_originated_turn_view(row, requests) is not None]


def _rewind_to(turns_back, *, retry=False):
    def payload(snapshot):
        turns = _user_turns(snapshot, requests=retry)
        if len(turns) < turns_back:
            return None
        target = turns[-turns_back]
        if retry:
            # Main's retry_last order: a turn that cannot be resent losslessly as text (an image
            # turn) is refused on the CAS snapshot, before session.mutate archives it.
            from session_rules.turns import retryable_user_text, user_originated_turn_view
            try:
                retryable_user_text((user_originated_turn_view(target, requests=True) or {}).get("content"))
            except ValueError as exc:
                raise GatewayClientError(f"/retry: {exc}") from exc
        return {"target_message_id": target["row_id"]}
    return payload


async def _mutate(view, operation, payload):
    result = await view.mutations.apply(view.client, view.session_id, operation, payload)
    view.mutations.acknowledge(view.session_id, operation, payload)
    return result


async def _rewind(view, payload):
    """The rewind's receipt, banked for /redo, or None when there was nothing to rewind."""
    result = await view.mutations.apply(view.client, view.session_id, "rewind", payload)
    if result.get("status") == "nothing" or not result.get("rewound_count"):
        view.mutations.acknowledge(view.session_id, "rewind", payload)
        return None
    undone = view.mutations.undone.setdefault(view.session_id, [])
    if result.get("rewound_ids") and result["rewound_ids"] not in undone[-1:]:  # a replayed receipt is banked once
        undone.append(result["rewound_ids"])
    # Retained until the refresh lands: a repeat after a lost refresh replays this rewind instead of
    # deriving a new target from the already-shortened transcript (which would drop the turn before).
    snapshot = await view.client.rpc("session.resume", session_id=view.session_id)
    view.mutations.acknowledge(view.session_id, "rewind", payload)
    view.generation = snapshot["execution_generation"]
    return result


def _removed_text(result):
    content = (result.get("target_message") or {}).get("content")
    return content if isinstance(content, str) else ""


def _count(name, rest):
    if rest and not (rest.isdigit() and int(rest) > 0):
        raise GatewayClientError(f"Usage: /{name} [N]")
    return int(rest or 1)


async def _title(view, rest):
    if not rest:
        return await forward(view, "title", "")
    result = await _mutate(view, "rename", {"title": rest})
    print(f"Session title set: {result.get('title') or rest}")


async def _undo(view, rest):
    from agent.i18n import t
    count = _count("undo", rest.partition(" ")[0])  # a skip token may follow N: ``/undo 2 --yes``
    payload = _rewind_to(1) if count == 1 else {"half_turns": count}
    if not view.mutations.retained(view.session_id, "rewind", payload):
        # As main: nothing to undo is said without asking. (A retained rewind may already have emptied it.)
        snapshot = await view.client.rpc("session.resume", session_id=view.session_id)
        if all(row.get("archived") for row in snapshot.get("messages", [])):
            print(t("cli.session.undo_no_messages"))
            return
    from hermes_cli.gateway_chat_confirm import confirm_undo
    if not await confirm_undo(view, count, f"/undo {rest}"):
        return
    result = await _rewind(view, payload)
    if result is None:
        print(t("cli.session.undo_no_user_message"))
    elif count == 1:
        print(f"Undid 1 turn ({result['rewound_count']} message(s)); the removed message is in the composer.")
        view.prefill = _removed_text(result)
    else:
        print(f"Undid {result['half_turns']} half-turn(s) ({result['rewound_count']} message(s)).")
        view.prefill = result.get("prefill_text") or ""


async def _redo(view, rest):
    """One ``restore`` per undone operation, newest first: the owner refuses (0 rows) an operation a
    newer turn has replaced, and nothing older can come back past it."""
    count, undone = _count("redo", rest), view.mutations.undone.get(view.session_id, [])
    redone = restored = 0
    try:
        while undone and redone < count:
            result = await _mutate(view, "restore", {"message_ids": undone[-1]})
            if not result["restored_count"]:
                undone.clear()
                break
            undone.pop()
            view.generation = result["execution_generation"]
            redone, restored = redone + 1, restored + result["restored_count"]
    finally:  # an operation that failed stays banked; what came back before it is still reported
        if redone:
            print(f"Redid {redone} undo operation(s) ({restored} message(s) restored).")
    if not redone:
        print("Nothing to redo.")


async def _retry(view, rest):
    from agent.i18n import t
    result = await _rewind(view, _rewind_to(1, retry=True))
    text = ""
    if result is not None:
        from session_rules.turns import retryable_user_text
        text = _removed_text(result)
        with contextlib.suppress(ValueError):
            text = retryable_user_text((result.get("target_message") or {}).get("content"))
    if not text.strip():
        print(t("cli.session.retry_no_user_message"))
        return
    print(f"\n{'─' * 40}\n● {text}", flush=True)
    await view.submit(text)


async def _new(view, rest):
    """A fresh session with this one's frozen launch request (model, toolsets, cwd, ...); the old
    session stays resumable by its id. A title is a separate rename so an existing title is a
    conflict, never a silent attach to that other session."""
    from agent.i18n import t
    info = await view.client.rpc("session.info", session_id=view.session_id)
    accepted = set((await view.client.rpc("runtime.describe")).get("session_create", {}).get("parameters", []))
    # ``client`` names the client that created that session, never this terminal.
    request = {key: value for key, value in (info.get("launch_request") or {}).items()
               if key in accepted and key not in {"request_id", "title", "client"}}
    if info.get("cwd") and "cwd" in accepted:
        request["cwd"] = info["cwd"]
    # The frozen request never holds the launch key; the one this terminal supplied rides along.
    if getattr(view, "launch_api_key", None) and "api_key" in accepted:
        request["api_key"] = view.launch_api_key
    from hermes_cli.gateway_chat import client_env_policy
    request.update(client_env_policy(accepted))  # never in launch_request: this shell's, sent afresh
    snapshot = await view.client.rpc("session.create", request_id=uuid.uuid4().hex, **request)
    await view.adopt(snapshot)
    print(t("cli.session.new_session"))
    print(f"Session: {view.session_id}", file=sys.stderr, flush=True)
    if rest:
        await _title(view, rest)


async def _usage(view, rest):
    if rest:  # `/usage reset` redeems a credit: the owner decides (and refuses it for local sessions)
        return await forward(view, "usage", rest)
    await forward(view, "usage", "")
    admission = next(reversed(view.completions), None)
    if admission is None:
        return
    receipt = await view.client.rpc("prompt.receipt", session_id=view.session_id,
                                    admission_id=admission, include_result=True)
    result = receipt.get("result") or {}
    if not isinstance(result, dict) or not result:
        return
    lines = ["", "Last turn:", f"  Model: {result.get('model') or view.model}"]
    for label, key in (("Input tokens", "input_tokens"), ("Output tokens", "output_tokens"),
                       ("Total tokens", "total_tokens"), ("API calls", "api_calls")):
        lines.append(f"  {label}: {int(result.get(key) or 0):,}")
    if isinstance(result.get("estimated_cost_usd"), (int, float)):
        lines.append(f"  Cost: ${result['estimated_cost_usd']:.4f}")
    print("\n".join(lines))


async def _tools(view, rest):
    info = await view.client.rpc("session.info", session_id=view.session_id)
    toolsets = (info.get("launch_request") or {}).get("toolsets")
    if isinstance(toolsets, list) and toolsets:
        print("Toolsets frozen at launch: " + ", ".join(map(str, toolsets)))
    else:
        print("This session runs the profile's CLI toolsets as they were at launch (`hermes tools list`).")
    print("Changing toolsets mid-session (/tools enable|disable) " + refusal("tools").split(" ", 1)[1])


async def forward(view, name, rest):
    """Run a registry command (or a skill) on the owner; its refusal names where the command stands."""
    from hermes_cli.gateway_client import GatewayRPCError
    try:
        reply = await view.client.rpc("slash.exec", session_id=view.session_id,
                                      command=name + (" " + rest if rest else ""))
    except GatewayRPCError as exc:
        if str(exc) != "unsupported_command":
            raise
        from hermes_cli.commands import resolve_command
        print(refusal(name) if resolve_command(name) else f"Unknown command: /{name} (use /help)")
        return
    if reply.get("type") in ("skill", "send"):
        # A prompt directive is the client's durable submit (same contract as Ink and Desktop):
        # a skill body, or the turn a command built (/plan, /goal's kickoff...) after its notice.
        if reply.get("notice"):
            print(reply["notice"])
        print(f"\n{'─' * 40}\n● {reply.get('display') or '/' + name}", flush=True)
        await view.submit(reply["message"])
    else:
        print(reply.get("output") or f"/{name}: no output")


_VIEW_CONTROLS = frozenset({"quit", "stop", "approve", "branch", "model", "compress", "yolo", "help"})
# /clear is main's "new session + clear screen"; the gateway view keeps scrollback and starts fresh.
_HANDLERS = {"title": _title, "undo": _undo, "redo": _redo, "retry": _retry, "new": _new, "clear": _new,
             "usage": _usage, "tools": _tools}


async def run_command(view, command, rest):
    """Any slash command the view's own controls did not take."""
    from hermes_cli.commands import resolve_command
    name = command.lstrip("/")
    definition = resolve_command(name)
    canonical = definition.name if definition else name
    if canonical in _VIEW_CONTROLS and canonical != name:
        # An alias of a control the view owns (/fork, /compact, /exit): answer it as the canonical.
        return await view.command(f"/{canonical} {rest}".rstrip())
    handler = _HANDLERS.get(canonical)
    if handler is not None:
        await handler(view, rest.strip())
    else:
        await forward(view, canonical, rest.strip())
    return True


def help_text():
    from gateway.session_commands import _READ_COMMANDS
    reports = " ".join(f"/{name}" for name in sorted(_READ_COMMANDS - {"help"}))
    return ("/stop, /approve <id> <choice>, /answer <id> <text>, /discard <admission_id> (turn lost during "
            "restart), /yolo [on|off], /quit (detach). /branch [title], /model <model> [--provider name], "
            "/compress [here [N] | <focus>] [--preview]. /title [name], /undo [N], /redo [N], /retry, /new [title] "
            f"(/reset), /usage, /tools.\nReports run by the gateway: {reports}.\nParity table: {PARITY_DOC}")
