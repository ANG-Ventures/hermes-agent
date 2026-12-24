"""Behaviour the parity merge had to thread by hand and no test named (slice 3 ledger, NO-GUARD [21] and [26])."""
import datetime
import shutil
import subprocess
import sys

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_db_notify as kbn


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / ".hermes"
    root.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(root))
    kb.init_db()
    return root


@pytest.mark.parametrize("claim, status", [(kb.claim_task, "ready"), (kb.claim_review_task, "review")])
def test_a_card_reassigned_after_the_gates_is_not_claimed(home, claim, status):
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="t", assignee="b")
        conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, tid))
        conn.commit()
        assert claim(conn, tid, expect_assignee="a") is None
        assert kb.get_task(conn, tid).status == status
        assert claim(conn, tid, expect_assignee="b") is not None


def test_the_first_connect_records_the_file_as_it_left_it(tmp_path, monkeypatch):
    """The identity carries the schema cookie, so it is taken after the fork's last DDL; taken earlier, the next
    connect reads its own board as a replaced file, warns and initializes again."""
    path = tmp_path / "fresh.db"
    with kbc.connect_closing(path) as conn:
        assert kbc._INITIALIZED_FILES[str(path.resolve())] == kbc._file_identity(path, conn)
    monkeypatch.setattr(kbc, "_open_initialized_with_retry", lambda *a: pytest.fail("initialized again"))
    with kbc.connect_closing(path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0


def test_another_code_versions_init_does_not_make_this_process_initialize_again(tmp_path, monkeypatch):
    """t_9fc68c9f: two code versions on one board (a deploy with old processes still up) re-initialized each
    other on every connect, and the gateway notifier waited behind the init lock."""
    path = tmp_path / "shared.db"
    kbc.connect(path).close()
    key = str(path.resolve())
    mine = kbc._INITIALIZED_FILES[key]
    with monkeypatch.context() as other:   # the other version: empty caches, another signature
        other.setattr(kbc, "_INITIALIZED_PATHS", set())
        other.setattr(kbc, "_INITIALIZED_FILES", {})
        other.setattr(kbc, "_INITIALIZATION_SIGNATURE", "another code version")
        kbc.connect(path).close()
    assert kbc._INITIALIZED_FILES[key] == mine
    monkeypatch.setattr(kbc, "_open_initialized_with_retry", lambda *a: pytest.fail("initialized again"))
    kbc.connect(path).close()


@pytest.mark.platforms("posix")
@pytest.mark.skipif(shutil.which("ps") is None, reason="no ps")
def test_pid_create_time_falls_back_to_ps_without_psutil(monkeypatch):
    monkeypatch.setitem(sys.modules, "psutil", None)
    child = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    try:
        born = kb._pid_create_time(child.pid)
    finally:
        child.communicate(b"\n", timeout=30)
    assert born is not None and abs(born - datetime.datetime.now().timestamp()) < 60


def test_the_dispatchers_passthrough_list_decides_what_crosses_and_the_assignee_supplies_the_value(
        tmp_path, monkeypatch):
    from terminal_backends.local import build_subprocess_env

    launch = tmp_path / "home" / ".hermes"
    served = launch / "profiles" / "b"
    served.mkdir(parents=True)
    (launch / "config.yaml").write_text("terminal:\n  env_passthrough: [FIXTURE_SHARED]\n", encoding="utf-8")
    (served / "config.yaml").write_text("terminal:\n  env_passthrough: [FIXTURE_ONLY_B]\n", encoding="utf-8")
    (served / ".env").write_text("FIXTURE_SHARED=of-b\nFIXTURE_ONLY_B=of-b\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HERMES_HOME", str(launch))
    monkeypatch.setenv("FIXTURE_SHARED", "of-dispatcher")
    with kbd._worker_profile_scope(str(served), bind_home=False):
        env = build_subprocess_env(scrub_secrets=True, inherit_profile_home=True)
    assert env.get("FIXTURE_SHARED") == "of-b"
    assert "FIXTURE_ONLY_B" not in env


def test_an_unbooked_local_start_is_a_host_fault():
    assert kbd._host_fault(kbd.LocalLedgerUnavailable("ledger unreadable")) == {}
    assert kbd._host_fault(RuntimeError("the card's own fault")) is None


def test_retarget_moves_a_subscription_and_the_owners_own_row_wins(home):
    with kbc.connect_closing() as conn:
        moved, kept = (kb.create_task(conn, title=t, assignee="a") for t in ("moved", "kept"))
        for tid, chat in ((moved, "old"), (kept, "old"), (kept, "new")):
            kbn.add_notify_sub(conn, task_id=tid, platform="tui", chat_id=chat, also=True)
        kbn.add_notify_sub(conn, task_id=moved, platform="discord", chat_id="old", also=True)
        assert kbn.retarget_notify_subs(conn, platform="tui", from_chat_ids=["old", "new", ""], to_chat_id="new") == 1
        rows = sorted((s["task_id"], s["platform"], s["chat_id"])
                      for tid in (moved, kept) for s in kbn.list_notify_subs(conn, tid))
    assert rows == sorted([(moved, "tui", "new"), (moved, "discord", "old"), (kept, "tui", "new")])


def test_the_live_board_root_is_the_accounts_native_root(tmp_path, monkeypatch):
    """Read through the shared deny-list, whose first entry it is; a deployed root must not take its place."""
    from persistence.sqlite._state import guard

    monkeypatch.setattr(kb, "_LIVE_KANBAN_ROOT_MEMO", None)
    monkeypatch.setattr("hermes_state._os_account_home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))  # container shape: the deployed root is on the list too
    assert kb._live_kanban_root() == guard._real_platform_state_root() == (tmp_path / ".hermes").resolve()
