"""Tests for the #66140 fix: pre-update snapshots cover every profile."""

import io
import json
import re
from argparse import Namespace
from pathlib import Path

import pytest

from hermes_cli import backup


def _mk_profile(home: Path, jobs: int = 0) -> Path:
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text("model: {}\n", encoding="utf-8")
    if jobs:
        cron = home / "cron"
        cron.mkdir(exist_ok=True)
        payload = {"jobs": [{"id": f"j{i}"} for i in range(jobs)]}
        (cron / "jobs.json").write_text(json.dumps(payload), encoding="utf-8")
    return home


@pytest.fixture()
def profiles(monkeypatch, tmp_path):
    """default (invoking) + work + sparks profile homes."""
    default_home = _mk_profile(tmp_path / "home", jobs=3)
    work = _mk_profile(tmp_path / "home" / "profiles" / "work", jobs=5)
    sparks = _mk_profile(tmp_path / "home" / "profiles" / "sparks", jobs=0)
    monkeypatch.setattr(
        "hermes_cli.profiles._get_default_hermes_home", lambda: default_home
    )
    monkeypatch.setattr(
        "hermes_cli.profiles._get_profiles_root", lambda: tmp_path / "home" / "profiles"
    )
    monkeypatch.setattr(
        "hermes_cli.profiles._PROFILE_ID_RE",
        re.compile(r"^[a-z0-9][a-z0-9_-]*$"),
        raising=False,
    )
    return {"default": default_home, "work": work, "sparks": sparks}


class TestSiblingEnumeration:
    def test_excludes_invoking_profile(self, profiles):
        names = [n for n, _ in backup._sibling_profile_homes(profiles["default"])]
        assert names == ["sparks", "work"]

    def test_invoked_from_named_profile_includes_default(self, profiles):
        names = [n for n, _ in backup._sibling_profile_homes(profiles["work"])]
        assert names == ["default", "sparks"]

    def test_never_raises(self, monkeypatch, tmp_path):
        def _boom():
            raise RuntimeError("no profiles module")

        monkeypatch.setattr("hermes_cli.profiles._get_default_hermes_home", _boom)
        assert backup._sibling_profile_homes(tmp_path) == []


class TestAllProfileSnapshots:
    def test_each_sibling_snapshotted_into_own_home(self, profiles):
        result = backup.create_pre_update_snapshots_all_profiles(
            invoking_home=profiles["default"], keep=1
        )
        assert set(result) == {"work", "sparks"}
        for name, snap_id in result.items():
            snap_dir = profiles[name] / "state-snapshots" / snap_id
            assert snap_dir.is_dir()
            assert (snap_dir / "config.yaml").is_file()
            assert "pre-update" in snap_id
        # invoking profile untouched by THIS call
        assert not (profiles["default"] / "state-snapshots").exists()

    def test_size_cap_forwarded(self, profiles):
        big = profiles["work"] / "state.db"
        big.write_bytes(b"\x00" * 4096)
        result = backup.create_pre_update_snapshots_all_profiles(
            invoking_home=profiles["default"], keep=1, max_file_size=1024
        )
        snap_dir = profiles["work"] / "state-snapshots" / result["work"]
        assert not (snap_dir / "state.db").exists()  # capped out
        assert (snap_dir / "config.yaml").is_file()  # small files captured

    def test_one_failing_sibling_does_not_block_others(self, profiles, monkeypatch):
        real = backup.create_quick_snapshot

        def _flaky(label=None, hermes_home=None, keep=None, max_file_size=None):
            if hermes_home == profiles["work"]:
                raise OSError("disk full")
            return real(
                label=label, hermes_home=hermes_home, keep=keep,
                max_file_size=max_file_size,
            )

        monkeypatch.setattr(backup, "create_quick_snapshot", _flaky)
        result = backup.create_pre_update_snapshots_all_profiles(
            invoking_home=profiles["default"]
        )
        assert "sparks" in result and "work" not in result


def test_update_prunes_only_its_own_snapshots(profiles, monkeypatch, capsys):
    """An update once deleted three snapshots a person had named (t_2096f58d)."""
    from hermes_cli.update_cmd import _run_pre_update_backup

    monkeypatch.setenv("HERMES_HOME", str(profiles["default"]))
    kept, pruned = {}, {}
    for home in profiles.values():
        # "pre-update" here is the update's own label typed by a person; None is an unnamed manual snapshot.
        kept[home] = {backup.create_quick_snapshot(label=label, hermes_home=home)
                      for label in ("before-port", "before-port-b", "before-update", "pre-update", None)}
        # Taken by an update from before manifests recorded ``rotated``.
        old = backup.create_quick_snapshot(label="pre-update", hermes_home=home, keep=9)
        manifest = home / "state-snapshots" / old / "manifest.json"
        meta = json.loads(manifest.read_text(encoding="utf-8"))
        meta.pop("rotated", None)
        manifest.write_text(json.dumps(meta), encoding="utf-8")
        pruned[home] = {old, backup.create_quick_snapshot(label="pre-update", hermes_home=home, keep=9)}
    capsys.readouterr()

    new = _run_pre_update_backup(Namespace(no_backup=False, backup=False))

    out = capsys.readouterr().out
    for home in profiles.values():
        root = home / "state-snapshots"
        left = {p.name for p in root.iterdir()}
        assert kept[home] < left and len(left - kept[home]) == 1
        assert not left & pruned[home]
        line = next(ln for ln in out.splitlines() if ln.endswith(f" in {root}"))
        assert all(snap_id in line for snap_id in pruned[home])
    assert (profiles["default"] / "state-snapshots" / new).is_dir()


