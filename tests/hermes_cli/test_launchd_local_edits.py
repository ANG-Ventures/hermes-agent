"""A hand-edited gateway plist is regenerated, but never lost: the rewrite keeps a copy and says so."""
import pytest

from hermes_cli import gateway as gw
from hermes_cli import gateway_launchd, gateway_launchd_local_edits, gateway_service_owner
from hermes_constants import get_hermes_home

pytestmark = pytest.mark.platforms("posix")
LINE = "the service file had local changes; a copy is at "


@pytest.fixture
def plist(tmp_path, monkeypatch):
    path = tmp_path / "ai.hermes.gateway.plist"
    monkeypatch.setattr(gw, "get_launchd_plist_path", lambda: path)
    monkeypatch.setattr(gw, "_launchd_domain", lambda: "gui/501")
    monkeypatch.setattr(gw, "_prepare_service_launcher", lambda **k: None)
    monkeypatch.setattr(gw, "generate_launchd_plist", lambda: "<new/>")
    monkeypatch.setattr(gw, "launchd_plist_is_current", lambda: path.read_text(encoding="utf-8") == "<new/>")
    monkeypatch.setattr(gw, "_refuse_foreign_service_overwrite", lambda *a, **k: False)
    monkeypatch.setattr(gateway_service_owner, "assert_may_mutate", lambda *a, **k: None)
    monkeypatch.setattr(gateway_service_owner, "refuse_service_write", lambda *a, **k: False)
    path.write_text("<old/>", encoding="utf-8")
    gateway_launchd_local_edits.remember(path, "<old/>")
    return path


def _copies():
    return sorted((get_hermes_home() / "service-file-copies").glob("*.plist"))


def test_a_rewrite_keeps_a_copy_of_an_edited_plist_only(plist, capsys):
    assert gateway_launchd._rewrite_stale_launchd_plist() is True
    assert _copies() == [] and capsys.readouterr().out == "", "only out of date: nothing of the user's is lost"

    plist.write_text("<new/><edited/>", encoding="utf-8")
    assert gateway_launchd._rewrite_stale_launchd_plist() is True
    [copy] = _copies()
    assert copy.read_text(encoding="utf-8") == "<new/><edited/>" and copy.stat().st_mode & 0o777 == 0o600
    out = capsys.readouterr().out
    assert out.count("\n") == 1 and f"{LINE}{copy}" in out
    assert plist.read_text(encoding="utf-8") == "<new/>"


def test_two_copies_in_one_second_are_two_files(plist, monkeypatch):
    monkeypatch.setattr(gateway_launchd_local_edits.time, "strftime", lambda *_a: "20260101-000000")
    kept = [gateway_launchd_local_edits._keep_copy(plist, data) for data in (b"first", b"second")]
    assert [copy.read_bytes() for copy in kept] == [b"first", b"second"]


def test_a_plist_from_before_the_record_is_kept_without_claiming_an_edit(plist, capsys):
    gateway_launchd_local_edits._record().unlink()
    assert gateway_launchd._rewrite_stale_launchd_plist() is True
    out = capsys.readouterr().out
    assert len(_copies()) == 1 and LINE not in out and str(_copies()[0]) in out


def test_an_edited_plist_whose_copy_cannot_be_kept_is_not_rewritten(plist, monkeypatch):
    def full(*_a):
        raise OSError(28, "No space left on device")
    plist.write_text("<edited/>", encoding="utf-8")
    monkeypatch.setattr(gateway_launchd_local_edits, "_keep_copy", full)
    with pytest.raises(OSError, match="NOT updated"):
        gateway_launchd._rewrite_stale_launchd_plist()
    assert plist.read_text(encoding="utf-8") == "<edited/>"
