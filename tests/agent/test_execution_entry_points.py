"""Every way of starting work says what it is (design note D3, slice D3-15).

Each entry point is run, not imitated: the process ones in a process of their own, stopped by a probe at the first call
after the grant is claimed.
"""
from __future__ import annotations

import contextvars
import json
import logging
import os
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent import delegation_context as dc
from agent import execution as ex

_REPO_ROOT = Path(__file__).resolve().parents[2]
_PREDICATES = (dc.is_delegated_child_context, dc.owns_kanban_worker_authority, dc.is_dispatcher_owned_worker_context,
               dc.owned_kanban_task, dc.is_delegated_child_process_context, dc.explicit_board_intent_is_pinned)


@pytest.fixture
def clean(monkeypatch, tmp_path):
    for key in (*dc.KANBAN_ENV_KEYS, dc.DELEGATED_CHILD_ENV_MARKER, "HERMES_SESSION_ID", "HERMES_IGNORE_USER_CONFIG"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(ex, "_PROCESS", ex._UNKNOWN, raising=False)
    monkeypatch.setattr(dc, "_LOGGED_MISMATCHES", set(), raising=False)
    monkeypatch.delenv("HERMES_CONFIG_BACKEND", raising=False)
    _forget_the_switch()
    return monkeypatch


@pytest.fixture
def worker(clean):
    """This process, booted as the worker of card t_1."""
    clean.setenv("HERMES_KANBAN_TASK", "t_1")
    clean.setenv(dc.KANBAN_OWNER_PID_ENV, dc.KANBAN_OWNER_PID_PENDING)
    dc.claim_kanban_worker_authority()
    ex.enter_process(ex.from_process_env())
    return clean


def _forget_the_switch() -> None:
    """What a new process starts with: the switch is read once per process and profile."""
    dc._MODES.clear()
    dc._OFF_HOMES.clear()


def _switch(mode: str) -> None:
    _forget_the_switch()
    (Path(os.environ["HERMES_HOME"]) / "config.yaml").write_text(f"records: {{executions: '{mode}'}}\n", encoding="utf-8")


def _answers() -> list:
    return [predicate() for predicate in _PREDICATES]


_REPORT = """
import json, os, subprocess, sys
def report(*_a, **_k):
    from agent.execution import current
    now = current()
    print("REPORT", json.dumps([now.kind, now.owns_card, now.task_id, now.run_id]), flush=True)
    import hermes_logging
    hermes_logging.flush_log_queue()  # os._exit does not
    if len(sys.argv) < 2 or sys.argv[1] != "nested":
        subprocess.run([sys.executable, "-c", "import sys; sys.argv = ['hermes', 'nested']\\n" + NESTED], check=True)
    os._exit(0)
"""
_CLI = "import hermes_cli.main\nreport()"
# The far half of the loop stub: it stamps its own pid, then runs the CLI. Only the link, the home and the commit are faked.
_LOOP_REMOTE = """
from pathlib import Path
from types import SimpleNamespace
from hermes_cli import kanban_loop_remote as m
home = Path(os.environ["HERMES_HOME"], "runs", "r1", "profiles", "p")
home.mkdir(parents=True)
start = {"env": {"HERMES_KANBAN_TASK": "t_1", "HERMES_KANBAN_WORKSPACE": os.getcwd()}, "secret_names": [], "argv": []}
m.Spool = lambda *_: SimpleNamespace(read_start=lambda: start, watch=lambda: None, request=lambda *_a, **_k: None)
m.check_ready, m.make_home, m.forward_board = (lambda _: None), (lambda *_: home), report
sys.argv = ["hermes", str(home)]  # its supervisor names the run's directory
m.main()
"""


_LOOP_STUB = """
from hermes_cli import kanban_loop_stub as m, pinned_imports; m.loop_env = report
pinned_imports.pin_imports = lambda *_: None  # else it runs the last commit, not this tree
m.main()
"""
_NATIVE = "from hermes_cli import kanban_native_worker as m; m.worker_command = report; m.run()"
_UNIT = "import hermes_cli.main; from tools import delegation_unit_worker as m; m.read_unit = report; m.run()"
_DETACHED = "from tools import delegate_detached as m; m._child_main = report; m.main(['--job', 'x'])"
# ``hermes-acp``'s own main, which goes through ``hermes_cli.main``; stopped where ``--check`` would look at the packages.
_ACP = """
from acp_adapter import entry as m
def stop():
    sys.argv = ["x", "nested"]
    report()
m._run_check = stop
sys.argv = ["hermes-acp", "--check"]
m.main()
"""
# Stopped at the first call after it has dropped the card's variables from its environment.
_CLIENT = """
from hermes_cli import kanban_worker_client as m
m._register_worker = lambda *_: True
def stop(*_):
    print("LEFT", sorted(k for k in os.environ if k in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID")), flush=True)
    report()
m.run = stop
m.main()
"""
# ``python batch_runner.py``, stopped once its pool is up. First what a process of that pool answers: the agents run there.
_BATCH = """
import multiprocessing, runpy
from pathlib import Path
from agent.delegation_context import is_dispatcher_owned_worker_context, owns_kanban_worker_authority
from agent.execution import current
start_pool = multiprocessing.Pool
def pool(**how):
    with start_pool(**how) as started:
        now = started.apply(current)
        may_act = [started.apply(owns_kanban_worker_authority), started.apply(is_dispatcher_owned_worker_context)]
    print("POOL", json.dumps([now.kind, now.owns_card, now.task_id, now.run_id, *may_act]), flush=True)
    sys.argv = ["x", "nested"]
    report()
multiprocessing.Pool = pool
runner = os.path.abspath("batch_runner.py")
sys.path.insert(0, os.getcwd())
os.chdir(os.environ["HERMES_HOME"])  # it writes ./data
Path("prompts.jsonl").write_text('{"prompt": "x"}\\n', encoding="utf-8")
sys.argv = [runner, "--dataset_file=prompts.jsonl", "--batch_size=1", "--run_name=x", "--num_workers=1"]
runpy.run_path(runner, run_name="__main__")
"""
# The TUI's stdio backend and its slash worker, as ``python -m`` starts them. Each is stopped after its heavy imports.
_TUI = "from tui_gateway import entry as m; m._claim_launch_home = report; m.main()"
_SLASH = """
from tui_gateway import slash_worker as m
def stop():
    sys.argv = ["x", "nested"]
    report()
m._prepare_slash_worker_runtime = stop
sys.argv = ["x", "--session-key", "s"]
m.main()
"""
_UNSTAMPED = [
    pytest.param(_TUI, id="tui"),
    pytest.param(_SLASH, id="slash-worker"),
    pytest.param("from agent.transports import hermes_tools_mcp_server as m; m._build_server = report; m.main()",
                 id="codex-tools-server"),  # codex_app_server hands the card to this process alone
    pytest.param("from agent import legacy_cli as m; m.main(['-q', 'x'], run=report)", id="hermes-agent"),
    pytest.param("from tui_gateway import compute_host as m; m.run_host = report; m.main([])",
                 id="compute-host"),  # HostSupervisor starts it with this process's environment, unsealed
    pytest.param("import fire, runpy; fire.Fire = report; runpy.run_path('cli.py', run_name='__main__')", id="cli.py"),
]


# Stamped with its own pid where asked, then: does a profile limited to the file tools still get the kanban ones, and may
# this process resume a worker's transcript?
_GRANTED = f"""
if os.environ.pop("STAMP", ""):
    os.environ[{dc.KANBAN_OWNER_PID_ENV!r}] = str(os.getpid())
def report(*_a, **_k):
    from types import SimpleNamespace
    from tools.toolsets import _select_tool_names
    from hermes_cli.kanban_resume_guard import kanban_resume_refusal
    store = SimpleNamespace(is_kanban_owned_session=lambda _s: True)
    print("GRANTED", "kanban_complete" in _select_tool_names(["file"], None, True),
          kanban_resume_refusal(store, "worker-1") is None, flush=True)
    os._exit(0)
"""


_DISPATCHED = {"HERMES_KANBAN_TASK": "t_1", "HERMES_KANBAN_RUN_ID": "7", dc.KANBAN_OWNER_PID_ENV: dc.KANBAN_OWNER_PID_PENDING}


@pytest.mark.parametrize(("start", "kind", "given"), [
    pytest.param(_CLI, "dispatched_worker", _DISPATCHED, id="cli"),
    pytest.param(_LOOP_STUB, "dispatched_worker", _DISPATCHED, id="loop-stub"),
    pytest.param(_NATIVE, "dispatched_worker", _DISPATCHED, id="native"),
    pytest.param(_UNIT, "delegation_unit", _DISPATCHED, id="unit"),
    # Its card comes in the frame, after the start (without the run id: the stub keeps that). So nothing of a card is
    # given here, or a module that entered before the frame was read would look right. It calls os.setsid: POSIX.
    pytest.param(_LOOP_REMOTE, "dispatched_worker", {}, id="loop-remote", marks=pytest.mark.platforms("posix")),
])
def test_a_worker_process_owns_its_card_and_a_hermes_started_from_it_does_not(clean, start, kind, given):
    run = 7 if given else None
    nested = f"NESTED = ''\n{_REPORT}\n{_CLI}"
    done = subprocess.run(
        [sys.executable, "-c", f"NESTED = {nested!r}\n{_REPORT}\nsys.argv = ['hermes']\n{start}"], cwd=_REPO_ROOT,
        env={**os.environ, **given}, capture_output=True, text=True, encoding="utf-8", timeout=120, check=False)
    reports = [json.loads(line[7:]) for line in done.stdout.splitlines() if line.startswith("REPORT ")]
    assert reports == [[kind, True, "t_1", run], ["nested", False, "t_1", run]], done.stderr[-3000:]


def _state(start: str, *, mark: str = "REPORT ", **card: str) -> str:
    """The report of a process that runs *start*, given *card*'s variables and nothing else of a card."""
    done = subprocess.run([sys.executable, "-c", f"{_REPORT}\nsys.argv = ['x', 'nested']\n{start}"], cwd=_REPO_ROOT,
                          env={**os.environ, **card}, stdout=subprocess.PIPE, text=True, encoding="utf-8", timeout=120,
                          stderr=subprocess.STDOUT, check=False)  # loading tui_gateway sends print() to stderr
    found = [line for line in done.stdout.splitlines() if line.startswith(mark)]
    return found[0] if found else done.stdout[-3000:]


@pytest.mark.parametrize("start", _UNSTAMPED)
def test_a_process_given_a_card_without_an_owner_stamp_does_not_own_it(clean, start):
    assert _state(start, HERMES_KANBAN_TASK="t_1") == 'REPORT ["nested", false, "t_1", null]'


@pytest.mark.parametrize("start", [pytest.param(_TUI, id="tui"), pytest.param(_SLASH, id="slash-worker")])
@pytest.mark.parametrize(("card", "granted"), [
    pytest.param({}, False, id="no-card"),
    pytest.param({"HERMES_KANBAN_TASK": "t_1"}, False, id="unstamped"),  # D3-18: the variable alone is no grant
    pytest.param({"HERMES_KANBAN_TASK": "t_1", "STAMP": "own"}, True, id="stamped"),
])
def test_a_tui_process_has_a_workers_tools_and_transcripts_only_for_a_card_it_owns(clean, start, card, granted):
    assert _state(f"{_GRANTED}\n{start}", mark="GRANTED ", **card) == f"GRANTED {granted} {granted}"


@pytest.mark.parametrize("start", [pytest.param(_ACP, id="hermes-acp"), pytest.param(_BATCH, id="batch-runner")])
@pytest.mark.parametrize(("owner", "expected"), [
    (dc.KANBAN_OWNER_PID_PENDING, '["dispatched_worker", true, "t_1", 7]'),
    ("", '["nested", false, "t_1", 7]'), ("1", '["nested", false, "t_1", 7]')])
def test_a_process_below_a_card_says_which(clean, start, owner, expected):
    """Started by a worker's shell (*owner* is another pid), or as the first process of a grant."""
    assert _state(start, **{**_DISPATCHED, dc.KANBAN_OWNER_PID_ENV: owner}) == f"REPORT {expected}"


@pytest.mark.parametrize("method", [
    "spawn", *(pytest.param(how, marks=pytest.mark.platforms("posix")) for how in ("fork", "forkserver"))])
@pytest.mark.parametrize("owner", [dc.KANBAN_OWNER_PID_PENDING, "1", ""])
def test_the_processes_of_a_batch_run_are_below_the_card_and_never_own_it(clean, owner, method):
    """The agents run in the pool. No pool process may claim the batch worker’s card.
    The last two are the predicates, which read the variables while ``records.executions`` is off, as it is here."""
    start = f"import multiprocessing; multiprocessing.set_start_method({method!r})\n{_BATCH}"
    assert _state(start, mark="POOL ", **{**_DISPATCHED, dc.KANBAN_OWNER_PID_ENV: owner}) == \
        'POOL ["nested", false, "t_1", 7, false, false]'


# What an agent of the pool can do to the card, on a real board. Importing run_agent loads the profile's .env, as the
# pool's own task does.
_POOL_ACTS = """
import json, os, time
from types import SimpleNamespace
def act():
    import run_agent
    from tools import kanban_tools as kt
    agent = SimpleNamespace(session_id="s", _session_db=None)
    agent._persist_session_activity_if_due = lambda: None
    run_agent.AIAgent._touch_activity(agent, "calling the model")
    while kt._auto_heartbeat.busy:
        time.sleep(0.05)
    card = os.environ["HERMES_KANBAN_TASK"]
    return [json.loads(kt._handle_comment({"task_id": card, "body": "from the pool"})),
            json.loads(kt._handle_complete({"task_id": card, "summary": "from the pool"}))]
"""


@pytest.mark.parametrize("dotenv", ["", f"{dc.KANBAN_OWNER_PID_ENV}=\n"], ids=["plain", "blank-stamp"])
def test_a_batch_pool_cannot_write_the_card_whatever_the_dotenv_says(clean, tmp_path, dotenv):
    from contextlib import closing

    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect

    clean.setenv("HERMES_KANBAN_HOME", str(tmp_path))
    clean.setenv("HERMES_KANBAN_DB", str(tmp_path / "kanban.db"))
    kb.init_db()
    with closing(connect()) as conn:
        card = kb.claim_task(conn, kb.create_task(conn, title="x", assignee="default"))
        before = (kb.get_task(conn, card.id), kb.list_comments(conn, card.id), kb.list_events(conn, card.id))
    (tmp_path / ".env").write_text(dotenv, encoding="utf-8")
    (tmp_path / "pool_acts.py").write_text(_POOL_ACTS, encoding="utf-8")
    batch = _BATCH.replace("started.apply(current)", "started.apply(current); acts = started.apply(pool_acts.act)")
    start = (f"import multiprocessing; multiprocessing.set_start_method('spawn')\n"
             f"sys.path.insert(0, {str(tmp_path)!r}); import pool_acts\n"
             + batch.replace('print("POOL",', 'print("ACTS", json.dumps(acts), flush=True); print("POOL",'))
    said = _state(start, mark="ACTS ", **{
        **_DISPATCHED, "HERMES_KANBAN_TASK": card.id, "HERMES_KANBAN_RUN_ID": str(card.current_run_id),
        "HERMES_KANBAN_CLAIM_LOCK": card.claim_lock})
    with closing(connect()) as conn:
        after = (kb.get_task(conn, card.id), kb.list_comments(conn, card.id), kb.list_events(conn, card.id))
    assert after == before, said
    assert said.count("does not own") == 2, said


def test_the_worker_client_keeps_its_card_after_it_drops_the_variables(clean, tmp_path):
    """The owner it may start must not inherit them; the client itself is still the worker of that card."""
    card = {**_DISPATCHED, "HERMES_KANBAN_CLAIM_LOCK": "x", "HERMES_KANBAN_DB": str(tmp_path / "kanban.db")}
    assert _state(_CLIENT, mark="LEFT ", **card) == "LEFT []"
    assert _state(_CLIENT, **card) == 'REPORT ["dispatched_worker", true, "t_1", 7]'


def test_a_detached_delegation_is_a_delegation_unit_and_owns_no_card(clean):
    """``spawn_child`` seals the environment: a card its starter was given arrives with the starter's pid as owner."""
    assert _state(_DETACHED, HERMES_KANBAN_TASK="t_1", **{dc.KANBAN_OWNER_PID_ENV: "1"}) == \
        'REPORT ["delegation_unit", false, "t_1", null]'


@pytest.mark.parametrize("source", ["kanban", "tui"])
def test_a_gateway_managed_worker_keeps_the_card_it_is_given(clean, tmp_path, source):
    """``bind_worker_context`` puts a card in a process that no dispatcher started: the turn it runs owns that card."""
    from contextlib import closing

    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect

    clean.setenv("HERMES_KANBAN_HOME", str(tmp_path))
    clean.setenv("HERMES_KANBAN_DB", str(tmp_path / "kanban.db"))
    kb.init_db()
    with closing(connect()) as conn:
        task = kb.claim_task(conn, kb.create_task(conn, title="x", assignee="default"))
    context = {"task_id": task.id, "db": str(tmp_path / "kanban.db"), "run_id": task.current_run_id,
               "claim_lock": task.claim_lock, "workspace": str(tmp_path), "workspaces_root": str(tmp_path),
               "profile": "default", "branch": None, "tenant": None, "goal_mode": False, "max_runtime_seconds": None}
    done = subprocess.run(
        [sys.executable, "-c", _MANAGED, source, json.dumps(context if source == "kanban" else None)], cwd=_REPO_ROOT,
        env={k: v for k, v in os.environ.items() if not k.startswith("HERMES_KANBAN_")}, capture_output=True, text=True,
        encoding="utf-8", timeout=120, check=False)
    reports = [json.loads(line[7:]) for line in done.stdout.splitlines() if line.startswith("REPORT ")]
    owned = ["dispatched_worker", True, task.id, True, True, task.id]
    assert reports == [owned if source == "kanban" else ["cli", False, None, False, False, ""]], done.stderr[-3000:]


# The managed worker's own ``execute``, with ``records.executions: on`` in the config it was started with, stopped at the
# first call after the card is bound. The owner's RPC is faked: no gateway runs here.
_MANAGED = """
import json, os, sys
from agent import managed_worker as m
def report():
    from agent import delegation_context as dc
    from agent.execution import current
    now = current()
    print("REPORT", json.dumps([now.kind, now.owns_card, now.task_id, dc.owns_kanban_worker_authority(),
                                dc.is_dispatcher_owned_worker_context(), dc.owned_kanban_task()]), flush=True)
    os._exit(0)
bind = m.bind_worker_policy
def bind_then_fake(frame):  # the policy refuses to bind once the modules faked here are loaded
    bind(frame)
    from agent import runtime_session_store as store
    from terminal_backends.process_registry import process_registry
    process_registry.recover_from_checkpoint = report
    store.WorkerRPC = lambda home: lambda *a, **k: {"owner_epoch": 1}
    store.RuntimeSessionStore = lambda *a: type("Store", (), {})()
m.bind_worker_policy = bind_then_fake
scope = {"session_id": "s", "execution_id": "e", "generation": 1, "epoch": 1}
policy = {"source": sys.argv[1], "kanban_json": sys.argv[2], "config_json": '{"records": {"executions": "on"}}'}
m.execute({"home": os.environ["HERMES_HOME"], "scope": scope, "policy": policy, "route": "r", "ignore_user_config": False,
           "safe_mode": False}, None)
"""


_BOOT_FAULT = """
import agent.execution
def boom():
    raise RuntimeError("boot fault")
agent.execution.from_process_env = boom
"""


@pytest.mark.parametrize("start", [
    pytest.param(_CLI, id="cli"), pytest.param(_LOOP_STUB, id="loop-stub"), pytest.param(_NATIVE, id="native"),
    pytest.param(_UNIT, id="unit"), pytest.param(_DETACHED, id="detached"), *_UNSTAMPED])
def test_a_fault_in_describing_the_process_does_not_stop_its_start(clean, tmp_path, start):
    done = subprocess.run([sys.executable, "-c", f"{_REPORT}\n{_BOOT_FAULT}\nsys.argv = ['x', 'nested']\n{start}"],
                          cwd=_REPO_ROOT, env={**os.environ, "HERMES_KANBAN_TASK": "t_1"}, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, text=True, encoding="utf-8", timeout=120, check=False)
    assert 'REPORT ["unknown", false, null, null]' in done.stdout, done.stdout[-3000:]
    logs = [path.read_text(encoding="utf-8") for path in tmp_path.rglob("agent.log")]  # once logging is set up
    assert "".join([done.stdout, *logs]).count("RuntimeError('boot fault')") == 1  # and says so, once


@pytest.mark.parametrize("start", [
    pytest.param(_CLI, id="cli"), pytest.param(_LOOP_STUB, id="loop-stub"), pytest.param(_NATIVE, id="native"),
    pytest.param(_UNIT, id="unit"), pytest.param(_DETACHED, id="detached"), *_UNSTAMPED])
def test_a_boot_fault_that_cannot_be_logged_does_not_stop_the_start_either(clean, start):
    assert _state(f"{_BOOT_FAULT}\nagent.execution._log.warning = boom\n{start}", HERMES_KANBAN_TASK="t_1") == \
        'REPORT ["unknown", false, null, null]'


def test_a_fault_in_describing_a_managed_worker_does_not_stop_its_start(clean):
    done = subprocess.run([sys.executable, "-c", f"{_BOOT_FAULT}\n{_MANAGED}", "tui", "null"], cwd=_REPO_ROOT,
                          capture_output=True, text=True, encoding="utf-8", timeout=120, check=False)
    assert 'REPORT ["unknown", false, null, false, false, ""]' in done.stdout, done.stderr[-3000:]


@pytest.mark.parametrize("changed_by", ["dotenv", "code"])
def test_a_comment_names_the_run_of_the_card_the_process_entered(clean, tmp_path, changed_by):
    from hermes_cli.env_loader import load_hermes_dotenv
    from hermes_cli.kanban_identity import resolve_comment_provenance

    other = {"HERMES_KANBAN_TASK": "t_2", "HERMES_KANBAN_RUN_ID": "8"}
    for name, value in {**_DISPATCHED, dc.KANBAN_OWNER_PID_ENV: str(os.getpid())}.items():
        clean.setenv(name, value)
    ex.enter_process_from_env()
    if changed_by == "dotenv":
        (tmp_path / ".env").write_text("".join(f"{k}={v}\n" for k, v in other.items()), encoding="utf-8")
        load_hermes_dotenv(hermes_home=tmp_path)
    else:
        for name, value in other.items():
            clean.setenv(name, value)
    assert resolve_comment_provenance("t_1")[0] == 7
    assert resolve_comment_provenance("t_2")[0] is None
    assert resolve_comment_provenance("t_2", env=other)[0] == 8  # a described environment answers for itself


def test_a_delegate_child_is_a_child_of_what_started_it(worker):
    parent = ex.current()
    with dc.delegated_child_context("s_child"):
        child = ex.current()
        with dc.delegated_child_context("s_grandchild"):
            grandchild = ex.current()
    assert (child.kind, child.parent_id, child.session_id, child.task_id, child.owns_card) == (
        "delegate_child", parent.execution_id, "s_child", "t_1", False)
    assert (grandchild.kind, grandchild.parent_id) == ("delegate_child", child.execution_id)
    assert ex.current() is parent and parent.owns_card


def test_a_cron_job_run_inside_a_worker_does_not_own_the_card(worker):
    from cron.scheduler import _CronRunScope

    scope = _CronRunScope({}, "job-1", "x")
    scope.enter("cron_job-1_now")
    job = ex.current()
    scope.exit()
    assert (job.kind, job.session_id, job.owns_card) == ("cron_job", "cron_job-1_now", False)
    assert job.parent_id == ex.current().execution_id and ex.current().owns_card


def test_a_gateway_turn_lasts_as_long_as_its_session_binding(clean):
    from gateway import session_context as sc

    ex.enter_process(ex.from_process_env())
    process = ex.current()
    tokens = sc.set_session_vars(session_key="k1", session_id="s_1")
    first = ex.current()
    assert (first.kind, first.session_id, first.parent_id, first.owns_card) == (
        "gateway_turn", "s_1", process.execution_id, False)

    def next_message():  # its task starts with a copy of the first turn's context
        sc.set_session_vars(session_key="k2", session_id="s_2")
        second = [e.session_id for e in ex.lineage()[1:]]
        sc.reset_session_vars()
        return second, ex.current()

    assert contextvars.copy_context().run(next_message) == (["s_2"], process)
    inner = sc.set_session_vars(session_key="k3", session_id="s_3")
    sc.restore_session_vars(inner)
    assert ex.current() is first
    sc.clear_session_vars(tokens)
    assert ex.current() is process


def test_a_worker_that_binds_the_chat_it_reports_to_keeps_its_card(worker):
    from gateway import session_context as sc

    tokens = sc.set_session_vars(session_key="k1", session_id="s_1")
    assert ex.current().owns_card
    sc.restore_session_vars(tokens)


def test_a_new_thread_is_still_the_process_and_a_copied_context_still_the_child(worker):
    seen = {}

    def look(name):
        seen[name] = (ex.current().kind, ex.current().owns_card)

    with dc.delegated_child_context("s_child"):
        threads = [threading.Thread(target=look, args=("bare",)),
                   threading.Thread(target=contextvars.copy_context().run, args=(look, "copied"))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
    assert seen == {"bare": ("dispatched_worker", True), "copied": ("delegate_child", False)}


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("entered", ["process", "context"])
def test_a_forked_child_of_a_worker_owns_nothing(worker, request, entered):
    """Prism f09196ad711f: the child inherits the value, and a context copied before the fork, but not the pid. Entering
    the inherited value in the child does not bring the card back (0b7da8b0477e)."""
    _switch("on")
    parent = ex.current()
    if entered == "context":
        worker.setattr(ex, "_PROCESS", ex._UNKNOWN)
        request.addfinalizer(lambda token=ex.push(parent): ex.pop(token))
    copied = contextvars.copy_context()

    def look():
        now = ex.current()
        return [now.kind, now.owns_card, now.parent_id, any(e.owns_card for e in ex.lineage()),
                dc.owns_kanban_worker_authority(), dc.is_dispatcher_owned_worker_context(), dc.owned_kanban_task()]

    assert look()[3:] == [True, True, True, "t_1"]
    read, write = os.pipe()
    pid = os.fork()  # windows-footgun: ok — posix-only test
    if pid == 0:
        try:
            seen = [look(), copied.run(look)]
            with ex.enter(parent):
                seen.append(look())
            ex.enter_process(parent)
            os.write(write, json.dumps([*seen, look()]).encode())
        finally:
            os._exit(0)
    os.close(write)
    os.waitpid(pid, 0)
    with os.fdopen(read, encoding="utf-8") as pipe:
        answers = json.loads(pipe.read())
    assert answers == [["nested", False, parent.execution_id, False, False, False, ""]] * 4
    assert look()[3:] == [True, True, True, "t_1"]


def _in_delegate(ask):
    with dc.delegated_child_context("s_child"):
        return ask()


def _in_cron(ask):
    with dc.non_dispatcher_owned_context():
        return ask()


def _in_turn(ask):
    from gateway import session_context as sc

    tokens = sc.set_session_vars(session_key="k", session_id="s")
    try:
        return ask()
    finally:
        sc.clear_session_vars(tokens)


def _in_thread(ask):
    out = []
    thread = threading.Thread(target=lambda: out.append(ask()))
    thread.start()
    thread.join(10)
    return out[0]


_PLACES = {
    "process": lambda ask: ask(), "delegate": _in_delegate, "cron": _in_cron, "turn": _in_turn, "thread": _in_thread,
    "cron in delegate": lambda ask: _in_delegate(lambda: _in_cron(ask)),
    "delegate in cron": lambda ask: _in_cron(lambda: _in_delegate(ask)),
    "delegate in turn": lambda ask: _in_turn(lambda: _in_delegate(ask)),
    "turn in delegate": lambda ask: _in_delegate(lambda: _in_turn(ask)),
}


@pytest.mark.parametrize("place", _PLACES)
@pytest.mark.parametrize("marker", [None, "/some/root"])
@pytest.mark.parametrize(("task", "owner"), [
    (None, None), ("t_1", None), ("t_1", "pending"), ("t_1", "claimed"), ("t_1", "1"), ("t_1", "junk")])
def test_both_answers_agree_in_every_case(clean, caplog, task, owner, marker, place):
    for key, value in (("HERMES_KANBAN_TASK", task), (dc.DELEGATED_CHILD_ENV_MARKER, marker),
                       (dc.KANBAN_OWNER_PID_ENV, str(os.getpid()) if owner == "claimed" else owner)):
        if value is not None:
            clean.setenv(key, value)
    ex.enter_process(ex.from_process_env())
    answers = {}
    for mode in ("off", "shadow", "on"):
        _switch(mode)
        answers[mode] = _PLACES[place](_answers)
    assert answers["off"] == answers["shadow"] == answers["on"]
    assert "record_mismatch" not in caplog.text


def test_shadow_logs_a_difference_once_per_caller_and_keeps_the_old_answer(clean, caplog, worker_pid):
    clean.setenv("HERMES_KANBAN_TASK", "t_1")  # and no entry point ran
    _switch("shadow")
    with caplog.at_level(logging.WARNING, logger=dc.__name__):
        assert [dc.owned_kanban_task() for _ in range(3)] == ["t_1"] * 3
    [line] = [r.getMessage() for r in caplog.records]
    assert line.startswith("record_mismatch name=executions key=owned_kanban_task old='t_1' new='' kind=unknown")
    assert Path(__file__).name in line
    _switch("on")
    assert dc.owned_kanban_task() == ""


def _boom(*_a, **_k):
    raise RuntimeError("boom")


@pytest.mark.parametrize("mode", ["off", "shadow"])
@pytest.mark.parametrize("place", ["process", "delegate", "cron", "turn"])
@pytest.mark.parametrize(("module", "name", "broken"), [
    (ex, "lineage", _boom), (ex, "current", _boom), (ex, "current", lambda: None), (dc._log, "warning", _boom)],
    ids=["lineage", "current", "current-none", "logger"])
def test_a_fault_in_the_new_code_never_reaches_the_caller(worker, mode, place, module, name, broken):
    """Neither a question nor the start of a child, a cron job or a turn."""
    ex.enter_process(ex._UNKNOWN)  # the two answers differ, so shadow gets as far as the logger
    _switch("off")
    expected = _PLACES[place](_answers)
    _switch(mode)
    worker.setattr(module, name, broken)
    assert _PLACES[place](_answers) == expected


def _no_id(monkeypatch, fault):
    def fail():
        raise fault
    monkeypatch.setattr(ex, "uuid", SimpleNamespace(uuid4=fail))


@pytest.mark.parametrize("mode", ["absent", "off", "shadow"])
@pytest.mark.parametrize("place", ["delegate", "cron", "turn"])
def test_a_start_that_gets_no_execution_id_goes_on_as_what_it_is(clean, caplog, mode, place):
    if mode != "absent":
        _switch(mode)
    process = ex.current()
    before = _answers(), _bound()
    expected = _PLACES[place](_answers)
    _no_id(clean, OSError("no entropy"))
    kind = {"delegate": "delegate_child", "cron": "cron_job", "turn": "gateway_turn"}[place]
    assert _PLACES[place](lambda: (ex.current().kind, ex.current().execution_id, len(ex.lineage()))) == (kind, "unknown", 2)
    [line] = [r.getMessage() for r in caplog.records]
    assert line.startswith("execution unknown: a ") and "no entropy" in line
    assert _PLACES[place](_answers) == expected
    assert (_answers(), _bound()) == before
    assert ex.lineage() == (process,)


def _booted_with(clean, tmp_path, owner):
    """This process below card t_1, started with *owner* as the stamp: its own pid, another one, or no card at all."""
    if owner:
        for name, value in {**_DISPATCHED, dc.KANBAN_OWNER_PID_ENV: str(os.getpid()) if owner == "ours" else owner,
                            "HERMES_KANBAN_DB": str(tmp_path / "kanban.db")}.items():
            clean.setenv(name, value)
    ex.enter_process_from_env()


@pytest.mark.parametrize("place", [place for place in _PLACES if place not in ("process", "thread")])
@pytest.mark.parametrize("owner", ["ours", "1", None], ids=["worker", "below-a-worker", "no-card"])
def test_every_answer_of_a_start_without_an_execution_id_is_the_flags_answer(clean, caplog, tmp_path, owner, place):
    def ask():
        return {**dict(zip((p.__name__ for p in _PREDICATES), _answers())),
                "kanban_path_is_fenced": dc.kanban_path_is_fenced(tmp_path / "kanban.db")}

    _booted_with(clean, tmp_path, owner)
    _no_id(clean, OSError("no entropy"))
    answers = {}
    for mode in ("off", "shadow", "on"):
        _switch(mode)
        answers[mode] = _PLACES[place](ask)
    assert answers["on"] == answers["off"] == answers["shadow"]
    assert answers["on"]["kanban_path_is_fenced"] is ("delegate" in place)
    assert "record_mismatch" not in caplog.text


@pytest.mark.parametrize("fault", ["id", "current"])
@pytest.mark.parametrize(("place", "owner"), [("delegate", "ours"), ("cron", "ours"), ("turn", "1")])
def test_a_start_without_an_execution_id_stays_under_its_card(clean, tmp_path, place, owner, fault):
    """The guards that refuse on the card (another board, a signing grant, a model change) ask ``task_id``."""
    from tools import kanban_tools as kt

    def look():
        clean.undo_fault()
        now = ex.current()
        clean.setenv("HERMES_KANBAN_DB", str(tmp_path / "other.db"))
        with pytest.raises(kt._Reject, match="board pin changed"), kt._board(None, verb="show"):
            pass
        clean.setenv("HERMES_KANBAN_DB", str(tmp_path / "kanban.db"))
        return now.kind, now.session_id, now.task_id, now.run_id, now.board_pin, now.owns_card

    clean.delenv("HERMES_KANBAN_SANDBOX", raising=False)  # kanban-sandbox: off — the pin guard is skipped in it; the pins are in tmp_path
    _booted_with(clean, tmp_path, owner)
    uuid, current = ex.uuid, ex.current
    clean.undo_fault = lambda: (clean.setattr(ex, "uuid", uuid), clean.setattr(ex, "current", current))
    expected = _PLACES[place](look)
    if fault == "id":
        _no_id(clean, OSError("no entropy"))
    else:
        clean.setattr(ex, "current", _boom)
    assert _PLACES[place](look) == expected
    assert expected[2:] == ("t_1", 7, str(tmp_path / "kanban.db"), False)


def test_work_started_by_a_child_without_an_execution_id_is_still_the_childs(worker):
    _switch("on")
    uuid = ex.uuid
    _no_id(worker, OSError("no entropy"))
    with dc.delegated_child_context("s_child"):
        worker.setattr(ex, "uuid", uuid)
        with dc.non_dispatcher_owned_context():
            job = ex.current()
            assert dc.is_delegated_child_context() and dc.kanban_path_is_fenced("/any/kanban.db")
    assert (job.kind, job.parent_id, job.task_id, job.owns_card) == ("cron_job", None, "t_1", False)


def _bound() -> tuple:
    from gateway import session_context as sc

    return dc._DELEGATED_CHILD_CONTEXT.get(), dc._NON_DISPATCHER_OWNED_CONTEXT.get(), sc.get_session_env("HERMES_SESSION_KEY", "") or ""


@pytest.mark.parametrize("place", ["delegate", "cron", "turn"])
def test_a_start_that_is_stopped_leaves_nothing_behind(clean, place):
    """Ctrl-C is no fault to survive: it ends the start, before the cron flag or the session key is set."""
    before = _bound()
    _no_id(clean, KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        _PLACES[place](_answers)
    assert _bound() == before and len(ex.lineage()) == 1


def test_a_turn_that_gets_no_execution_id_is_left_like_any_other(clean):
    from gateway import session_context as sc

    process = ex.current()
    _no_id(clean, OSError("no entropy"))
    outer = sc.set_session_vars(session_key="k1", session_id="s_1")
    inner = sc.set_session_vars(session_key="k2", session_id="s_2")
    assert len(ex.lineage()) == 2  # peers
    sc.restore_session_vars(inner)
    assert (len(ex.lineage()), sc.get_session_env("HERMES_SESSION_KEY")) == (2, "k1")
    sc.clear_session_vars(outer)
    assert ex.lineage() == (process,)


def test_shadow_logs_a_fault_in_the_new_answer_as_a_difference(worker, caplog):
    _switch("shadow")
    worker.setattr(ex, "lineage", _boom)
    assert dc.owns_kanban_worker_authority() is True
    [line] = [r.getMessage() for r in caplog.records]
    assert line.startswith("record_mismatch name=executions key=owns_kanban_worker_authority old=True "
                           "new=RuntimeError('boom') kind=error")


def test_a_switch_that_cannot_be_read_is_off(worker):
    from agent import safe_worker_policy as policy

    _switch("off")
    expected = _answers()
    _switch("on")
    ex.enter_process(ex._UNKNOWN)  # the two answers differ
    worker.setattr(policy, "_policy", policy._SafeWorkerPolicy(os.getpid(), False, False, "{"))
    assert _answers() == expected


@pytest.mark.parametrize("log_works", [True, False])
@pytest.mark.parametrize("place", ["process", "delegate", "cron", "turn"])
def test_an_unavailable_config_backend_is_off(worker, caplog, place, log_works):
    """``ConfigBackendUnavailable`` is a SystemExit, which ``except Exception`` lets through."""
    from hermes_cli import record_switch

    _switch("off")
    expected = _PLACES[place](_answers)
    _switch("on")
    ex.enter_process(ex._UNKNOWN)  # the two answers differ
    worker.setenv("HERMES_CONFIG_BACKEND", "no_such_backend")
    if not log_works:
        for log in (record_switch._log, dc._log):  # the first line's failure is itself a fault dc would log
            worker.setattr(log, "warning", _boom)
    assert _PLACES[place](_answers) == expected
    lines = [r.getMessage() for r in caplog.records]
    assert len(lines) == log_works and all("(ConfigBackendUnavailable); every record switch reads off" in line for line in lines)


def test_a_process_reads_the_switch_once_per_profile(clean, tmp_path):
    from hermes_cli import record_switch
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    read = []
    clean.setattr(record_switch, "active_mode", lambda name: read.append(name) or "off")
    for home in (None, tmp_path / "other", None, tmp_path / "other"):
        token = set_hermes_home_override(home)
        try:
            for _ in range(10):
                _answers()
        finally:
            reset_hermes_home_override(token)
    assert read == ["executions"] * 2


def test_the_switch_is_the_active_profiles_and_no_board_record(clean, tmp_path, worker_pid):
    from hermes_cli import record_switch
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    clean.setenv("HERMES_KANBAN_TASK", "t_1")
    _switch("on")
    assert "executions" not in record_switch.modes()
    assert dc.owned_kanban_task() == ""
    other = tmp_path / "profiles" / "other"
    other.mkdir(parents=True)
    token = set_hermes_home_override(other)
    try:
        assert dc.owned_kanban_task() == "t_1"
    finally:
        reset_hermes_home_override(token)


def test_a_process_that_may_not_read_the_profiles_config_does_not(clean, worker_pid):
    from agent import safe_worker_policy as policy

    clean.setenv("HERMES_KANBAN_TASK", "t_1")
    _switch("on")
    clean.setenv("HERMES_IGNORE_USER_CONFIG", "1")
    _forget_the_switch()
    assert dc.owned_kanban_task() == "t_1"
    clean.delenv("HERMES_IGNORE_USER_CONFIG")
    for frozen, answer in (("{}", "t_1"), ('{"records": {"executions": "on"}}', "")):  # a managed worker's own copy
        clean.setattr(policy, "_policy", policy._SafeWorkerPolicy(os.getpid(), False, False, frozen))
        _forget_the_switch()
        assert dc.owned_kanban_task() == answer
