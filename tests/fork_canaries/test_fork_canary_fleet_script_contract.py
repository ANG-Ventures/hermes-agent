"""Fork canary: names and log lines the fleet's own scripts depend on (t_37b02caa).

Scripts in hermes-home and hermes-skills import these names and parse these log lines, and no test of this
repository runs them. On the 2026-12-23 parity tree (05acd4a9e1c9) every one below was gone with 180,000 tests
green: the weekly state.db prune, the watch that pages when a message gets no reply, Spotify casting, and the
redaction of log lines that go into a model prompt. Each test uses the product the way the named script does.
"""

import logging
import re
import sqlite3
import textwrap
import time

import pytest

from tests.fork_canaries._gateway_turn_rig import CHAT, GatewayBoot


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    return tmp_path


def test_the_weekly_prune_can_close_dead_sessions(home):
    """hermes-home scripts/state-db-close-orphans.py."""
    from hermes_state import SessionDB
    from hermes_state_common import _sql_session_last_active

    path, old = home / "state.db", time.time() - 30 * 86400
    sources = tuple(SessionDB._AUTO_PRUNE_STALE_OPEN_SOURCES)
    assert "cli" in sources and "telegram" not in sources
    with SessionDB(db_path=path) as db:
        for session_id, source in (("dead", "cli"), ("fresh", "cli"), ("chat", "telegram")):
            db.create_session(session_id, source)
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE sessions SET started_at = ?, last_activity_at = ? WHERE id != 'fresh'", (old, old))
    conn.close()

    cutoff = time.time() - 7 * 86400
    conn = sqlite3.connect(path)
    idle = conn.execute(f"SELECT id FROM sessions WHERE {_sql_session_last_active('sessions')} < ? ORDER BY id",
                        (cutoff,)).fetchall()
    conn.close()
    assert idle == [("chat",), ("dead",)]

    with SessionDB(db_path=path) as db:
        assert db.sweep_orphaned_sessions(max_idle_seconds=7 * 86400.0, sources=sources, exclude_pinned=True,
                                          respect_gateway_heartbeats=False) == ["dead"]


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["it's\nhere", ""])
async def test_the_inbound_line_names_the_sender_the_chat_and_the_text(monkeypatch, tmp_path, caplog, text):
    """hermes-home profiles/aegis/scripts/ace-inbound-watch.py and four latency tools."""
    from agent.redact import RedactingFormatter
    from gateway.config import Platform
    from gateway.platforms.base import MessageEvent, MessageType
    from gateway.session import SessionSource

    key = "sk-proj-" + "a1B2c3D4e5F6g7H8" * 2
    boot = GatewayBoot(monkeypatch, tmp_path)
    with caplog.at_level(logging.INFO, logger="gateway"):
        await boot.runner._handle_message(MessageEvent(
            text=text and f"{text} {key}", message_type=MessageType.TEXT, message_id="m1",
            source=SessionSource(platform=Platform.TELEGRAM, chat_id=CHAT, chat_type="dm", user_id="u1", user_name="Ace")))
    [record] = [r for r in caplog.records if r.getMessage().startswith("inbound message:")]
    line = RedactingFormatter("%(levelname)s %(name)s: %(message)s").format(record)

    # The watch's own shape: the text runs to `' reply_to_id=`, so an empty message still parses.
    got = re.search(r"INFO gateway\.run: inbound message: platform=(\w+) user=Ace chat=(\d+) "
                    r"""msg=(['"])(.*?)\3 reply_to_id=None reply_to_text=''""", line)
    assert got, line
    assert got[1] == "telegram" and got[2] == CHAT
    assert got[4].startswith(text.replace("\n", " ")) and key not in line


@pytest.mark.asyncio
@pytest.mark.parametrize("cap", [0.0, 0.05])
async def test_the_restart_line_counts_the_work_it_waits_for(monkeypatch, tmp_path, caplog, cap):
    """hermes-home profiles/aegis/scripts/apollo-resume-latency.py reads ``with N active`` or stops with an error."""
    runner = GatewayBoot(monkeypatch, tmp_path).runner
    monkeypatch.setattr(runner, "_active_api_run_count", lambda: 2)
    runner._restart_after_turn_timeout = cap
    with caplog.at_level(logging.INFO, logger="gateway"):
        await runner._await_active_work_before_restart()
    [line] = [m for m in caplog.messages if "Restart requested with" in m]
    assert re.search(r"with (\d+) active", line)[1] == "2"


def test_the_spotify_login_resolves_under_its_core_name(home):
    """hermes-home scripts/media/spotify_{runtime_token,playlists_bridge,shows_bridge}.py."""
    from hermes_cli.auth import AuthError, resolve_spotify_runtime_credentials

    with pytest.raises(AuthError, match="hermes plugins install spotify"):
        resolve_spotify_runtime_credentials()

    plugin = home / "plugins" / "spotify"
    plugin.mkdir(parents=True)
    (plugin / "spotify_auth.py").write_text(textwrap.dedent("""
        def resolve_runtime_credentials(*, force_refresh=False):
            return {"access_token": "refreshed" if force_refresh else "stored"}
        """))
    assert resolve_spotify_runtime_credentials()["access_token"] == "stored"
    assert resolve_spotify_runtime_credentials(force_refresh=True)["access_token"] == "refreshed"


def test_log_lines_for_a_prompt_are_redacted_under_the_old_name(monkeypatch):
    """hermes-home scripts/debug-report-gather.py prints the lines UNREDACTED when this import fails."""
    from hermes_cli.debug import _redact_log_text

    monkeypatch.setenv("HERMES_REDACT_SECRETS", "false")  # the operator's setting does not reach a report
    key = "sk-proj-" + "a1B2c3D4e5F6g7H8" * 2
    token = "abc123" + "def456"  # split: the secret scan reads a joined literal as a real key
    out = _redact_log_text(f"ERROR key {key} for person@example.com at https://h.test/cb?token={token}")
    assert out.startswith("ERROR key ")
    assert not any(secret in out for secret in (key, "person@example.com", token))
