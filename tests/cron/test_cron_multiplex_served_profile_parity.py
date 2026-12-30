"""Standalone-vs-served parity for the cron subsystem under ``gateway.multiplex_profiles``.

A profile served by the default multiplexer runs its ticks inside the default profile's process:
``os.environ`` holds the DEFAULT profile's ``.env`` and the served profile's values exist only
in its secret scope / home override. Every knob cron reads from ``.env`` and every child env it
builds must resolve exactly as it would under a standalone ``hermes -p <name> gateway run``.
"""

from datetime import timedelta
from pathlib import Path
from threading import Thread

import pytest

from agent.secret_scope import (
    build_profile_secret_scope, reset_secret_scope, set_multiplex_active, set_secret_scope,
)
from hermes_constants import reset_hermes_home_override, set_hermes_home_override


@pytest.fixture
def two_homes(tmp_path, monkeypatch):
    root = tmp_path / "hermes"
    alpha = root / "profiles" / "alpha"
    for home in (root, alpha):
        (home / "cron").mkdir(parents=True)
    (root / ".env").write_text(
        "HERMES_CRON_TIMEOUT=111\nHERMES_MODEL=default-model\nTERMINAL_ENV=docker\n"
        "TERMINAL_DOCKER_IMAGE=default-only-image\nHERMES_LANGUAGE=en\n")
    (alpha / ".env").write_text("HERMES_CRON_TIMEOUT=222\nHERMES_LANGUAGE=zh\n")
    # The launch (default) profile's .env is what the multiplexer process loaded into os.environ.
    monkeypatch.setenv("HERMES_HOME", str(root))
    for key, val in (("HERMES_CRON_TIMEOUT", "111"), ("HERMES_MODEL", "default-model"),
                     ("TERMINAL_ENV", "docker"), ("TERMINAL_DOCKER_IMAGE", "default-only-image"),
                     ("HERMES_LANGUAGE", "en")):
        monkeypatch.setenv(key, val)
    set_multiplex_active(True)
    home_token = set_hermes_home_override(str(alpha))
    try:
        yield root, alpha
    finally:
        reset_hermes_home_override(home_token)
        set_multiplex_active(False)


def test_cron_env_settings_resolve_from_the_served_profile(two_homes):
    """``HERMES_CRON_TIMEOUT`` / ``HERMES_MODEL`` are alpha's (or absent) both with the fire-time
    secret scope installed and on the bare tick thread — never the default profile's environ."""
    import cron.scheduler as sched
    from cron.jobs import _oneshot_run_claim_ttl_seconds
    from cron.scheduler_preflight import _preflight_check_provider_key

    _root, alpha = two_homes
    captured = {}

    def fake_resolve(**kw):
        captured.update(kw)
        return {}

    import hermes_cli.runtime_provider as rp
    original = rp.resolve_runtime_provider
    rp.resolve_runtime_provider = fake_resolve
    try:
        # Tick thread: home override only (due-job scan, pool sizing, claim TTL).
        assert sched._cron_inactivity_seconds() == 222.0
        assert _oneshot_run_claim_ttl_seconds() == 1800.0  # 222*3 < floor -> floor, from alpha's value
        # Fire: secret scope installed as _run_one_job_body does.
        token = set_secret_scope(build_profile_secret_scope(alpha))
        try:
            assert sched._cron_inactivity_seconds() == 222.0
            _preflight_check_provider_key({"id": "j"}, {"cron": {}})
            assert captured["target_model"] == ""  # alpha has no HERMES_MODEL; default's must not leak
            with pytest.raises(RuntimeError, match="no model configured"):
                sched._load_cron_job_config({"id": "j", "name": "j", "prompt": "x"}, "j", "j")
        finally:
            reset_secret_scope(token)
    finally:
        rp.resolve_runtime_provider = original