@pytest.mark.parametrize("damage", [b'{"label": "pre-upd', b"\xff\xfe\x80", b"[]", b"[" * 200_000, None],
                         ids=["truncated", "not-utf8", "not-an-object", "nested-too-deep", "missing"])
def test_damaged_old_manifest_is_named_and_does_not_stop_the_update_snapshot(profiles, monkeypatch, capsys, damage):
    from hermes_cli.update_cmd import _run_pre_update_backup

    monkeypatch.setenv("HERMES_HOME", str(profiles["default"]))
    damaged, good = {}, {}
    for home in profiles.values():
        root = home / "state-snapshots"
        old = [backup.create_quick_snapshot(label="pre-update", hermes_home=home, keep=9) for _ in range(3)]
        damaged[root], good[root] = old[1], {old[0], old[2]}
        manifest = root / old[1] / "manifest.json"
        manifest.unlink()
        if damage is not None:
            manifest.write_bytes(damage)
    capsys.readouterr()

    new = _run_pre_update_backup(Namespace(no_backup=False, backup=False))

    lines = capsys.readouterr().out.splitlines()
    assert new and not any("FAILED" in ln for ln in lines)
    for root, snap_id in damaged.items():
        left = {p.name for p in root.iterdir()}
        assert snap_id in left and not left & good[root] and len(left) == 2
        assert [ln for ln in lines if ln.startswith(f"  Kept snapshot {snap_id} in {root}:")]


@pytest.mark.parametrize("rotated", ["false", "no", 1, [False]])
def test_unclear_rotation_flag_keeps_the_snapshot(profiles, monkeypatch, capsys, rotated):
    """Only a real ``true`` marks a snapshot as the update's own; a person may have named this one."""
    from hermes_cli.update_cmd import _run_pre_update_backup

    home = profiles["default"]
    monkeypatch.setenv("HERMES_HOME", str(home))
    named = backup.create_quick_snapshot(label="pre-update", hermes_home=home)
    manifest = home / "state-snapshots" / named / "manifest.json"
    meta = json.loads(manifest.read_text(encoding="utf-8"))
    manifest.write_text(json.dumps({**meta, "rotated": rotated}), encoding="utf-8")
    capsys.readouterr()

    assert _run_pre_update_backup(Namespace(no_backup=False, backup=False))

    assert manifest.is_file()
    assert f"Kept snapshot {named} in " in capsys.readouterr().out


@pytest.mark.parametrize("lost_line", ["  Kept snapshot", "  Pruned older"])
def test_a_prune_message_that_cannot_print_does_not_stop_the_update_snapshot(profiles, monkeypatch, lost_line):
    from hermes_cli.update_cmd import _run_pre_update_backup

    home = profiles["default"]
    monkeypatch.setenv("HERMES_HOME", str(home))
    old = [backup.create_quick_snapshot(label="pre-update", hermes_home=home, keep=9) for _ in range(2)]
    if lost_line == "  Kept snapshot":
        (home / "state-snapshots" / old[0] / "manifest.json").unlink()

    class Screen(io.StringIO):
        def write(self, text):
            if text.startswith(lost_line):
                raise BrokenPipeError
            return super().write(text)

    screen = Screen()
    monkeypatch.setattr("sys.stdout", screen)

    new = _run_pre_update_backup(Namespace(no_backup=False, backup=False))

    assert new and (home / "state-snapshots" / new / "manifest.json").is_file()
    assert "FAILED" not in screen.getvalue()


class TestPerProfileCronRestore:
    def test_lost_jobs_restored_from_own_snapshot(self, profiles):
        snaps = backup.create_pre_update_snapshots_all_profiles(
            invoking_home=profiles["default"], keep=1
        )
        # simulate the migration emptying work's jobs.json
        jobs_path = profiles["work"] / "cron" / "jobs.json"
        jobs_path.write_text(json.dumps({"jobs": []}), encoding="utf-8")

        restored = backup.restore_cron_jobs_all_profiles(
            snaps, invoking_home=profiles["default"]
        )
        assert len(restored) == 1
        assert restored[0]["profile"] == "work"
        assert restored[0]["job_count"] == 5
        live = json.loads(jobs_path.read_text(encoding="utf-8"))
        assert len(live["jobs"]) == 5

    def test_healthy_profiles_untouched(self, profiles):
        snaps = backup.create_pre_update_snapshots_all_profiles(
            invoking_home=profiles["default"], keep=1
        )
        assert backup.restore_cron_jobs_all_profiles(
            snaps, invoking_home=profiles["default"]
        ) == []

    def test_empty_map_is_noop(self, profiles):
        assert backup.restore_cron_jobs_all_profiles({}) == []
