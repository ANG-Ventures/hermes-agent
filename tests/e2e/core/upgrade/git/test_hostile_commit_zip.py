"""The source swap of ``hermes update``: a kill inside the ZIP swap (cells and contract: ``_hostile_commit``)."""

from __future__ import annotations

from tests.e2e.core.upgrade import _install_helpers as I
from tests.e2e.core.upgrade.git._hostile_commit import (
    _artifacts,
    _head,
    _launch,
    _tracked_dirty,
    _zip_killed_at,
    installed,
    pytestmark,
    world,
)
from tests.e2e.core.upgrade.pm import _pm as P


def test_kill_mid_zip_swap_is_settled_by_the_next_launch(world):
    sb = world["sb"]
    pre = _head(sb)
    # Killed right after a TRACKED file's new bytes landed: the swap order follows the archive's
    # directory listing, so a "kill at the N-th swap" can land on N unchanged entries only.
    agents = I.git("show", "HEAD:AGENTS.md", cwd=world["origin"]) + "\n<!-- e2e zip swap -->\n"
    killed = _zip_killed_at(world, "after:AGENTS.md", {"AGENTS.md": agents})
    at_kill = {"artifacts": _artifacts(sb), "dirty": _tracked_dirty(sb),
               "new_entry": (sb.checkout / "e2e_zip_release.py").exists()}
    assert at_kill["artifacts"] and at_kill["dirty"], (
        f"harness: the ZIP swap was not killed mid-rename ({at_kill['dirty']!r})\n" + I.describe(killed))
    launch = _launch(sb)
    leftovers = _artifacts(sb)
    assert not leftovers, (f"{len(leftovers)} staging/backup siblings leaked and wedge the next update: "
                           f"{leftovers[:5]} (at kill: {len(at_kill['artifacts'])} siblings, "
                           f"tracked changes {at_kill['dirty']!r})\n" + I.describe(launch))
    assert _head(sb) == pre and not _tracked_dirty(sb), (
        "the interrupted ZIP swap left a mixed tree:\n" + _tracked_dirty(sb) + "\n" + I.describe(launch))


def test_kill_mid_zip_swap_over_leftover_backup_keeps_the_entry(world):
    """A pre-journal crash left ``e2e_zip_lost.hermes-update-old`` as the ONLY copy of a tracked dir.
    The next swap heals it, swaps it, and is killed right after its replacement landed: recovery
    must put the old dir back, never drop both copies."""
    sb = world["sb"]
    pre = _head(sb)
    lost = sb.checkout / "e2e_zip_lost"
    lost.rename(sb.checkout / "e2e_zip_lost.hermes-update-old")
    killed = _zip_killed_at(world, "after:e2e_zip_lost", {"e2e_zip_lost/m.py": "NEW = 1\n"})
    assert (lost / "m.py").read_text(encoding="utf-8-sig") == "NEW = 1\n" and (sb.checkout / "e2e_zip_lost.hermes-update-old").is_dir(), (
        "harness: the swap was not killed right after e2e_zip_lost landed\n" + I.describe(killed))
    launch = _launch(sb)
    assert (lost / "m.py").is_file() and (lost / "m.py").read_text(encoding="utf-8-sig") == "OLD = 1\n", (
        "recovery deleted both copies of an entry whose backup was healed before the swap: "
        f"{sorted(p.name for p in sb.checkout.iterdir() if p.name.startswith('e2e_zip'))}\n" + I.describe(launch))
    assert not _artifacts(sb) and _head(sb) == pre and not _tracked_dirty(sb), (
        f"left {_artifacts(sb)[:5]} / tracked changes {_tracked_dirty(sb)!r}\n" + I.describe(launch))
