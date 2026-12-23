"""D7 slice G1 (t_d6544211): every notify.py spawn of the gateway and board senders names its producer.

Each case runs the real send function against a stub notify.py that records the environment it was
started with. A sender without NOTIFY_PRODUCER is booked by notify.py as ``hermes_cli.main``.
"""

import ast
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from gateway import kanban_boomerang_wake as bw
from gateway import kanban_watchers as kw
from hermes_cli import kanban as kc
from hermes_cli import kanban_budget as kbud
from plugins.blackbox import sentinel

ROOT = Path(__file__).resolve().parents[2]
SENDER_FILES = (
    "hermes_cli/kanban.py",
    "hermes_cli/kanban_budget.py",
    "gateway/kanban_watchers.py",
    "gateway/kanban_boomerang_wake.py",
    "plugins/blackbox/sentinel.py",
)


@pytest.fixture
def sends(monkeypatch, tmp_path):
    """Stub notify.py on every lookup path; returns a reader of the producers it was started with."""
    log = tmp_path / "producers.log"
    script = tmp_path / "notify.py"
    script.write_text(
        "import os\n"
        f"open({str(log)!r}, 'a').write(os.environ.get('NOTIFY_PRODUCER', '-') + '\\n')\n",
        encoding="utf-8",
    )
    # An inherited name must not leak into these sends.
    monkeypatch.setenv("NOTIFY_PRODUCER", "inherited-from-parent")
    monkeypatch.setattr(kc, "_notify_script_path", lambda: str(script))
    monkeypatch.setattr(kbud, "_notify_script_path", lambda home=None: str(script))
    monkeypatch.setattr(kw, "_alert_notify_script", lambda: script)
    monkeypatch.setattr(sentinel, "_notify_script", lambda: script)
    return SimpleNamespace(
        script=script,
        producers=lambda: log.read_text(encoding="utf-8").splitlines() if log.exists() else [],
    )


def _boomerang_logs(_script):
    before = set(threading.enumerate())
    bw._default_post_logs("line")
    for t in set(threading.enumerate()) - before:
        t.join(30)


CASES = {
    "review-stale": (
        lambda s: kc._send_review_stale_alert(
            [{"task_id": "t_1", "assignee": None, "age_minutes": 5, "reason": "x"}]),
        "kanban-review-lane"),
    "budget-paused": (lambda s: kbud._page_paused("b", 2.0, 1.0, 24), "kanban-budget"),
    "budget-recovered": (lambda s: kbud._page_recovered("b", 0.5, 1.0, 24), "kanban-budget"),
    "board-helper-default": (lambda s: kbud._run_notify([sys.executable, str(s)]), "kanban-board"),
    "workspace-refusal": (lambda s: kw._send_workspace_refusal_alert("b", "why"), "kanban-dispatcher"),
    "proc-slots": (
        lambda s: kw._send_proc_slot_alert(SimpleNamespace(last_reason="r")), "kanban-dispatcher"),
    "guard-stuck": (
        lambda s: kw._send_guard_stuck_alert("b", {
            "task_id": "t_1", "reason": "prior_worker_still_alive", "prev_pid": 1, "clear_verb": "v"}),
        "kanban-dispatcher"),
    "gateway-helper-default": (lambda s: kw._notify_send(s, "m", ["--target", "1"]), "gateway"),
    "boomerang-logs": (_boomerang_logs, "boomerang-wake"),
    "boomerang-alerts": (lambda s: bw._default_post_alerts("line"), "boomerang-wake"),
    "unpriced-model": (lambda s: sentinel.send_alert("m", "p"), "blackbox-pricing-sentinel"),
}


@pytest.mark.parametrize("case", sorted(CASES))
def test_each_notify_spawn_carries_its_producer(case, sends):
    send, producer = CASES[case]
    send(sends.script)
    assert sends.producers() == [producer]


def _spawns_without_producer(source: str) -> list:
    """Lines of ``subprocess.run/Popen`` calls that pass ``--send`` or a caller's argv and no NOTIFY_PRODUCER."""
    missing = []
    for node in ast.walk(ast.parse(source)):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr in ("run", "Popen", "call", "check_call", "check_output")
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "subprocess"
                and node.args):
            continue
        argv = node.args[0]
        is_notify = (isinstance(argv, ast.Name) and argv.id == "argv") or any(
            isinstance(n, ast.Constant) and n.value == "--send" for n in ast.walk(argv))
        env = next((k.value for k in node.keywords if k.arg == "env"), None)
        named = env is not None and any(
            isinstance(n, ast.keyword) and n.arg == "NOTIFY_PRODUCER" for n in ast.walk(env))
        if is_notify and not named:
            missing.append(node.lineno)
    return missing


@pytest.mark.parametrize("rel", SENDER_FILES)
def test_no_unnamed_notify_spawn_in_source(rel):
    """A new notify.py spawn added to these files must name its producer too."""
    assert _spawns_without_producer((ROOT / rel).read_text(encoding="utf-8")) == []
