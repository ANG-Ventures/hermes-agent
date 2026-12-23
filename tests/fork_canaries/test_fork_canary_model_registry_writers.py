"""Fork canary (A18): every reader and writer of a model id goes through the one registry resolver.

``hermes_cli/model_registry.py`` is fork-only; its callers sit in files upstream rewrites:

* ``cron/scheduler_preflight.py::_preflight_check_provider_key``: the credential check runs on the id the job will
  run on, not on the slot name. A check on the bare slot name blocks a healthy job.
* ``hermes_cli/kanban.py::_cmd_create`` / ``_cmd_edit``: the board stored a slot for the id that was typed, and the
  command says so.

``_cmd_set_model`` and ``hermes_cli/main.py::_rewrite_retired_cli_model`` are guarded by shipped tests
(``tests/hermes_cli/test_slot_canonical_writers.py::test_batch_set_model_keeps_stdout_one_record_per_card`` and
``tests/hermes_cli/test_cli_retired_model_rewrite.py``). Each test names the edit that turns it red.
"""

from __future__ import annotations

import pytest

from tests.hermes_cli.test_slot_canonical_writers import SONNET, STORE_NOTE, board, slots  # noqa: F401  (fixtures)
from hermes_cli import kanban as kc


# RED: _preflight_check_provider_key: delete ``model = slot_resolve(model)[0] ...``.
@pytest.mark.parametrize("configured", ["sonnet", SONNET])
def test_cron_preflight_checks_the_credential_for_the_id_the_job_runs_on(slots, monkeypatch, configured):  # noqa: F811
    from cron.scheduler_preflight import _preflight_job_config
    from hermes_cli.auth import AuthError

    def _account(*, requested, target_model, **_kw):  # the credential lookup: this account sells one model id
        if target_model != SONNET:
            raise AuthError(f"no credential serves {target_model}")
        return {"provider": requested, "api_key": "k"}

    monkeypatch.setattr("hermes_cli.runtime_provider.resolve_runtime_provider", _account)
    job = {"id": "j1", "name": "nightly", "prompt": "p", "provider": "claude-alr", "model": configured}
    assert _preflight_job_config(job, {"cron": {}}) is None
    refused = _preflight_job_config({**job, "model": "claude-unknown-9"}, {"cron": {}})
    assert refused and "provider credential missing" in refused  # the check itself is live


# RED: _cmd_create: drop the ``slot_store_note(...)`` line.
def test_kanban_create_says_which_slot_it_stored(board):  # noqa: F811
    kb, conn = board
    out = kc.run_slash(f"--board default create 'canary card' --assignee peer --model {SONNET}")
    assert f"Model {STORE_NOTE}" in out, out
    assert [t.model_override for t in kb.list_tasks(conn)] == ["sonnet"]


# RED: _cmd_edit: drop the ``slot_store_note(...)`` line.
def test_kanban_edit_says_which_slot_it_stored(board):  # noqa: F811
    kb, conn = board
    tid = kb.create_task(conn, title="canary card", assignee="peer")
    out = kc.run_slash(f"edit {tid} --model {SONNET}")
    assert f"Model {STORE_NOTE}" in out, out
    assert kb.get_task(conn, tid).model_override == "sonnet"
