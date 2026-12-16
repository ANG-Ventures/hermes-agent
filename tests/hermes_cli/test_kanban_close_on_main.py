"""kanban create / edit --body refuse a Done line that waits on a green main (t_8236e5d7).

The predicate ships in hermes-home (scripts/lib/operator_ci_wait.py, ``close_line_refusal``) and is loaded from the
fleet root. The wiring tests below install a stand-in checker so they run anywhere; the five-body regression runs the
real checker named by ``OPERATOR_CI_WAIT_PY`` (a hermes-home checkout's copy) and skips without it. hermes-home's scripts/tests/test_operator_ci_wait_close_line.py runs the same Done lines in CI.
"""
import json
import os
import shutil
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb

BODIES = json.loads((Path(__file__).parent / "fixtures" / "main_green_close_bodies.json").read_text())
# a hermes-home checkout's scripts/lib/operator_ci_wait.py; never the live ~/.hermes (home_io_guard)
REAL_CHECKER = os.environ.get("OPERATOR_CI_WAIT_PY", "")
STUB = '''
def close_line_refusal(text):
    for n, line in enumerate((text or "").splitlines(), 1):
        if line.startswith("Done") and "main CI green" in line:
            return "BLOCKED by close-on-main-green: body line %d" % n
    return None
'''
CLEAN = "Fix the thing.\nDone = PR merged; its own CI green and the new test passes."
WAITS = "Fix the thing.\nDone = PR merged, next main CI green, run id quoted."


def _real_checker_text():
    if not REAL_CHECKER:
        return None
    try:
        text = Path(REAL_CHECKER).read_text()
    except OSError:
        return None
    return text if "def close_line_refusal" in text else None


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD",
                "HERMES_SESSION_ID", "HERMES_PROFILE", "HERMES_PROFILE_NAME"):
        monkeypatch.delenv(var, raising=False)
    from hermes_cli import kanban_close_on_main as guard
    checker = home / "scripts/lib/operator_ci_wait.py"
    checker.parent.mkdir(parents=True)
    monkeypatch.setattr(guard, "_fleet_root", lambda: home)
    guard._cache.clear()
    kb.init_db()
    with kb.connect_closing() as conn:
        yield conn, checker, guard, monkeypatch


def _install(checker, text):
    checker.write_text(text)
    os.utime(checker, ns=(checker.stat().st_mtime_ns + 1_000_000,) * 2)


@pytest.mark.parametrize("verb", ["create", "edit"])
def test_refuses_create_and_edit_and_writes_nothing(fleet, verb):
    conn, checker, _guard, _mp = fleet
    _install(checker, STUB)
    tid = kb.create_task(conn, title="scratch", body=CLEAN, assignee="human", require_home=False)
    before, body = conn.total_changes, kb.get_task(conn, tid).body
    with pytest.raises(ValueError, match=rf"kanban {verb}: BLOCKED by close-on-main-green: body line 2.*"
                                         r"kanban.main_green_close: off"):
        if verb == "create":
            kb.create_task(conn, title="new", body=WAITS, assignee="human", require_home=False)
        else:
            kb.edit_task(conn, tid, body=WAITS)
    assert conn.total_changes == before
    assert kb.get_task(conn, tid).body == body
    assert kb.edit_task(conn, tid, body=CLEAN + "\nmore")


@pytest.mark.parametrize("value,refused", [("off", False), ("OFF", False), ("refuse", True), (None, True)])
def test_kill_switch_reads_config(fleet, value, refused):
    conn, checker, guard, mp = fleet
    _install(checker, STUB)
    import hermes_cli.config as config
    cfg = {"kanban": {} if value is None else {"main_green_close": value}}
    mp.setattr(config, "load_config", lambda: cfg)
    assert guard.enabled() is refused
    if refused:
        with pytest.raises(ValueError, match="close-on-main-green"):
            kb.create_task(conn, title="new", body=WAITS, assignee="human", require_home=False)
    else:
        assert kb.create_task(conn, title="new", body=WAITS, assignee="human", require_home=False)


def test_default_config_refuses():
    from hermes_cli.config import DEFAULT_CONFIG
    assert DEFAULT_CONFIG["kanban"]["main_green_close"] == "refuse"


@pytest.mark.parametrize("checker_text", [None, "X = 1\n", "raise RuntimeError('broken checker')\n"])
def test_missing_old_or_broken_checker_is_inert(fleet, checker_text):
    conn, checker, _guard, _mp = fleet
    if checker_text is not None:
        _install(checker, checker_text)
    assert kb.create_task(conn, title="new", body=WAITS, assignee="human", require_home=False)


def test_kanban_create_tool_is_refused(fleet):
    _conn, checker, _guard, _mp = fleet
    _install(checker, STUB)
    from tools import kanban_tools
    out = json.loads(kanban_tools._handle_create({"title": "tool card", "assignee": "human", "body": WAITS,
                                                  "unhomed": True, "board": "default"}))
    assert "close-on-main-green" in json.dumps(out), out


@pytest.mark.parametrize("card", sorted(BODIES))
def test_the_five_bodies_are_refused_by_the_real_checker(fleet, card):
    conn, checker, _guard, _mp = fleet
    text = _real_checker_text()
    if text is None:
        pytest.skip(f"set OPERATOR_CI_WAIT_PY to a hermes-home checker with close_line_refusal ({REAL_CHECKER!r})")
    _install(checker, text)
    with pytest.raises(ValueError, match="BLOCKED by close-on-main-green"):
        kb.create_task(conn, title=card, body=BODIES[card], assignee="human", require_home=False)
    tid = kb.create_task(conn, title="scratch", body=CLEAN, assignee="human", require_home=False)
    with pytest.raises(ValueError, match="BLOCKED by close-on-main-green"):
        kb.edit_task(conn, tid, body=BODIES[card])
    # the fix the message asks for: close on the PR's own CI plus the regression test
    fixed = "\n".join(ln for ln in BODIES[card].splitlines()
                      if not ln.startswith("Done") and "closes on" not in ln) + "\n" + CLEAN.splitlines()[1]
    assert kb.create_task(conn, title=card + " fixed", body=fixed, assignee="human", require_home=False)


def test_cli_edit_refused_body_changes_no_other_field(fleet):
    """Prism 7d7839735a85: --priority with a refused --body must not commit the priority."""
    import argparse

    from hermes_cli import kanban as kc
    conn, checker, _guard, _mp = fleet
    _install(checker, STUB)
    tid = kb.create_task(conn, title="scratch", body=CLEAN, assignee="human", require_home=False, priority=0)
    body = kb.get_task(conn, tid).body
    root = argparse.ArgumentParser(prog="hermes")
    kc.build_parser(root.add_subparsers())
    args = root.parse_args(["kanban", "edit", tid, "--priority", "999", "--body", WAITS])
    assert kc._cmd_edit(args) == 2
    task = kb.get_task(conn, tid)
    assert (task.priority, task.body) == (0, body)