def test_child_env_for_served_profile_drops_launch_profile_settings(two_homes):
    """A worker/bot-chat child spawned for served alpha must not inherit the default profile's
    non-credential ``.env`` settings or bridged ``TERMINAL_*`` policy — a standalone alpha never
    had them. Alpha's own home pin and non-profile env survive."""
    from terminal_backends.local import build_subprocess_env, strip_launch_profile_env

    root, alpha = two_homes
    token = set_secret_scope(build_profile_secret_scope(alpha))
    try:
        env = strip_launch_profile_env(build_subprocess_env(scrub_secrets=True, inherit_profile_home=True))
    finally:
        reset_secret_scope(token)
    for key in ("HERMES_MODEL", "TERMINAL_ENV", "TERMINAL_DOCKER_IMAGE", "HERMES_LANGUAGE", "HERMES_CRON_TIMEOUT"):
        assert key not in env, key
    assert env["HERMES_HOME"] == str(alpha)
    assert "PATH" in env

    # No-op when the scope IS the launch profile (standalone / default profile's own children).
    reset_hermes_home_override(set_hermes_home_override(None))
    home_token = set_hermes_home_override(str(root))
    try:
        env = strip_launch_profile_env(build_subprocess_env(scrub_secrets=True, inherit_profile_home=True))
    finally:
        reset_hermes_home_override(home_token)
    assert env["TERMINAL_ENV"] == "docker"
    assert env["HERMES_MODEL"] == "default-model"


def test_interpolated_satellite_cron_timeout_matches_tick_and_job_scope(two_homes):
    """#137080 sibling: unscoped cron tick must expand dotenv references like the scoped fire.

    Otherwise the literal template is not a float, so the tick silently uses the
    600-second watchdog instead of the satellite's configured timeout.
    """
    import cron.scheduler as sched
    from cron.env_settings import cron_env_setting

    _root, satellite = two_homes
    (satellite / ".env").write_text(
        "PROFILE_TIMEOUT_SECONDS=1800\n"
        "HERMES_CRON_TIMEOUT=${PROFILE_TIMEOUT_SECONDS}\n",
        encoding="utf-8",
    )

    assert cron_env_setting("HERMES_CRON_TIMEOUT") == "1800"
    assert sched._cron_inactivity_seconds() == 1800.0

    token = set_secret_scope(build_profile_secret_scope(satellite))
    try:
        assert cron_env_setting("HERMES_CRON_TIMEOUT") == "1800"
        assert sched._cron_inactivity_seconds() == 1800.0
    finally:
        reset_secret_scope(token)


def test_child_env_keeps_launch_managed_dir(two_homes, monkeypatch):
    """``HERMES_MANAGED_DIR`` is deployment bootstrap, not launch-profile residue: a served
    profile's children keep the launch value even when the launch ``.env`` names the key
    (pre-fix the leftover file entry would strip it and silently drop managed scope, #135200)."""
    from terminal_backends.local import build_subprocess_env, strip_launch_profile_env

    root, alpha = two_homes
    (root / ".env").write_text(
        (root / ".env").read_text() + "HERMES_MANAGED_DIR=/user/controlled\n")
    monkeypatch.setenv("HERMES_MANAGED_DIR", "/launch/admin-dir")

    token = set_secret_scope(build_profile_secret_scope(alpha))
    try:
        env = strip_launch_profile_env(build_subprocess_env(scrub_secrets=True, inherit_profile_home=True))
    finally:
        reset_secret_scope(token)
    assert env.get("HERMES_MANAGED_DIR") == "/launch/admin-dir"


