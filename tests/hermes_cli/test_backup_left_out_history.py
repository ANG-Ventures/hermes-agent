"""A full backup leaves out each profile's conversation stores (their size, t_7da95544). It must say so: in the
command's output, in the archive itself, and again when that archive is restored (t_b44580f0)."""

import sqlite3
import zipfile
from argparse import Namespace
from pathlib import Path

import pytest

import hermes_cli.gateway_setup_service as service_setup
from hermes_cli.backup import _write_full_zip_backup, run_backup, run_import
from hermes_cli.backup_leave_out import print_left_out, refuse_incomplete


def _db(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE t (x)")
    conn.commit()
    conn.close()


@pytest.fixture
def home(tmp_path, monkeypatch):
    import hermes_cli.gateway as gateway_mod

    monkeypatch.setattr(service_setup, "ensure_gateway_service", lambda **kw: False)
    monkeypatch.setattr(gateway_mod, "_is_service_running", lambda: False)
    root = tmp_path / ".hermes"
    (root / "profiles" / "work").mkdir(parents=True)
    (root / "config.yaml").write_text("model: {}\n")
    (root / "profiles" / "work" / "config.yaml").write_text("model: {}\n")
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    return root


def test_backup_names_the_profile_history_it_leaves_out_and_import_repeats_it(home, tmp_path, monkeypatch, capsys):
    _db(home / "profiles" / "work" / "state.db")
    _db(home / "profiles" / "work" / "lcm.db")
    out = tmp_path / "b.zip"

    assert run_backup(Namespace(output=str(out))) is True
    printed = capsys.readouterr().out
    assert "Not in this backup" in printed
    assert "profiles/work/state.db" in printed and "profiles/work/lcm.db" in printed

    with zipfile.ZipFile(out) as zf:
        assert not [n for n in zf.namelist() if n.endswith(".db")]  # the premise: they really are left out
        assert b"profiles/work/state.db" in zf.comment and b"profiles/work/lcm.db" in zf.comment

    target = tmp_path / "restored"
    monkeypatch.setenv("HERMES_HOME", str(target))
    assert not run_import(Namespace(zipfile=str(out), force=True))
    printed = capsys.readouterr().out
    assert "Not in this backup" in printed and "profiles/work/state.db" in printed
    assert (target / "profiles" / "work" / "config.yaml").is_file()


def test_automatic_full_backup_carries_the_same_record(home, tmp_path):
    _db(home / "profiles" / "work" / "state.db")
    out = tmp_path / "pre-update.zip"
    assert _write_full_zip_backup(out, home) == out
    with zipfile.ZipFile(out) as zf:
        assert b"profiles/work/state.db" in zf.comment


@pytest.mark.platforms("linux")
def test_a_control_character_in_a_profile_name_leaves_the_archive_readable(home, tmp_path):
    """The bytes PK 05 06 in the comment would be taken for the zip's end record."""
    _db(home / "profiles" / "workPK\x05\x06\n\udcff" / "state.db")
    out = tmp_path / "b.zip"
    assert run_backup(Namespace(output=str(out))) is True
    with zipfile.ZipFile(out) as zf:
        assert "config.yaml" in zf.namelist()
        assert zf.comment.decode().split("\n")[1:] == [r"profiles/workPK\x05\x06\n\udcff/state.db"]


def test_nothing_left_out_means_no_notice(home, tmp_path, capsys):
    out = tmp_path / "b.zip"
    assert run_backup(Namespace(output=str(out))) is True
    assert "Not in this backup" not in capsys.readouterr().out
    with zipfile.ZipFile(out) as zf:
        assert zf.comment == b""


@pytest.mark.parametrize("line,count", [(b"7 file(s) could not be added\x1b[2J\x1b]0;owned\x07", "7"),
                                        (b"\x1b[2Jall is well", "some")])
def test_the_incomplete_warning_repeats_nothing_of_the_zip_comment_but_the_count(capsys, line, count):
    """Anyone can write an archive's comment, and it is printed to a terminal (Prism 038d3323f772)."""
    comment = b"Incomplete backup: " + line
    print_left_out(comment)
    with pytest.raises(SystemExit):
        refuse_incomplete(Namespace(keep_host=True), comment)
    out = capsys.readouterr().out
    assert out.count(f"Incomplete backup: {count} file(s) could not be added when it was made") == 2
    assert "\x1b" not in out and "owned" not in out and "all is well" not in out
