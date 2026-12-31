"""A link in the session home never leads a view into the pool computer's own catalog (Prism 9d1d2f2b5e86)."""
import json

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
