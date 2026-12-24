"""Fork canary: user model-provider plugins may share helper modules beside them (t_d029360a).

``$HERMES_HOME/plugins/model-providers/`` holds the fleet's provider packages next to ``_*.py`` helpers they import
as siblings, a lane table, and paths into the home's ``config/``. Upstream imports each package from a frozen copy of
that package ALONE (``providers/plugin_reload.py``), so on the 2026-12-23 parity tree 256 of 306 providers were gone
while every test was green. A lane entry point catches its own import error, so the loader records no failure: only
the missing names show it.
"""

import os
import sys
import textwrap

import pytest

_SIBLING = """
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
"""
_FILES = {
    "_canary_helper.py": """
        from providers.base import ProviderProfile
        VERSION = "v1"
        def make(name, **kw):
            return ProviderProfile(name=name, base_url=f"http://127.0.0.1/{name}", **kw)
        """,
    # Imported on first use only, like the pin factory's credential and transport helpers.
    "_canary_late.py": 'VERSION = "v1"\n',
    # The pinned-lane shape: a factory helper mints one provider per row of a table beside it, unless a
    # provider directory of that name exists.
    "_canary_factory.py": """
        import json
        from pathlib import Path
        import _canary_helper
        from providers import register_provider
        HERE = Path(__file__).resolve().parent
        def rows():
            return json.loads((HERE / "canary-lanes.json").read_text())
        def ensure_registered():
            for name in rows():
                if not (HERE / name).is_dir():
                    register_provider(_canary_helper.make(name))
        def late():
            import _canary_late
            return _canary_helper.VERSION, _canary_late.VERSION
        """,
    "canary-lanes.json": '["canary-pin-0", "canary-pin-1", "canary-one"]',
    "canary-one/__init__.py": _SIBLING + """
    from _canary_helper import make
    from providers import register_provider
    register_provider(make("canary-one", display_name="hand written"))
""",
    "canary-two/__init__.py": _SIBLING + """
    import json
    from _canary_helper import make
    from providers import register_provider
    CONFIG = Path(__file__).resolve().parents[3] / "config" / "canary.json"
    register_provider(make("canary-two", fallback_models=tuple(json.loads(CONFIG.read_text()))))
""",
    "canary-lane/__init__.py": """
    import logging
    try:
        import sys
        from pathlib import Path
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from _canary_factory import ensure_registered
        ensure_registered()
    except Exception as exc:
        logging.getLogger("canary").error("LANE_DOWN %s", exc)
""",
}
_NAMES = {"canary-one", "canary-two", "canary-pin-0", "canary-pin-1"}


def _reset():
    import providers
    from hermes_cli import provider_seam

    provider_seam._reset("_REGISTRY", "_ALIASES")
    providers._HOME_LAYERS.clear()
    providers._discovered = False
    for name in [m for m in sys.modules if m.startswith(("_hermes_user_provider", "_canary_"))]:
        del sys.modules[name]


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(sys, "path", list(sys.path))
    folder = tmp_path / "plugins" / "model-providers"
    for rel, text in _FILES.items():
        path = folder / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text))
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "canary.json").write_text('["model-from-home-config"]')
    _reset()
    yield folder
    _reset()


def _loaded():
    from providers import list_providers, plugin_load_errors

    assert plugin_load_errors() == {}
    return {p.name: p for p in list_providers() if p.name.startswith("canary-")}


def test_every_provider_that_shares_a_helper_registers(folder):
    loaded = _loaded()

    assert set(loaded) == _NAMES
    # The factory left the name a provider directory owns alone, and the home's config/ was reachable.
    assert loaded["canary-one"].display_name == "hand written"
    assert loaded["canary-two"].fallback_models == ("model-from-home-config",)


def test_a_reload_keeps_every_provider_and_one_version_of_the_helpers(folder):
    from hermes_cli.plugins import PluginManager

    before = _loaded()
    assert set(before) == _NAMES
    # An update rewrites a package, a helper already loaded and one not imported yet.
    init = folder / "canary-one" / "__init__.py"
    init.write_text(init.read_text().replace("hand written", "updated"))
    for name in ("_canary_helper.py", "_canary_late.py"):
        (folder / name).write_text((folder / name).read_text().replace("v1", "v2"))
    for path in folder.glob("*/__init__.py"):
        os.utime(path, ns=(2 * 10**18, 2 * 10**18))
    PluginManager().discover_and_load(force=True)

    after = _loaded()
    assert set(after) == _NAMES
    assert after["canary-one"].display_name == "updated"
    assert sys.modules["_canary_factory"].late() == ("v1", "v1"), "a late helper import mixed two releases"


def test_a_data_file_beside_the_helpers_is_read_live(folder):
    assert set(_loaded()) == _NAMES
    (folder / "canary-lanes.json").write_text('["canary-pin-9"]')

    assert sys.modules["_canary_factory"].rows() == ["canary-pin-9"]
