"""``hermes cron edit --fallback / --allow-cross-provider-fallback``: the two fields had no flag, so they were set by
scripts that rewrote jobs.json under the scheduler."""
import argparse
import threading

import pytest

from cron import jobs
from cron.jobs import create_job, get_job, mark_job_run
from hermes_cli import model_registry
from hermes_cli.cron import cron_edit, cron_list


@pytest.fixture
def job_id(tmp_path, monkeypatch):
    monkeypatch.setattr(jobs, "CRON_DIR", tmp_path / "cron")
    monkeypatch.setattr(jobs, "JOBS_FILE", tmp_path / "cron" / "jobs.json")
    monkeypatch.setattr(jobs, "OUTPUT_DIR", tmp_path / "cron" / "output")
    return create_job(prompt="Brief", schedule="every 2h", deliver="local")["id"]


def _edit(job_id, *flags):
    from hermes_cli.subcommands.cron import build_cron_parser
    parser = argparse.ArgumentParser()
    build_cron_parser(parser.add_subparsers(dest="command"), cmd_cron=cron_edit)
    return cron_edit(parser.parse_args(["cron", "edit", job_id, *flags]))


def _fields(job_id):
    job = get_job(job_id)
    return job.get("fallback"), job.get("allow_cross_provider_fallback")


def test_set_keeps_order_and_list_shows_it(job_id, capsys):
    assert _edit(job_id, "--fallback", "lane-b:some-model:free", "--fallback", "lane-a:other-model",
                 "--allow-cross-provider-fallback") == 0
    assert _fields(job_id) == ([{"provider": "lane-b", "model": "some-model:free"},
                                {"provider": "lane-a", "model": "other-model"}], True)
    shown = "lane-b:some-model:free, lane-a:other-model (allow-cross-provider-fallback: True)"
    assert shown in capsys.readouterr().out
    cron_list()
    assert shown in capsys.readouterr().out


def test_each_flag_leaves_the_other_field_alone(job_id):
    _edit(job_id, "--fallback", "lane-a:m", "--allow-cross-provider-fallback")
    assert _edit(job_id, "--no-allow-cross-provider-fallback") == 0
    assert _fields(job_id) == ([{"provider": "lane-a", "model": "m"}], False)
    assert _edit(job_id, "--fallback", "none") == 0
    assert _fields(job_id) == ([], False)
    assert _edit(job_id, "--name", "renamed") == 0
    assert _fields(job_id) == ([], False)


@pytest.mark.parametrize("bad, why", [
    (["lane-a:claude-fable-5-2"], "crons never run on a flagship model"),
    (["lane-a:m", "lane-b:astra"], "crons never run on a flagship model"),
    (["no-colon"], "<provider>:<model>"), (["lane-a:"], "<provider>:<model>"), (["none", "lane-a:m"], "<provider>:<model>"),
])
def test_refused_step_saves_nothing(job_id, capsys, bad, why):
    _edit(job_id, "--fallback", "lane-a:kept")
    assert _edit(job_id, "--allow-cross-provider-fallback", *(x for step in bad for x in ("--fallback", step))) == 1
    assert why in capsys.readouterr().out
    assert _fields(job_id) == ([{"provider": "lane-a", "model": "kept"}], None)


def test_named_custom_provider_keeps_its_own_colon(job_id, monkeypatch):
    monkeypatch.setattr("hermes_cli.models._configured_custom_provider_ids", lambda: {"custom:local"})
    assert _edit(job_id, "--fallback", "custom:local:qwen") == 0
    assert _fields(job_id)[0] == [{"provider": "custom:local", "model": "qwen"}]


def test_run_recorded_between_the_edits_read_and_write_is_kept(job_id, monkeypatch):
    from tools import cronjob_tools
    write = cronjob_tools.update_job

    def run_ends_first(*args):
        assert mark_job_run(job_id, True)
        return write(*args)

    monkeypatch.setattr(cronjob_tools, "update_job", run_ends_first)
    assert _edit(job_id, "--fallback", "lane-a:m") == 0
    assert get_job(job_id)["last_status"] == "ok"
    assert _fields(job_id)[0] == [{"provider": "lane-a", "model": "m"}]


def test_edit_made_while_a_run_is_being_recorded_waits_and_is_kept(job_id, monkeypatch):
    recording, finish, edited = threading.Event(), threading.Event(), threading.Event()
    record = jobs._record_run_outcome

    def slow_record(*args, **kwargs):
        recording.set()
        assert finish.wait(30)
        return record(*args, **kwargs)

    monkeypatch.setattr(jobs, "_record_run_outcome", slow_record)
    run = threading.Thread(target=mark_job_run, args=(job_id, True))
    edit = threading.Thread(target=lambda: (_edit(job_id, "--fallback", "lane-a:m"), edited.set()))
    run.start()
    assert recording.wait(30)
    edit.start()
    try:
        assert not edited.wait(0.5)  # the recorder holds the store lock with its copy of the job loaded
    finally:
        finish.set()
        run.join(30)
        edit.join(30)
    assert edited.is_set()
    assert get_job(job_id)["last_status"] == "ok"
    assert _fields(job_id)[0] == [{"provider": "lane-a", "model": "m"}]


@pytest.mark.parametrize("force", [(), ("--force-model", "why")])
def test_model_lists_are_read_before_the_store_lock(job_id, monkeypatch, force):
    """Also a list that comes back empty (lane down): that one is not memoized, so a second look is a new request."""
    reads = []

    def fetch(provider, **_):
        reads.append((provider, getattr(jobs._jobs_lock_state, "depth", 0)))
        return {"lane-a": ("m",)}.get(provider, ())

    monkeypatch.setattr(model_registry, "_fetch_catalog", fetch)
    model_registry.clear_catalog_memo()
    assert _edit(job_id, "--fallback", "lane-a:m", "--fallback", "lane-down:m", *force) == 0
    assert reads == [("lane-a", 0), ("lane-down", 0)]
    assert _edit(job_id, "--fallback", "lane-a:unknown", *force) == (0 if force else 1)  # still refused
    model_registry.clear_catalog_memo()


@pytest.mark.parametrize("flags, skipped", [
    (["--fallback", "codex:m", "--fallback", "openai-codex:m2"], ["codex:m"]),
    (["--fallback", "OpenAI-Codex:m"], []),
    (["--fallback", "codex:m", "--allow-cross-provider-fallback"], []),
])
def test_a_step_the_scheduler_will_skip_is_named(job_id, capsys, monkeypatch, flags, skipped):
    monkeypatch.delenv("HERMES_CRON_ALLOW_CROSS_PROVIDER_FALLBACK", raising=False)
    assert _edit(job_id, "--provider", "openai-codex", "--model", "main", *flags) == 0
    warned = [line for line in capsys.readouterr().out.splitlines() if "skipped on every run" in line]
    assert [line.split("fallback ")[1].split(" will")[0] for line in warned] == skipped
    assert all("openai-codex:<model>" in line and "--allow-cross-provider-fallback" in line for line in warned)
    assert _fields(job_id)[0][0]["provider"] == flags[1].split(":")[0]  # saved as written
