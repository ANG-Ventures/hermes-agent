"""Tests for the #66140 fix: pre-update snapshots cover every profile."""

import io
import json
import logging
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

    def test_a_sibling_set_to_session_files_outside_a_lab_gets_its_snapshot(self, profiles, monkeypatch, caplog):
        """The sixth reader of #2001, F3: such a profile got no pre-update snapshot, because the staged copy of its
        store was opened under the provider its config names. A copy is now read under no config (t_2e27f616), so
        the profile is snapshotted like a default sibling."""
        import persistence_assembly

        monkeypatch.delenv("HERMES_SESSION_FILES_LAB", raising=False)
        for name in ("work", "sparks"):
            with persistence_assembly.open_persistence(persistence_assembly.profile_scope(home=profiles[name])) as store:
                store.ready()
        persistence_assembly.close_all_stores()
        (profiles["work"] / "config.yaml").write_text("persistence: {provider: sqlite-sessions}\n", encoding="utf-8")
        with caplog.at_level(logging.WARNING, logger="hermes_cli.backup"):
            result = backup.create_pre_update_snapshots_all_profiles(invoking_home=profiles["default"], keep=1)
        assert set(result) == {"sparks", "work"}
        assert (profiles["work"] / "state-snapshots" / result["work"] / "state.db").is_file()
        assert not [record for record in caplog.records if record.levelno >= logging.WARNING]

    def test_an_update_run_in_a_home_set_to_session_files_outside_a_lab_names_each_sibling_aloud(
            self, profiles, monkeypatch, caplog):
        """A copy is taken under the configuration of the home the update runs in: set to session files outside a
        lab, no store opens under it, no sibling is snapshotted, and each is named at WARNING, not DEBUG."""
        import persistence_assembly

        monkeypatch.delenv("HERMES_SESSION_FILES_LAB", raising=False)
        for name in ("work", "sparks"):
            with persistence_assembly.open_persistence(persistence_assembly.profile_scope(home=profiles[name])) as store:
                store.ready()
        persistence_assembly.close_all_stores()
        (profiles["default"] / "config.yaml").write_text("persistence: {provider: sqlite-sessions}\n", encoding="utf-8")
        monkeypatch.setenv("HERMES_HOME", str(profiles["default"]))
        with caplog.at_level(logging.WARNING, logger="hermes_cli.backup"):
            result = backup.create_pre_update_snapshots_all_profiles(invoking_home=profiles["default"], keep=1)
        said = sorted(record.getMessage() for record in caplog.records if record.levelno == logging.WARNING)
        assert result == {} and len(said) == 2
        assert "profile sparks " in said[0] and "profile work " in said[1] and "HERMES_SESSION_FILES_LAB" in said[0]


def _update(home, monkeypatch):
    from hermes_cli.update_cmd import _run_pre_update_backup

    monkeypatch.setenv("HERMES_HOME", str(home))
    return _run_pre_update_backup(Namespace(no_backup=False, backup=False))


def _automatic(home: Path) -> str:
    return backup.create_quick_snapshot(label="pre-update", hermes_home=home, keep=9)


def test_update_prunes_only_its_own_snapshots(profiles, monkeypatch, capsys):
    """An update once deleted three snapshots a person had named (t_2096f58d)."""
    kept, pruned = {}, {}
    for home in profiles.values():
        # "pre-update" here is the update's own label typed by a person; None is an unnamed manual snapshot.
        kept[home] = {backup.create_quick_snapshot(label=label, hermes_home=home)
                      for label in ("before-port", "before-update", "pre-update", None)}
        pruned[home] = {_automatic(home), _automatic(home)}
    capsys.readouterr()

    new = _update(profiles["default"], monkeypatch)

    lines = capsys.readouterr().out.splitlines()
    for home in profiles.values():
        root = home / "state-snapshots"
        left = {p.name for p in root.iterdir()}
        assert kept[home] < left and len(left - kept[home]) == 1
        assert not left & pruned[home]
        gone = next(ln for ln in lines if ln.startswith("  Pruned older") and ln.endswith(f" in {root}"))
        assert all(snap_id in gone for snap_id in pruned[home])
        named = next(ln for ln in lines if ln.startswith(f"  Kept snapshot(s) in {root}:"))
        assert all(f"{snap_id} (" in named for snap_id in kept[home])
    assert (profiles["default"] / "state-snapshots" / new).is_dir()


def _field(**changes):
    return lambda meta: json.dumps({**meta, **changes}).encode()


def _without(field):
    return lambda meta: json.dumps({k: v for k, v in meta.items() if k != field}).encode()


def _also(member):
    """The manifest with ``member`` written before its own fields, so json's last-one-wins reading hides it."""
    return lambda meta: b"{" + member + b", " + json.dumps(meta).encode()[1:]


