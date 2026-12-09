"""The two probe fetches read only the URL the code computed (t_75080a97).

`_content_advisory` and `_reachable_from_live` fetch into a fresh bare probe
through ``--config-env=remote.<alias>.url``. Git merges that with any
``remote.<alias>.*`` from global/system config, and the global value comes
first, so a fixed alias (``candidate``) let a configured
``remote.candidate.url`` decide which repository the authority read came from.
"""
import os
import subprocess

import pytest

import hermes_cli.kanban_survivor as survivor

ID = dict(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
          GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], stdin=subprocess.DEVNULL,
        capture_output=True, check=True, env=dict(os.environ, **ID),
    ).stdout.decode().strip()


def commit(repo, name, text, msg):
    (repo / name).write_text(text)
    git(repo, "add", name)
    git(repo, "commit", "-qm", msg)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repos(tmp_path, monkeypatch):
    """ws (origin=real) with an unpublished head; `holder(target)` publishes it,
    plus a patch-id twin, on ``target`` only."""
    real, decoy, ws, side = (tmp_path / n for n in ("real.git", "decoy.git", "ws", "side"))
    for bare in (real, decoy):
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(ws)], check=True)
    commit(ws, "a", "base\n", "base")
    for bare in (real, decoy):
        git(ws, "push", "-q", str(bare), "main")
    head = commit(ws, "f", "work\n", "work")
    git(ws, "remote", "add", "origin", str(real))
    subprocess.run(["git", "clone", "-q", str(real), str(side)], check=True)
    commit(side, "other", "x\n", "unrelated")
    commit(side, "f", "work\n", "work-twin")

    def holder(target):
        git(side, "push", "-q", str(target), "HEAD:refs/heads/twin")
        git(ws, "push", "-q", str(target), f"{head}:refs/heads/hasit")

    glob = tmp_path / "global.gitconfig"
    glob.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(glob))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    return dict(real=real, decoy=decoy, ws=ws, head=head, holder=holder, glob=glob)


def probe(site, r):
    if site == "reachable":
        return survivor._reachable_from_live(r["ws"], "origin", "hasit", r["head"])
    published = [{"remote": "origin", "branch": "twin", "sha": "0" * 40}]
    return survivor._content_advisory(r["ws"], r["head"], published) is not None


SITES = ["reachable", "content"]


@pytest.mark.parametrize("site", SITES)
def test_probe_reads_the_computed_url(site, repos):
    repos["holder"](repos["real"])
    assert probe(site, repos) is True


@pytest.mark.parametrize("key", ["url", "fetch"])
@pytest.mark.parametrize("site", SITES)
def test_configured_remote_named_like_the_alias_does_not_redirect_the_probe(site, key, repos):
    repos["holder"](repos["decoy"])  # only the decoy would answer yes
    cfg = ["config", "--file", str(repos["glob"])]
    subprocess.run(["git", *cfg, "remote.candidate.url", str(repos["decoy"])], check=True)
    if key == "fetch":
        subprocess.run(["git", *cfg, "remote.candidate.fetch",
                        "+refs/heads/*:refs/remotes/candidate/*"], check=True)
    assert probe(site, repos) is False
