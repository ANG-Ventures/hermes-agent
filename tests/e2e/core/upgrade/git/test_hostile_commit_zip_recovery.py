"""The ZIP swap of ``hermes update`` killed while the recovery code itself is moved aside (cells and contract: ``_hostile_commit``)."""

from __future__ import annotations

from tests.e2e.core.upgrade import _install_helpers as I
from tests.e2e.core.upgrade.git._hostile_commit import (
    _artifacts,
    _head,
    _launch,
    _stamp_commit,
    _tracked_dirty,
    _update,
    _zip_killed_at,
    installed,
    pytestmark,
    world,
)
from tests.e2e.core.upgrade.pm import _pm as P


def test_kill_mid_zip_swap_with_hermes_cli_moved_aside_reaches_recovery(world):
    """The one window where the recovery code itself is gone: the swap renamed ``hermes_cli/`` aside
    and died before the replacement landed. The next launch must still reach the journal-driven
    restore (from the moved-aside copy) and run, not die on ``No module named 'hermes_cli'``."""
    sb = world["sb"]
    pre = _head(sb)
    killed = _zip_killed_at(world, "hermes_cli-moved-aside")
    assert not (sb.checkout / "hermes_cli").exists() and (sb.checkout / "hermes_cli.hermes-update-old").is_dir(), (
        "harness: the ZIP swap was not killed with hermes_cli/ moved aside\n" + I.describe(killed))
    launch = _launch(sb)
    assert launch.returncode == 0 and (sb.checkout / "hermes_cli" / "main.py").is_file(), (
        "the launch after a kill with hermes_cli/ moved aside could not reach recovery\n" + I.describe(launch))
    assert not _artifacts(sb) and _head(sb) == pre and not _tracked_dirty(sb), (
        f"left {_artifacts(sb)[:5]} / tracked changes {_tracked_dirty(sb)!r}\n" + I.describe(launch))
    updated = P.ok(_update(sb), "the update after the restored swap failed")
    # The one uninterrupted `hermes update` of the hostile-commit cells: nothing is owed, the stamp names the release.
    assert _stamp_commit(sb) == _head(sb) != pre and not P.pending_marker(sb).exists(), (
        f"an uninterrupted update left install-stamp.json at {_stamp_commit(sb)[:10]} (HEAD {_head(sb)[:10]}, "
        f"before {pre[:10]})\n" + I.describe(updated))
