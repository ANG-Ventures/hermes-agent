"""After the commit point: a web build that fails (cells and contract: ``_hostile_post``)."""

from __future__ import annotations

from typing import Iterator

import pytest

from tests.e2e.core.upgrade import _install_helpers as I
from tests.e2e.core.upgrade.git import _git_world as G
from tests.e2e.core.upgrade.git._hostile_post import (
    BREAK_WEB,
    WEB_FAULT_TEXT,
    _clear_toggles,
    _config_version,
    _edit_config,
    _facts,
    _followup_steps,
    _followups,
    _pending_markers,
    _publish_web_release,
    _read,
    _toggle,
    _update_log,
    _warn_lines,
    installed,
    pytestmark,
)


@pytest.fixture(scope="module")
def w() -> Iterator[G.World]:
    with installed(I.UNREAD_DIRS) as world:
        yield world


def test_failed_web_build_after_commit_is_a_followup_not_a_failed_update(w):
    w.reset_clean()
    _clear_toggles(w)
    latest = _config_version(w)
    if latest is None:
        from hermes_cli.config_defaults import DEFAULT_CONFIG

        latest = int(DEFAULT_CONFIG["_config_version"])
    owed = latest - 1
    _edit_config(w, lambda cfg: cfg.update(_config_version=owed))
    target = _publish_web_release(w, "a")
    log0 = len(_read(_update_log(w)))

    _toggle(w, BREAK_WEB, True)
    try:
        cp = w.update("--no-gateway-restart")
    finally:
        _toggle(w, BREAK_WEB, False)
    out = G.output(cp)
    log = _read(_update_log(w))[log0:]
    rec = w.receipt()
    facts = _facts(w, cp, config_version_lowered_to=owed, latest_config_version=latest)
    diag = facts + w.diag(cp)

    assert w.head() == target, f"premise: the release never committed, so this is no post-commit cell:\n{diag}"
    assert WEB_FAULT_TEXT in out + log, f"premise: the hostile web build never ran (web UI not seen stale?):\n{diag}"
    assert cp.returncode == 0, f"the code committed, yet a failed web build failed `hermes update`:\n{diag}"
    assert _warn_lines(out), f"the failed web build was not surfaced with a ⚠ line:\n{diag}"
    assert rec.get("outcome") == "success", f"receipt outcome is not success after the commit:\n{diag}"
    assert "build" in _followup_steps(rec), f"receipt followups do not name the failed `build` step:\n{diag}"
    assert _pending_markers(w), f"the failed build disarmed the source-completion obligation:\n{diag}"
    assert (_config_version(w) or 0) >= latest, (
        f"the failed web build skipped the independent config migration (_config_version still "
        f"{_config_version(w)}, latest {latest}):\n{diag}")

    # The fault clears; the next plain update (no new release) pays the owed tail.
    cp = w.update()
    rec = w.receipt()
    diag = _facts(w, cp) + w.diag(cp)
    assert cp.returncode == 0 and w.head() == target, f"the healing update failed:\n{diag}"
    assert not _followups(rec), f"the healing update still reports followups:\n{diag}"
    assert not _pending_markers(w), f"the healing update left the completion obligation armed:\n{diag}"
    assert (w.checkout / "hermes_cli" / "web_dist" / "index.html").is_file(), \
        f"the healing update did not build the web UI:\n{diag}"
