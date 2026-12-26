"""``agent.execution``: one value that says who is running this code (design note D3, slice D3-02)."""
from __future__ import annotations

import dataclasses
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agent import delegation_context as dc
from agent import execution as ex

_REPO_ROOT = Path(__file__).resolve().parents[2]
_OWN_PID = "<own pid>"
_OTHER_PID = "<other pid>"


@pytest.fixture
def clean_env(monkeypatch):
    for key in (*dc.KANBAN_ENV_KEYS, dc.DELEGATED_CHILD_ENV_MARKER, "HERMES_SESSION_ID"):
        monkeypatch.delenv(key, raising=False)
    return monkeypatch


# (task variable, owner stamp, descendant marker) -> (kind, owns the card)
@pytest.mark.parametrize(("task", "owner", "marker", "kind", "owns"), [
    (None, None, None, "cli", False),
    ("", None, None, "cli", False),
    ("   ", None, None, "cli", False),
    (None, _OWN_PID, None, "cli", False),
    (None, None, "/some/root", "nested", False),
    ("t_1", None, None, "dispatched_worker", True),  # until slice D3-18
    ("t_1", "", None, "dispatched_worker", True),
    ("t_1", "  ", None, "dispatched_worker", True),
    ("t_1", None, "/some/root", "dispatched_worker", True),
    (" t_1 ", _OWN_PID, None, "dispatched_worker", True),
    ("t_1", f" {_OWN_PID} ", None, "dispatched_worker", True),
    ("t_1", "pending", None, "nested", False),
    ("t_1", " pending ", None, "nested", False),
    ("t_1", _OTHER_PID, None, "nested", False),
    ("t_1", "not-a-pid", None, "nested", False),
    ("t_1", "1.5", None, "nested", False),
])
def test_process_env_keeps_the_worker_authority_rule(clean_env, task, owner, marker, kind, owns):
    if owner is not None:
        owner = owner.replace(_OWN_PID, str(os.getpid())).replace(_OTHER_PID, str(os.getpid() + 1))
    for key, value in (("HERMES_KANBAN_TASK", task), (dc.KANBAN_OWNER_PID_ENV, owner),
                       (dc.DELEGATED_CHILD_ENV_MARKER, marker)):
        if value is not None:
            clean_env.setenv(key, value)

    execution = ex.from_process_env()

    assert execution.owns_card is dc.owns_kanban_worker_authority() is owns
    assert execution.kind == kind
    assert execution.kind in ex.KINDS
    assert execution.task_id == ((task or "").strip() or None)


@pytest.mark.parametrize(("raw", "run_id"), [("42", 42), (None, None), ("", None), ("junk", None)])
def test_run_id_is_a_number_or_none(clean_env, raw, run_id):
    clean_env.setenv("HERMES_KANBAN_TASK", "t_1")
    if raw is not None:
        clean_env.setenv("HERMES_KANBAN_RUN_ID", raw)
    assert ex.from_process_env().run_id == run_id


def test_session_comes_from_the_environment(clean_env):
    assert ex.from_process_env().session_id == ""
    clean_env.setenv("HERMES_SESSION_ID", "s_1")
    execution = ex.from_process_env()
    assert (execution.session_id, execution.root_session_id) == ("s_1", "s_1")


def test_outside_any_entry_the_kind_is_unknown_and_owns_nothing(clean_env):
    clean_env.setenv("HERMES_KANBAN_TASK", "t_1")  # the variables alone never answer current()
    execution = ex.current()
    assert (execution.kind, execution.owns_card, execution.task_id) == ("unknown", False, None)


def test_enter_nests_and_restores_after_an_error(clean_env):
    outer = ex.from_process_env()
    inner = dataclasses.replace(outer, execution_id="exe_inner", kind="cron_job", parent_id=outer.execution_id)
    before = ex.current()
    with ex.enter(outer) as entered:
        assert entered is outer is ex.current()
        with pytest.raises(RuntimeError), ex.enter(inner):
            assert ex.current() is inner
            raise RuntimeError
        assert ex.current() is outer
    assert ex.current() is before


def test_the_value_is_frozen(clean_env):
    with pytest.raises(dataclasses.FrozenInstanceError):
        ex.from_process_env().owns_card = True  # ty: ignore[invalid-assignment]


def _python(code: str, env: dict[str, str]) -> str:
    done = subprocess.run([sys.executable, "-c", code], cwd=_REPO_ROOT, env=env, capture_output=True,
                          text=True, encoding="utf-8", timeout=60, check=False)
    assert done.returncode == 0, done.stderr
    return done.stdout


def test_a_nested_process_with_the_parents_variables_owns_no_card(clean_env):
    """A worker claims its grant, then starts an ordinary child that inherits every variable."""
    report = ("import dataclasses, json; from agent.execution import from_process_env; "
              "print(json.dumps(dataclasses.asdict(from_process_env())), flush=True)")
    worker = (f"import subprocess, sys; from agent.delegation_context import claim_kanban_worker_authority; "
              f"assert claim_kanban_worker_authority(); report = {report!r}; exec(report); "
              f"subprocess.run([sys.executable, '-c', report], check=True)")
    env = {**os.environ, "HERMES_KANBAN_TASK": "t_1", "HERMES_KANBAN_RUN_ID": "42",
           dc.KANBAN_OWNER_PID_ENV: dc.KANBAN_OWNER_PID_PENDING}

    parent, child = map(json.loads, _python(worker, env).splitlines())

    assert (parent["kind"], parent["owns_card"]) == ("dispatched_worker", True)
    assert (child["kind"], child["owns_card"]) == ("nested", False)
    assert [(p["task_id"], p["run_id"]) for p in (parent, child)] == [("t_1", 42)] * 2
    assert parent["execution_id"] != child["execution_id"]


def test_it_loads_no_product_package(clean_env):
    code = ("import sys; from agent.execution import from_process_env; from_process_env(); "
            "print(sorted({m.split('.')[0] for m in sys.modules} & {'hermes_cli', 'gateway', 'tools'}))")
    assert _python(code, dict(os.environ)).strip() == "[]"
