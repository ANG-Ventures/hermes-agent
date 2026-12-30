"""A named-profile update's refusal tells the user to reopen THAT profile for its snapshot."""
import subprocess

from hermes_cli import update_downgrade_guard as guard
from tests.hermes_cli import test_update_downgrade_guard as base

repo = base.repo  # the real git repo fixture: an old tag predating the runtime ledger


def _rev(root, ref):
    return subprocess.run(["git", "rev-parse", ref], cwd=root, check=True, capture_output=True,
                          text=True, encoding="utf-8").stdout.strip()


def test_named_profile_refusal_names_its_own_profile(repo, tmp_path, monkeypatch):
    root = tmp_path / "root"
    acme = root / "profiles" / "acme"
    monkeypatch.setenv("HERMES_HOME", str(acme))  # `hermes -p acme update`
    base._ledgered_store(acme)
    base._pre_cutover_snapshot(acme, "20261001-000000-pre-update")
    out = guard.downgrade_refusal(["git"], repo, _rev(repo, "old-release"), home=acme)
    assert f"{acme}: run `HERMES_HOME={root} hermes -p acme --cli` and enter `/backup snapshot restore 20261001-000000-pre-update`" in out
    assert "-p default" not in out  # and the root is named: `-p` looks the name up under the shell's HERMES_HOME
    # -p for the default root too: bare `hermes` opens the sticky profile.
    base._ledgered_store(root)
    base._pre_cutover_snapshot(root, "20261002-000000-pre-update")
    monkeypatch.setenv("HERMES_HOME", str(root))
    out = guard.downgrade_refusal(["git"], repo, _rev(repo, "old-release"), home=root)
    assert f"{root}: run `HERMES_HOME={root} hermes -p default --cli` and enter `/backup snapshot restore 20261002-000000-pre-update`" in out


def test_a_linked_profile_folder_keeps_its_profile_name(repo, tmp_path, monkeypatch):
    """The folder's target is no profile, so the refusal named bare `hermes`: another profile's store."""
    root, target = tmp_path / "root", tmp_path / "elsewhere"
    acme = root / "profiles" / "acme"
    acme.parent.mkdir(parents=True)
    (root / "config.yaml").write_text("{}\n", encoding="utf-8")
    base._ledgered_store(target)
    acme.symlink_to(target, target_is_directory=True)
    monkeypatch.setenv("HERMES_HOME", str(acme))
    out = guard.downgrade_refusal(["git"], repo, _rev(repo, "old-release"), home=acme)
    assert f"with `HERMES_HOME={root} hermes -p acme import <backup.zip>`" in out
