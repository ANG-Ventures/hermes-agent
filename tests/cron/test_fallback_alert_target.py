"""Where the cron fallback alert goes on an install that is not the fleet (t_27c41751).

A client install (Telegram, no Discord) lost every alert to the built-in Discord channels:
"platform 'discord' not configured/enabled". Delivery here is real down to the platform sender.
"""
import argparse
import json

import pytest

import cron.scheduler as sched
from cron.jobs import create_job, get_job

EVENT = {"old_provider": "openai-codex", "old_model": "gpt-5.5",
         "new_provider": "claude-app", "new_model": "claude-opus-4-8", "reason_label": "rate limit"}
HOME_CHAT = "4242"


class _Agent:
    _last_fallback_event = EVENT


@pytest.fixture
def install(tmp_path, monkeypatch):
    """A Telegram-only profile with a home channel; returns (sends, write_config, refused chats)."""
    home = tmp_path / "home"
    (home / "cron").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    for name in ("DISCORD_BOT_TOKEN", "DISCORD_HOME_CHANNEL", "TELEGRAM_HOME_CHANNEL"):
        monkeypatch.delenv(name, raising=False)

    def write_config(cron=None, home_channel=True, **platforms):
        telegram = {"enabled": True, "token": "123:test"}
        if home_channel:
            telegram["home_channel"] = {"platform": "telegram", "chat_id": HOME_CHAT, "name": "Home"}
        (home / "config.yaml").write_text(json.dumps({"platforms": {"telegram": telegram, **platforms}, "cron": cron or {}}))

    from gateway.platform_registry import platform_registry
    from hermes_cli.plugins import discover_plugins
    discover_plugins()
    sends, refused = [], set()

    async def fake_sender(pconfig, chat_id, message, **_kw):
        sends.append(str(chat_id))
        if str(chat_id) in refused:
            return {"success": False, "error": "chat not found"}
        return {"success": True, "chat_id": chat_id, "message_id": "1"}

    monkeypatch.setattr(platform_registry.get("telegram"), "standalone_sender_fn", fake_sender)
    write_config()
    return sends, write_config, refused


def _alert(**job):
    sched._emit_cron_fallback_alert({"id": "brief", "name": "brief", "deliver": "local", **job}, _Agent())


def test_undeliverable_built_in_target_falls_back_to_the_home_channel(install):
    sends, _, _ = install
    _alert()
    assert sends == [HOME_CHAT]
    _alert()  # delivered, so the once-a-day gate holds
    assert sends == [HOME_CHAT]


def test_no_home_channel_leaves_the_alert_unrecorded(install, caplog):
    sends, write_config, _ = install
    write_config(home_channel=False)
    _alert()
    assert sends == []
    assert "failed to deliver" in caplog.text


@pytest.mark.parametrize("target", ["telegram:777", ["telegram:777"]])
def test_config_sets_the_default_target(install, target):
    sends, write_config, _ = install
    write_config(cron={"fallback_alert_deliver": target})
    _alert()
    assert sends == ["777"]


def test_job_target_wins_over_config(install):
    sends, write_config, _ = install
    write_config(cron={"fallback_alert_deliver": "telegram:777"})
    _alert(fallback_alert_deliver="telegram:888")
    assert sends == ["888"]


def test_origin_target_is_the_jobs_own_chat(install):
    sends, write_config, _ = install
    write_config(cron={"fallback_alert_deliver": "origin"})
    _alert(origin={"platform": "telegram", "chat_id": "999"})
    assert sends == ["999"]


def test_local_turns_the_alert_off(install):
    sends, write_config, _ = install
    write_config(cron={"fallback_alert_deliver": "local"})
    _alert()
    assert sends == []


def test_refusing_chat_falls_back_but_a_refusing_home_is_not_retried(install):
    sends, write_config, refused = install
    refused.update({"777", HOME_CHAT})
    write_config(cron={"fallback_alert_deliver": "telegram:777"})
    _alert()
    assert sends == ["777", HOME_CHAT]
    sends.clear()
    _alert(fallback_alert_deliver=f"telegram:{HOME_CHAT}")
    assert sends == [HOME_CHAT]


