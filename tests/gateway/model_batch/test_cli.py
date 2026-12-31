"""``hermes sessions set-model`` over the real control-socket request path to a gateway's batch engine."""

import argparse
import asyncio
import json

import pytest

from gateway.control_socket import GatewayControlServer
from gateway.model_batch.surfaces import VERB, control_verb
from tests.gateway.model_batch.test_batch import A, B, OWNER, TO, _Batch, _src
from hermes_cli.main import _build_cli_parser
from hermes_cli.sessions_set_model import cmd_set_model


def _args(*tokens) -> argparse.Namespace:
    built = _build_cli_parser()
    parser = built[0] if isinstance(built, tuple) else built
    return parser.parse_args(["sessions", "set-model", *tokens])


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setattr("gateway.owner_reach.configured_owner_ids", lambda: {"telegram": frozenset({OWNER})})
    monkeypatch.setattr("hermes_cli.sessions_set_model._POLL_SECONDS", 0.1)
    return _Batch(tmp_path, monkeypatch)


@pytest.mark.asyncio
async def test_the_cli_moves_a_chat_through_the_gateway_and_puts_it_back(rig, monkeypatch, capsys):
    a = await rig.chat(_src(A))
    server = GatewayControlServer(request_handlers={VERB: control_verb(rig.runner, asyncio.get_running_loop())})

    def over_the_wire(_home, verb, *, params, timeout):
        reply = json.loads(server.handle_request_line(json.dumps({"verb": verb, "params": params}).encode()))
        return (reply["result"] if reply["ok"] else None), True

    monkeypatch.setattr("gateway.control_socket.query_gateway_control_checked", over_the_wire)
    session_id = rig.runner.session_store.entry_for(a).session_id

    assert await asyncio.to_thread(cmd_set_model, _args("--where", "platform=telegram", *TO, "--dry-run")) == 0
    out = capsys.readouterr().out
    assert session_id in out and "openrouter/old-model -> openrouter/gpt-5.5" in out and "1 chats: 1 to move" in out
    assert rig.pinned(a) is None

    assert await asyncio.to_thread(cmd_set_model, _args(session_id, *TO)) == 0
    assert "1 switched" in capsys.readouterr().out and rig.pinned(a) == "gpt-5.5"
    assert await asyncio.to_thread(cmd_set_model, _args("--revert")) == 0
    assert "1 reverted" in capsys.readouterr().out and rig.pinned(a) is None

    assert await asyncio.to_thread(cmd_set_model, _args(session_id, *TO)) == 0
    real = rig.runner._handle_model_command
    monkeypatch.setattr(rig.runner, "_handle_model_command", lambda _event: asyncio.sleep(0, "❌ the lane is down"))
    capsys.readouterr()
    assert await asyncio.to_thread(cmd_set_model, _args("--revert")) == 1
    assert "1 not put back" in (out := capsys.readouterr().out) and "the lane is down" in out
    monkeypatch.setattr(rig.runner, "_handle_model_command", real)
    assert await asyncio.to_thread(cmd_set_model, _args("--revert")) == 0 and rig.pinned(a) is None

    # Another chat of the batch that failed is not a failure of this revert.
    b = await rig.chat(_src(B))
    batch = await rig.run(a, b, *TO)
    next(row for row in batch.rows if row.session_key == b).state = "failed"
    assert await asyncio.to_thread(cmd_set_model, _args("--revert")) == 0

    assert await asyncio.to_thread(cmd_set_model, _args("20990101_nope", *TO)) == 2
    assert "no live session 20990101_nope" in capsys.readouterr().err


def test_no_gateway_is_an_error_not_a_silent_success(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("gateway.control_socket.query_gateway_control_checked", lambda *_a, **_k: (None, False))
    assert cmd_set_model(_args("--all-active", *TO)) == 2
    assert "no gateway is running" in capsys.readouterr().err
