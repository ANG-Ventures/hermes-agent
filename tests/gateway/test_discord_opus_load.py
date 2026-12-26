"""load_opus_codec tries every candidate before it reports voice playback as disabled."""
import logging
import sys
from types import SimpleNamespace

import pytest

from plugins.platforms.discord import adapter_opus

pytestmark = pytest.mark.platforms("macos")  # the probe is run as a macOS host

ARM = "/opt/homebrew/lib/libopus.dylib"
INTEL = "/usr/local/lib/libopus.dylib"


@pytest.fixture
def run_probe(monkeypatch, caplog):
    """Run the probe on a fake macOS host that has both Homebrew copies; return the paths tried."""

    def _run(*, found, loadable):
        tried = []

        def _load(path):
            tried.append(path)
            if path not in loadable:
                raise OSError(f"dlopen({path}): incompatible architecture")

        opus = SimpleNamespace(load_opus=_load, is_loaded=lambda: bool(tried) and tried[-1] in loadable)
        monkeypatch.setitem(sys.modules, "discord", SimpleNamespace(opus=opus))
        monkeypatch.setattr(adapter_opus, "_probed", False)
        monkeypatch.setattr(adapter_opus.sys, "platform", "darwin")
        monkeypatch.setattr(adapter_opus.os.path, "isfile", lambda path: path in (ARM, INTEL))
        monkeypatch.setattr("ctypes.util.find_library", lambda name: found)
        with caplog.at_level(logging.INFO, logger=adapter_opus.logger.name):
            adapter_opus.load_opus_codec()
        return tried, opus.is_loaded()

    return _run


def _warnings(caplog):
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


def test_wrong_architecture_copy_falls_through_to_the_next(run_probe, caplog):
    """CPython 3.14 on Apple Silicon: find_library returns the x86_64 copy in /usr/local."""
    assert run_probe(found=INTEL, loadable={ARM}) == ([INTEL, ARM], True)
    assert _warnings(caplog) == []
    assert any(INTEL in r.getMessage() for r in caplog.records)


def test_homebrew_copies_are_all_tried_when_find_library_finds_nothing(run_probe, caplog):
    assert run_probe(found=None, loadable={INTEL}) == ([ARM, INTEL], True)
    assert _warnings(caplog) == []


def test_warns_when_no_candidate_loads(run_probe, caplog):
    assert run_probe(found=INTEL, loadable=set()) == ([INTEL, ARM], False)
    warnings = _warnings(caplog)
    assert len(warnings) == 3
    assert "voice channel playback disabled" in warnings[-1]
    assert all(r.exc_info for r in caplog.records if "failed to load" in r.getMessage())