def test_partly_delivered_list_is_not_repeated_at_home(install):
    sends, write_config, refused = install
    refused.add("777")
    write_config(cron={"fallback_alert_deliver": "telegram:888,telegram:777"})
    _alert()
    assert "888" in sends and HOME_CHAT not in sends
    sends.clear()
    _alert()  # 888 has it: a refusing neighbour must not repeat it there on every run
    assert sends == []


def test_single_target_that_may_have_landed_is_sent_again_next_run(install, monkeypatch):
    """A lost answer from the only target is not proof the alert arrived."""
    _, write_config, _ = install
    write_config(cron={"fallback_alert_deliver": "telegram:777"})
    attempts = []

    def uncertain(job, *_a, **_kw):
        attempts.append(job["deliver"])
        return "timed out"  # no last_delivery_reached_none: it may be on screen

    monkeypatch.setattr(sched, "_deliver_result", uncertain)
    _alert()
    _alert()
    assert attempts == ["telegram:777", "telegram:777"]


def test_skipped_home_does_not_repeat_the_alert_where_it_landed(install, caplog):
    """A home whose plugin is not loaded is reported, and does not hide that the other chat has it."""
    sends, write_config, _ = install
    write_config(cron={"fallback_alert_deliver": "all"}, no_such_plugin={
        "enabled": True, "home_channel": {"platform": "no_such_plugin", "chat_id": "1", "name": "Home"}})
    _alert()
    _alert()
    assert sends == [HOME_CHAT]
    assert "no_such_plugin" in caplog.text


def test_list_that_no_chat_confirmed_is_sent_again_next_run(install, monkeypatch):
    """One refusal and one lost answer: two destinations, but no proof the alert arrived."""
    _, write_config, _ = install
    write_config(cron={"fallback_alert_deliver": "telegram:777,telegram:888"})
    attempts = []

    def none_confirmed(job, *_a, **_kw):
        attempts.append(job["deliver"])
        job["last_delivery_reached_none"] = "telegram:888" not in job["deliver"] or None
        return "refused" if job["last_delivery_reached_none"] else "timed out"

    monkeypatch.setattr(sched, "_deliver_result", none_confirmed)
    _alert()
    first = list(attempts)
    _alert()
    assert first and attempts == first * 2


def test_aliases_of_one_chat_get_one_alert(install):
    sends, write_config, _ = install
    write_config(cron={"fallback_alert_deliver": f"all,telegram,telegram:{HOME_CHAT},local"})
    _alert()
    assert sends == [HOME_CHAT]


def test_target_without_the_word_origin_resolves_like_the_jobs_deliver(install):
    """A bare platform with no home channel is the job's own chat there, as for ``deliver``."""
    sends, write_config, _ = install
    write_config(cron={"fallback_alert_deliver": "telegram"}, home_channel=False)
    _alert(origin={"platform": "telegram", "chat_id": "999"})
    assert sends == ["999"]


def _edit(job_id, value):
    from hermes_cli.cron import cron_edit
    from hermes_cli.subcommands.cron import build_cron_parser
    parser = argparse.ArgumentParser()
    build_cron_parser(parser.add_subparsers(dest="command"), cmd_cron=cron_edit)
    return cron_edit(parser.parse_args(["cron", "edit", job_id, "--fallback-alert-deliver", value]))


def test_cli_edit_sets_clears_and_refuses(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("cron.jobs.CRON_DIR", tmp_path / "cron")
    monkeypatch.setattr("cron.jobs.JOBS_FILE", tmp_path / "cron" / "jobs.json")
    monkeypatch.setattr("cron.jobs.OUTPUT_DIR", tmp_path / "cron" / "output")
    job_id = create_job(prompt="Brief", schedule="every 2h", deliver="local")["id"]
    assert _edit(job_id, "telegram:777") == 0
    assert get_job(job_id)["fallback_alert_deliver"] == "telegram:777"
    assert "Fallback alert: telegram:777" in capsys.readouterr().out
    for bad in ("inbox", "bot-chat:no-such-profile-xyz"):
        assert _edit(job_id, bad) == 1
    assert get_job(job_id)["fallback_alert_deliver"] == "telegram:777"
    assert _edit(job_id, "") == 0
    assert not get_job(job_id)["fallback_alert_deliver"]