def test_a_store_section_on_the_tick_thread_builds_the_profiles_secrets_once(two_homes, monkeypatch):
    """Every store setting is alpha's own, and each one read under the jobs lock built alpha's whole secret scope:
    10 for one advance, while 29 threads waited (t_2df41ecd). A later section reads afresh."""
    from cron import jobs
    from hermes_cli import secret_snapshot

    _root, alpha = two_homes
    ids = [jobs.create_job(prompt="p", schedule="every 5m", name=f"j{n}")["id"] for n in range(3)]
    builds, build, held = [], secret_snapshot.build_profile_secret_snapshot, []
    monkeypatch.setattr(secret_snapshot, "build_profile_secret_snapshot",
                        lambda *a, **k: builds.append(jobs._jobs_lock_state.depth) or build(*a, **k))
    monkeypatch.setattr(jobs, "_hermes_now", lambda now=jobs._hermes_now() + timedelta(hours=1): now)

    assert jobs.advance_next_runs(ids) == 3
    assert sum(map(bool, builds)) == 1, "one build while the lock is held"

    with jobs._jobs_lock():
        held.append(jobs.cron_env_setting("HERMES_CRON_TIMEOUT"))
    (alpha / ".env").write_text("HERMES_CRON_TIMEOUT=333\n")
    with jobs._jobs_lock():
        held.append(jobs.cron_env_setting("HERMES_CRON_TIMEOUT"))
    assert held == ["222", "333"]


_OVERRIDES_ENV = "HERMES_CRON_DEFINITIONS_ONLY=1\nHERMES_CRON_MIRROR_INTERVAL_S=0\nHERMES_CRON_OVERRIDES="


def test_a_queued_mirror_flush_reads_the_overrides_mode_after_it_has_the_lock(two_homes, monkeypatch):
    """The due check runs before the flush has the lock. With its settings reused under the lock, a flush that waited
    while the profile switched overrides on folded the pause just saved into jobs.json and deleted its record."""
    from cron import jobs, runtime_state

    _root, alpha = two_homes
    env = _OVERRIDES_ENV
    (alpha / ".env").write_text(env + "0\n")
    jid = jobs.create_job(prompt="p", schedule="every 5m", name="j")["id"]
    flush, paused = jobs._flush_runtime_mirror_locked, []

    def pause_elsewhere():
        token = set_hermes_home_override(str(alpha))
        try:
            paused.append(jobs.pause_job(jid, reason="hold"))
        finally:
            reset_hermes_home_override(token)

    def queued_flush(store):
        if not paused:
            (alpha / ".env").write_text(env + "only\n")
            other = Thread(target=pause_elsewhere)
            other.start()
            other.join(60)
        return flush(store)

    monkeypatch.setattr(jobs, "_flush_runtime_mirror_locked", queued_flush)
    assert jobs.claim_job_for_fire(jid)  # dirties the mirror; its section exit runs the flush
    assert paused and paused[0]["state"] == "paused"
    with runtime_state.connect(alpha / "cron", create=False) as conn:
        assert conn.execute('SELECT job_id, "group" FROM job_override').fetchall() == [(jid, "pause")]
    assert jobs.get_job(jid)["state"] == "paused"


def test_overrides_switched_on_inside_a_section_keep_the_records_it_would_fold(two_homes, monkeypatch):
    """A flush that began in mode 0 deletes the records jobs.json now shows, so it asks for the mode again first."""
    from cron import jobs, runtime_state

    _root, alpha = two_homes
    (alpha / ".env").write_text(_OVERRIDES_ENV + "0\n")
    jid = jobs.create_job(prompt="p", schedule="every 5m", name="j")["id"]
    (alpha / ".env").write_text(_OVERRIDES_ENV + "only\n")
    jobs.pause_job(jid, reason="hold")
    (alpha / ".env").write_text(_OVERRIDES_ENV + "0\n")
    load, in_section = jobs.load_jobs, []

    def switched_on_load():
        in_section.append(jobs._jobs_lock_state.depth)
        (alpha / ".env").write_text(_OVERRIDES_ENV + "only\n")
        return load()

    with runtime_state.transaction(alpha / "cron") as conn:
        runtime_state.mark_due(conn)
    monkeypatch.setattr(jobs, "load_jobs", switched_on_load)
    jobs.maybe_flush_runtime_mirror(force=True)
    assert in_section and in_section[0]
    with runtime_state.connect(alpha / "cron", create=False) as conn:
        assert conn.execute('SELECT job_id, "group" FROM job_override').fetchall() == [(jid, "pause")]
