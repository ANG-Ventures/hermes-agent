"""``hermes sessions set-model``: ask the running gateway to move many live chats to another model or lane.

The gateway owns its chats' model choices and does the work (``gateway/model_batch``); this only sends the
request over its control socket and prints the table.
"""

from __future__ import annotations

import sys
import time
from typing import Any

_POLL_SECONDS = 2.0


def add_set_model_parser(sessions_subparsers: Any) -> None:
    from hermes_cli.subcommands._shared import add_json_flag
    from gateway.model_batch.request import add_arguments

    parser = sessions_subparsers.add_parser(
        "set-model", help="Move many live chats to another model, lane or seat at once, and back",
        description="Switch the model of the running gateway's live chats, each through its own /model between "
                    "its turns; a chat in mid-turn is switched when that turn ends. --revert puts them back. "
                    "Use -p/--profile for a profile with a gateway of its own.")
    add_arguments(parser)
    add_json_flag(parser, "Print the batch as JSON")


def cmd_set_model(args: Any) -> int:
    from gateway.model_batch.records import Row
    from gateway.model_batch.request import BatchRefused, from_namespace

    try:
        answer = _ask(request := from_namespace(args).to_params())
        if not (request["dry_run"] or request["status"]):
            answer = _finished(answer, quiet=args.json)
    except BatchRefused as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    _print(answer, as_json=args.json)
    rows = [Row(**row) for row in answer["rows"]]
    return 1 if any(row.state == "failed" or row.stuck for row in rows) else 0


def _ask(request: dict[str, Any]) -> dict[str, Any]:
    from gateway.control_socket import query_gateway_control_checked
    from gateway.model_batch.request import BatchRefused
    from gateway.model_batch.surfaces import CLIENT_TIMEOUT, VERB
    from hermes_cli.gateway_platform_live import serving_gateway_home
    from hermes_cli.kanban_identity import verified_profile_author
    from hermes_cli.profiles import current_profile_name
    from hermes_constants import get_hermes_home

    profile = current_profile_name("default") or "default"
    home = serving_gateway_home(profile, get_hermes_home().resolve())
    answer, reached = query_gateway_control_checked(
        home, VERB, params={"request": request, "actor": f"{verified_profile_author(profile)} (CLI)"}, timeout=CLIENT_TIMEOUT)
    if answer is None:
        raise BatchRefused("the gateway did not answer this command; if it runs, it needs a restart onto this version. "
                           "Check with --status" if reached else f"no gateway is running for {home}")
    if "refused" in answer:
        raise BatchRefused(answer["refused"])
    return answer


def _finished(answer: dict[str, Any], *, quiet: bool) -> dict[str, Any]:
    """Follow the batch until every chat that is idle was moved. Stopping this does not stop the batch."""
    from gateway.model_batch.request import BatchRequest

    status = BatchRequest(status=True, batch=answer["batch"],
                          session_ids=tuple(row["session_key"] for row in answer["rows"])).to_params()
    if answer["in_hand"] and not quiet:
        print(f"Batch {answer['batch']} runs in the gateway ...", file=sys.stderr)
    while answer["in_hand"]:
        time.sleep(_POLL_SECONDS)
        answer = _ask(status)
    return answer


def _print(answer: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        import json
        print(json.dumps(answer, indent=2, ensure_ascii=False))
        return
    from gateway.model_batch.surfaces import table
    print(table(answer))