# What the manifest of an automatic pre-update snapshot is turned into, and whether the next update deletes it.
# None: the file is missing. "folder": its path cannot be read as a file.
MANIFESTS = {
    "automatic": (_field(), "delete"),
    "automatic-with-bom": (lambda meta: b"\xef\xbb\xbf" + json.dumps(meta).encode(), "delete"),
    "other-label": (_field(label="before-port"), "keep"),
    "no-label": (_field(label=None), "keep"),
    "by-hand": (_field(rotated=False), "keep"),
    "another-snapshots-id": (_field(id="20260101-000000-pre-update"), "keep"),
    "flag-missing": (_without("rotated"), "keep"),
    "flag-twice-same": (_also(b'"rotated": true'), "keep"),
    "flag-twice-conflicting": (_also(b'"rotated": false'), "keep"),
    "flag-twice-escaped": (_also(b'"rot\\u0061ted": false'), "keep"),
    "label-twice": (_also(b'"label": "before-port"'), "keep"),
    "flag-text": (_field(rotated="true"), "keep"),
    "flag-number": (_field(rotated=1), "keep"),
    "flag-null": (_field(rotated=None), "keep"),
    "label-list": (_field(label=["pre-update"]), "keep"),
    "files-list": (_field(files=[]), "keep"),
    "field-missing": (_without("files"), "keep"),
    "truncated": (lambda meta: json.dumps(meta).encode()[:-1], "keep"),
    "empty": (lambda meta: b"", "keep"),
    "not-json-nan": (_field(extra=float("nan")), "keep"),
    "not-json-infinity": (_field(extra=float("-inf")), "keep"),
    "trailing-data": (lambda meta: json.dumps(meta).encode() * 2, "keep"),
    "not-an-object": (lambda meta: b"[]", "keep"),
    "nested-too-deep": (lambda meta: b"[" * 200_000, "keep"),
    "not-utf8": (lambda meta: b"\xff\xfe\x80", "keep"),
    "missing": (None, "keep"),
    "unreadable": ("folder", "keep"),
}


@pytest.mark.parametrize(("shape", "expected"), MANIFESTS.values(), ids=MANIFESTS)
def test_an_update_deletes_only_a_snapshot_whose_manifest_proves_it_automatic(
        profiles, monkeypatch, capsys, shape, expected):
    home = profiles["default"]
    root = home / "state-snapshots"
    older, subject, newer = (_automatic(home) for _ in range(3))
    manifest = root / subject / "manifest.json"
    meta = json.loads(manifest.read_text(encoding="utf-8"))
    manifest.unlink()
    if shape == "folder":
        manifest.mkdir()
    elif shape is not None:
        manifest.write_bytes(shape(meta))
    capsys.readouterr()

    new = _update(home, monkeypatch)

    out = capsys.readouterr().out
    assert new and "FAILED" not in out
    # One odd manifest neither stops the snapshot nor shields the automatic ones around it.
    assert {p.name for p in root.iterdir()} == {new} | ({subject} if expected == "keep" else set())
    kept_line = "".join(ln for ln in out.splitlines() if ln.startswith(f"  Kept snapshot(s) in {root}:"))
    assert (f"{subject} (" in kept_line) is (expected == "keep")


def test_an_update_keeps_a_snapshot_whose_manifest_read_fails(profiles, monkeypatch, capsys):
    home = profiles["default"]
    manifest = home / "state-snapshots" / _automatic(home) / "manifest.json"
    real = Path.read_text

    def read_text(self, *args, **kwargs):
        if self == manifest:
            raise PermissionError(13, "Permission denied")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    assert _update(home, monkeypatch)
    assert manifest.is_file()
    assert f"{manifest.parent.name} (manifest.json cannot be read)" in capsys.readouterr().out


def test_an_update_never_prunes_the_snapshot_it_just_took(profiles, monkeypatch):
    """The clock went back: an older automatic snapshot carries the newer name."""
    home = profiles["default"]
    root = home / "state-snapshots"
    old = _automatic(home)
    future = root / "29990101-000000-pre-update"
    (root / old).rename(future)
    manifest = future / "manifest.json"
    meta = json.loads(manifest.read_text(encoding="utf-8"))
    manifest.write_text(json.dumps({**meta, "id": future.name}), encoding="utf-8")

    new = _update(home, monkeypatch)

    assert [p.name for p in root.iterdir()] == [new]


@pytest.mark.parametrize("log", ["works", "raises"])
@pytest.mark.parametrize("fault", ["kept-line", "pruned-line", "delete", "partial-sweep", "listing"])
def test_no_prune_or_logging_failure_costs_the_update_its_snapshot(profiles, monkeypatch, fault, log):
    from hermes_cli import backup_snapshot_prune as prune

    home = profiles["default"]
    root = home / "state-snapshots"
    damaged, _good = _automatic(home), _automatic(home)
    (root / damaged / "manifest.json").unlink()
    lost_line = {"kept-line": "  Kept snapshot", "pruned-line": "  Pruned older"}.get(fault)

    class Screen(io.StringIO):
        def write(self, text):
            if lost_line and text.startswith(lost_line):
                raise BrokenPipeError
            return super().write(text)

    def broken(*args, **kwargs):
        raise (PermissionError if fault == "delete" else RuntimeError)(fault)

    screen = Screen()
    monkeypatch.setattr("sys.stdout", screen)
    if fault == "delete":
        monkeypatch.setattr(prune.shutil, "rmtree", lambda path, ignore_errors=False: ignore_errors or broken())
    elif fault == "partial-sweep":
        monkeypatch.setattr(backup, "_sweep_stale_partials", broken)
    elif fault == "listing":
        monkeypatch.setattr(prune, "why_kept", broken)
    if log == "raises":
        # A handler whose stream is closed, with logging's own error report going to a closed stderr.
        closed = io.StringIO()
        closed.close()
        handler = logging.StreamHandler(closed)
        handler.addFilter(lambda record: "status=started" not in record.getMessage())  # the copy's line, not the prune's
        monkeypatch.setattr("sys.stderr", closed)
        for module in (backup, prune):
            monkeypatch.setattr(module.logger, "handlers", [handler])
            monkeypatch.setattr(module.logger, "level", logging.INFO)
            monkeypatch.setattr(module.logger, "propagate", False)

    new = _update(home, monkeypatch)

    assert new and (root / new / "manifest.json").is_file()
    assert (root / damaged).is_dir()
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
