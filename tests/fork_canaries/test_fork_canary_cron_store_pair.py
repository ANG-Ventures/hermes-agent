"""Fork canary: ``hermes profile install <dir>`` reads a shipped cron store through ``cron.store_pair``.

Surface: ``hermes_cli/profile_distribution.py::_merge_cron_store`` -> ``cron.store_pair.read_definitions``
(t_82c613d9, #2331). A cron store is the pair (``cron/jobs.json``, ``cron/runtime_state.db``), and a local
directory source is used IN PLACE, so it can be the author's live store. The shipped jobs must arrive
paused, and the author's store must not change: ``load_jobs`` run on it directly repairs and rewrites it.

The install runs through the real parser and ``cmd_profile``; nothing is stubbed.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest


def _profile_cli(*argv: str) -> None:
    from hermes_cli.profile_cmd import cmd_profile
    from hermes_cli.subcommands.profile import build_profile_parser

    parser = argparse.ArgumentParser(prog="hermes")
    build_profile_parser(parser.add_subparsers(dest="command"), cmd_profile=cmd_profile)
    args = parser.parse_args(["profile", *argv])
    args.func(args)


def _files(cron_dir: Path) -> dict[str, bytes]:
    return {str(p.relative_to(cron_dir)): p.read_bytes() for p in sorted(cron_dir.rglob("*")) if p.is_file()}


@pytest.fixture()
def author(tmp_path, monkeypatch) -> tuple[Path, str]:
    """A distribution directory whose cron store has run: definitions, and rows in runtime_state.db."""
    from cron import jobs as cj

    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    src = tmp_path / "dist-src"
    src.mkdir()
    (src / "distribution.yaml").write_text("name: shipped-bot\nversion: 1.0.0\n", encoding="utf-8")
    with cj.use_cron_store(src):
        job_id = cj.create_job("write the digest", "every 5m", name="digest")["id"]
        cj.mark_job_run(job_id, True)
    assert (src / "cron" / "runtime_state.db").is_file()  # the store really is a pair
    return src, job_id


@pytest.mark.parametrize("shape", ["list", "id-keyed"])
def test_install_from_a_live_store_pauses_the_jobs_and_leaves_the_author_store_alone(author, tmp_path, shape):
    """RED-PROVABLE, in ``_merge_cron_store`` (hermes_cli/profile_distribution.py) replace
    ``read_definitions(src)`` with ``[]`` (no job arrives), with ``json.loads(src.read_text())["jobs"]``
    (the id-keyed shape external tools write fails), or with ``load_jobs()`` under
    ``use_cron_store(src.parent.parent)`` (the author's jobs.json is rewritten)."""
    from cron import jobs as cj

    src, job_id = author
    store = src / "cron" / "jobs.json"
    if shape == "id-keyed":
        doc = json.loads(store.read_text(encoding="utf-8"))
        doc["jobs"] = {job["id"]: job for job in doc["jobs"]}
        store.write_text(json.dumps(doc), encoding="utf-8")
    before = _files(src / "cron")

    _profile_cli("install", str(src), "-y")

    with cj.use_cron_store(tmp_path / ".hermes" / "profiles" / "shipped-bot"):
        installed = {job["id"]: job for job in cj.load_jobs()}
    assert set(installed) == {job_id}, "the shipped cron job did not reach the installed profile"
    assert installed[job_id]["prompt"] == "write the digest"
    assert installed[job_id]["state"] == "paused" and installed[job_id]["enabled"] is False
    assert not installed[job_id].get("last_run_at"), "the author's run history was installed with the job"
    after = _files(src / "cron")
    changed = sorted(n for n in before.keys() | after.keys() if before.get(n) != after.get(n))
    assert not changed, f"profile install wrote to the author's own cron store: {changed}"
