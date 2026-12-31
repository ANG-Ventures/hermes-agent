"""A link in the session home never leads a view into the pool computer's own catalog (Prism 9d1d2f2b5e86), and a view is
no wider than the file it replaces."""
import json
import os
import sys

import pytest

from fabric.session import host as session_host


def test_a_link_in_the_session_home_never_leads_a_view_into_the_computers_own_catalog(tmp_path, monkeypatch):
    """Prism 9d1d2f2b5e86: a linked file is replaced by this home's own; a linked directory is refused."""
    names = ("model-meta.json", "model-slots.json", "usage-registry.json")
    own = tmp_path / ".hermes" / "config"
    own.mkdir(parents=True)
    home = tmp_path / "fabric" / "homes" / "p1"
    (home / "config").mkdir(parents=True)
    for name in names:
        (own / name).write_text("mine", encoding="utf-8")
        (home / "config" / name).symlink_to(own / name)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_USAGE_REGISTRY", "")
    start = {"slots": {}, "registry": "{}", "meta": {}}
    session_host.install_views(start)
    assert json.loads((home / "config" / "model-meta.json").read_text(encoding="utf-8")) == {"models": {}}
    assert sorted(p.name for p in (home / "config").iterdir()) == sorted(names)

    linked = tmp_path / "fabric" / "homes" / "p2"
    linked.mkdir()
    (linked / "config").symlink_to(own)
    monkeypatch.setenv("HERMES_HOME", str(linked))
    with pytest.raises(SystemExit, match="is a link to"):
        session_host.install_views(start)
    assert {(own / name).read_text(encoding="utf-8") for name in names} == {"mine"}


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_a_view_keeps_the_mode_of_the_file_it_replaces_and_a_new_one_is_private(tmp_path, monkeypatch):
    """Prism 5cb84b1b537e: a refresh turned a 0600 view into a 0644 one."""
    home = tmp_path / "fabric" / "homes" / "p1"
    config = home / "config"
    config.mkdir(parents=True)
    linked = tmp_path / "linked.json"
    for path, mode in ((config / "model-meta.json", 0o600), (config / "model-slots.json", 0o640), (linked, 0o644)):
        path.write_text("old", encoding="utf-8")
        path.chmod(mode)
    (config / "usage-registry.json").symlink_to(linked)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_USAGE_REGISTRY", "")
    umask = os.umask(0o022)
    try:
        session_host.install_views({"slots": {}, "registry": "{}", "meta": {}})
        session_host._replace(config / "new.json", "{}")
    finally:
        os.umask(umask)
    assert {p.name: oct(p.lstat().st_mode & 0o7777) for p in config.iterdir()} == {
        "model-meta.json": "0o600", "model-slots.json": "0o640", "usage-registry.json": "0o600", "new.json": "0o600"}
