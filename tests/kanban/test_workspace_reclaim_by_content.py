"""Held done-card trees whose work already landed are removed by content, not kept by hold (t_503fa4b0).

On 12-21 the reaper held 103 trees (68.3 GiB) as survivor-held-workspace. None held unsaved code: the holds came
from nested repositories, captures over the attachment limit, shallow clones and dead worktree links, and several
cards had landed by squash, which an ancestry check never sees. The reclaim sweep now asks the property instead:
every repository's work is on its remote's default branch by content, every other byte is a named rebuildable
class, and the small remainder is attached to the card before the existing safe-remove path deletes the tree.

Each case has a held twin: the same tree with one thing that is NOT landed keeps the tree, and the reason names it.
"""
import io
import json
import os
import subprocess
import tarfile
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_workspace as kbw
from hermes_cli import kanban_reclaim as kr
from hermes_cli import kanban_survivor as ks


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], stdin=subprocess.DEVNULL,
                          capture_output=True, check=True).stdout.decode().strip()


def identity(repo):
    git(repo, "config", "user.name", "T")
    git(repo, "config", "user.email", "t@example.invalid")


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setattr(ks, "_temporary_roots", lambda: [tmp_path / "temporary"])
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(kb, "_process_cwd_within", lambda path: False)  # the test runner's own cwd scan
    with kb.connect_closing() as conn:
        yield conn


@pytest.fixture
def remote(tmp_path):
    """A bare 'GitHub' with main: app.py (two functions) and README."""
    bare = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    seed = tmp_path / "seed"
    git(tmp_path, "clone", "-q", str(bare), str(seed))
    identity(seed)
    (seed / "app.py").write_text("def a():\n    return 1\n\n\n\n\n\ndef b():\n    return 2\n", encoding="utf-8")
    (seed / "README").write_text("readme\n", encoding="utf-8")
    git(seed, "add", ".")
    git(seed, "commit", "-qm", "base")
    git(seed, "push", "-q", "origin", "HEAD:main")
    return bare, seed


def land(seed, path, text, msg):
    """Commit ``text`` to ``path`` on the remote's main (a squash merge, as GitHub writes one)."""
    git(seed, "pull", "-q", "--rebase", "origin", "main")
    (seed / path).write_text(text, encoding="utf-8")
    git(seed, "add", path)
    git(seed, "commit", "-qm", msg)
    git(seed, "push", "-q", "origin", "HEAD:main")


def held_card(conn, reason):
    """A done scratch card whose tree the survivor gate holds for ``reason``."""
    follow = kb.create_task(conn, title="follow-up")
    tid = kb.create_task(conn, title="done card")
    ws = kbw.resolve_workspace(kb.get_task(conn, tid))
    kbw.set_workspace_path(conn, tid, ws)
    assert kb.complete_task(conn, tid, summary="closed", survivor_none=True,
                            survivor_reason=f"evidence only; follow-up {follow}")
    ks._hold(conn, tid, reason)
    ws.mkdir(parents=True, exist_ok=True)   # completion removed the empty tree; the card's work goes here
    return tid, ws


def clone(bare, dest):
    git(dest.parent, "clone", "-q", str(bare), str(dest))
    identity(dest)
    return dest


def held_reason(conn, tid):
    return conn.execute("SELECT held_reason FROM task_workspace_survivors WHERE task_id = ?", (tid,)).fetchone()[0]


# --------------------------------------------------------------------------- squash-landed


def squash_tree(conn, remote, *, land_it=True):
    bare, seed = remote
    tid, ws = held_card(conn, "survivor_unavailable: reclaim held (repository repo has local commits not on any "
                              "remote); was: survivor_unavailable: removal failed")
    repo = clone(bare, ws / "repo")
    git(repo, "checkout", "-qb", "daedalus/fix")
    fixed = "def a():\n    return 10\n\n\n\n\n\ndef b():\n    return 2\n"
    (repo / "app.py").write_text(fixed, encoding="utf-8")
    git(repo, "commit", "-qam", "fix a, part 1")
    (repo / "NOTES.md").write_text("why a returns 10\n", encoding="utf-8")
    git(repo, "add", "NOTES.md")
    git(repo, "commit", "-qm", "fix a, part 2")
    if land_it:
        # One squash commit carries both commits' content; then main moves on in the same file and another.
        git(seed, "pull", "-q", "origin", "main")
        (seed / "app.py").write_text(fixed, encoding="utf-8")
        (seed / "NOTES.md").write_text("why a returns 10\n", encoding="utf-8")
        git(seed, "add", ".")
        git(seed, "commit", "-qm", "fix a (#1) [squash]")
        git(seed, "push", "-q", "origin", "HEAD:main")
        land(seed, "app.py", "def a():\n    return 10\n\n\n\n\n\ndef b():\n    return 20\n", "b returns 20")
        land(seed, "README", "readme v2\n", "readme")
    return tid, ws, repo


def test_squash_landed_repo_is_removed(board, remote):
    tid, ws, repo = squash_tree(board, remote)
    git(repo, "branch", "-D", "main")   # the feature branch alone, as a worker leaves it
    rows = kr.sweep(board, dry_run=False, min_age_days=0)
    assert [r["outcome"] for r in rows] == ["reclaimed"], rows[0].get("why")
    assert rows[0]["basis"] == "content"
    assert not ws.exists()
    survivor = json.loads(board.execute("SELECT survivor FROM task_workspace_survivors WHERE task_id = ?",
                                        (tid,)).fetchone()[0])
    assert survivor["kind"] == "reclaimed" and survivor["basis"] == "content"
    assert [c["checkout"] for c in survivor["checkouts"]] == ["repo"]
    assert held_reason(board, tid) is None


def test_squash_landed_then_rewritten_on_main_is_removed(board, remote):
    """The squash landed on a newer main (its bytes were never the worker's), then main rewrote the same line:
    merging onto the tip conflicts, merging onto the version the squash produced does not."""
    bare, seed = remote
    tid, ws = held_card(board, "survivor_unavailable: nested repository requires separate recovery")
    repo = clone(bare, ws / "repo")
    (repo / "app.py").write_text("def a():\n    return 10\n\n\n\n\n\ndef b():\n    return 2\n", encoding="utf-8")
    git(repo, "commit", "-qam", "a returns 10")
    land(seed, "app.py", "def a():\n    return 1\n\n\n\n\n\ndef b():\n    return 5\n", "b returns 5")
    land(seed, "app.py", "def a():\n    return 10\n\n\n\n\n\ndef b():\n    return 5\n", "a returns 10 (#3)")
    land(seed, "app.py", "def a():\n    return 11\n\n\n\n\n\ndef b():\n    return 5\n", "a returns 11")
    rows = kr.sweep(board, dry_run=True, min_age_days=0)
    assert [r["outcome"] for r in rows] == ["would-reclaim"], rows[0].get("why")


def test_squash_not_landed_is_held_naming_the_file(board, remote):
    tid, ws, repo = squash_tree(board, remote, land_it=False)
    rows = kr.sweep(board, dry_run=False, min_age_days=0)
    assert [r["outcome"] for r in rows] == ["held"], rows[0].get("why")
    assert "content: repo/" in rows[0]["why"] and "not on the default branch by content" in rows[0]["why"]
    assert ws.is_dir() and (repo / "app.py").is_file()
    assert "not on the default branch by content" in held_reason(board, tid)


def test_dry_run_judges_by_content_and_writes_nothing(board, remote):
    tid, ws, repo = squash_tree(board, remote)
    before = held_reason(board, tid)
    rows = kr.sweep(board, dry_run=True, min_age_days=0)
    assert [r["outcome"] for r in rows] == ["would-reclaim"], rows
    assert ws.is_dir() and not kb.list_attachments(board, tid) and held_reason(board, tid) == before


def test_local_ref_the_remote_advertises_is_durable(board, remote):
    """A clone carries the remote's tags and other cards' branches (hermes-agent: archive/branch-wt-* tags). A ref
    the remote still advertises is durable there and is not this card's work; one it does not is judged."""
    bare, seed = remote
    tid, ws, repo = squash_tree(board, remote)
    git(repo, "checkout", "-qb", "other-card", "origin/main")
    (repo / "OTHER.md").write_text("another card's unmerged work\n", encoding="utf-8")
    git(repo, "add", "OTHER.md")
    git(repo, "commit", "-qm", "other card")
    git(repo, "tag", "archive/branch-other-card")
    git(repo, "push", "-q", "origin", "other-card", "archive/branch-other-card")
    git(repo, "checkout", "-q", "daedalus/fix")
    rows = kr.sweep(board, dry_run=True, min_age_days=0)
    assert [r["outcome"] for r in rows] == ["would-reclaim"], rows[0].get("why")
    git(bare, "branch", "-D", "other-card")
    git(bare, "tag", "-d", "archive/branch-other-card")
    rows = kr.sweep(board, dry_run=True, min_age_days=0)
    assert rows[0]["outcome"] == "held" and "OTHER.md is not on the default branch" in rows[0]["why"], rows


def test_stash_whose_content_landed_is_not_held(board, remote):
    tid, ws, repo = squash_tree(board, remote)
    (repo / "README").write_text("readme v2\n", encoding="utf-8")     # what main holds now
    git(repo, "stash", "-q")
    rows = kr.sweep(board, dry_run=True, min_age_days=0)
    assert [r["outcome"] for r in rows] == ["would-reclaim"], rows[0].get("why")


def test_old_ref_only_in_this_workspace_is_held(board, remote):
    """A ref committed long before the card existed is still judged: its age proves nothing about where else it
    lives (Prism d2700858e6c6)."""
    tid, ws, repo = squash_tree(board, remote)
    git(repo, "checkout", "-qb", "old-upstream", "origin/main")
    (repo / "OLD.md").write_text("upstream release notes\n", encoding="utf-8")
    git(repo, "add", "OLD.md")
    old = dict(os.environ, GIT_COMMITTER_DATE="2020-01-01T00:00:00Z", GIT_AUTHOR_DATE="2020-01-01T00:00:00Z")
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "v0.1"], env=old, check=True)
    git(repo, "tag", "v0.1")
    git(repo, "checkout", "-q", "daedalus/fix")
    git(repo, "branch", "-D", "old-upstream")
    rows = kr.sweep(board, dry_run=False, min_age_days=0)
    assert rows[0]["outcome"] == "held" and "OLD.md" in rows[0]["why"], rows
    assert ws.is_dir()


# --------------------------------------------------------------------------- Prism round 1 (058ec8b1ea47)


def verdict(ws):
    with ks.ContentContext() as ctx:
        return ks.content_verdict(ws, ctx)


def landed_clone(board, remote):
    """A held card whose clone sits clean on the remote's main: removable as it stands."""
    bare, _seed = remote
    tid, ws = held_card(board, "survivor_unavailable: nested repository requires separate recovery")
    repo = clone(bare, ws / "repo")
    assert verdict(ws)["removable"]
    return tid, ws, repo


def test_staged_edit_restored_in_the_work_tree_is_held(board, remote):
    """ba0ec3e7ea6f: the staged version is the only copy of the edit."""
    tid, ws, repo = landed_clone(board, remote)
    (repo / "README").write_text("staged only\n", encoding="utf-8")
    git(repo, "add", "README")
    git(repo, "restore", "--worktree", "README")
    v = verdict(ws)
    assert not v["removable"] and "repo/staged: README" in v["reason"], v


def test_emptied_index_alone_is_not_work(board, remote):
    """The staged check judges staged bytes, not entries missing from the index (a mutation sandbox)."""
    tid, ws, repo = landed_clone(board, remote)
    git(repo, "read-tree", "--empty")
    assert verdict(ws)["removable"]


def test_commit_named_only_by_a_stale_tracking_ref_is_held(board, remote):
    """0f8c4f973215: the remote branch is gone, the unpruned tracking ref is the last name for the commit."""
    bare, _seed = remote
    tid, ws, repo = landed_clone(board, remote)
    git(repo, "checkout", "-qb", "feature")
    (repo / "FEATURE.md").write_text("feature\n", encoding="utf-8")
    git(repo, "add", "FEATURE.md")
    git(repo, "commit", "-qm", "feature")
    git(repo, "push", "-q", "origin", "feature")
    git(repo, "checkout", "-q", "main")
    git(repo, "branch", "-D", "feature")
    git(bare, "branch", "-D", "feature")
    v = verdict(ws)
    assert not v["removable"] and "FEATURE.md" in v["reason"], v


def test_commit_named_only_by_an_annotated_tag_is_held(board, remote):
    """4c5756d4548d: the tag object is peeled to its commit."""
    tid, ws, repo = landed_clone(board, remote)
    git(repo, "checkout", "-qb", "rel")
    (repo / "TAGGED.md").write_text("only under the tag\n", encoding="utf-8")
    git(repo, "add", "TAGGED.md")
    git(repo, "commit", "-qm", "tagged")
    git(repo, "tag", "-a", "v9", "-m", "v9")
    git(repo, "checkout", "-q", "main")
    git(repo, "branch", "-D", "rel")
    v = verdict(ws)
    assert not v["removable"] and "TAGGED.md" in v["reason"], v


def test_file_beside_a_bare_repository_is_remainder(board, remote, monkeypatch):
    """6a8ad33aaa76: a file git does not keep at a bare repository's top is judged like any loose file."""
    bare, _seed = remote
    tid, ws = held_card(board, "survivor_unavailable: nested repository requires separate recovery")
    mirror = ws / "m.git"
    git(ws, "clone", "-q", "--bare", str(bare), str(mirror))
    (mirror / "results.json").write_text("{}\n", encoding="utf-8")
    (mirror / "out").mkdir()
    (mirror / "out" / "log.txt").write_text("log\n", encoding="utf-8")
    v = verdict(ws)
    assert v["removable"] and v["remainder"] == ["m.git/out/log.txt", "m.git/results.json"], v
    monkeypatch.setattr(ks, "CONTENT_REMAINDER_CAP", 1)
    v = verdict(ws)
    assert not v["removable"] and "m.git/" in v["reason"], v


def test_unlanded_submodule_pin_is_held(board, remote, tmp_path):
    """33ceaf8427f0: the child commit is on its default branch, the parent's new pin is not on the parent's."""
    sub = tmp_path / "sub.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(sub))
    sseed = clone(sub, tmp_path / "sseed")
    for n in ("a", "b"):
        (sseed / "f").write_text(n, encoding="utf-8")
        git(sseed, "add", "f")
        git(sseed, "commit", "-qm", n)
    git(sseed, "push", "-q", "origin", "HEAD:main")
    a = git(sseed, "rev-parse", "HEAD~1")
    bare, seed = remote
    git(seed, "pull", "-q", "origin", "main")
    git(seed, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub), "sub")
    git(seed / "sub", "checkout", "-q", a)
    git(seed, "add", "sub")
    git(seed, "commit", "-qm", "pin a")
    git(seed, "push", "-q", "origin", "HEAD:main")
    tid, ws = held_card(board, "survivor_unavailable: nested repository requires separate recovery")
    repo = clone(bare, ws / "repo")
    # The pin moves to b in an unpushed commit; there is no child checkout, so only the pin carries it.
    b = git(sseed, "rev-parse", "HEAD")
    git(repo, "update-index", "--cacheinfo", f"160000,{b},sub")
    git(repo, "commit", "-qm", "pin b")
    v = verdict(ws)
    assert not v["removable"] and f"sub submodule pin {b[:12]}" in v["reason"], v


def test_pin_recorded_only_below_the_path_does_not_count(board, remote, tmp_path):
    """ac1668f33011: main once pinned sub/child at B; the unpushed pin of sub at B is not on main."""
    sub = tmp_path / "sub.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(sub))
    sseed = clone(sub, tmp_path / "sseed")
    for n in ("a", "b"):
        (sseed / "f").write_text(n, encoding="utf-8")
        git(sseed, "add", "f")
        git(sseed, "commit", "-qm", n)
    git(sseed, "push", "-q", "origin", "HEAD:main")
    a, b = git(sseed, "rev-parse", "HEAD~1"), git(sseed, "rev-parse", "HEAD")
    bare, seed = remote
    git(seed, "pull", "-q", "origin", "main")
    git(seed, "update-index", "--add", "--cacheinfo", f"160000,{b},sub/child")
    git(seed, "commit", "-qm", "pin sub/child at b")
    git(seed, "rm", "-q", "--cached", "sub/child")
    git(seed, "update-index", "--add", "--cacheinfo", f"160000,{a},sub")
    git(seed, "commit", "-qm", "sub at a")
    git(seed, "push", "-q", "origin", "HEAD:main")
    tid, ws = held_card(board, "survivor_unavailable: nested repository requires separate recovery")
    repo = clone(bare, ws / "repo")
    git(repo, "update-index", "--cacheinfo", f"160000,{b},sub")
    git(repo, "commit", "-qm", "pin sub at b")
    v = verdict(ws)
    assert not v["removable"] and f"sub submodule pin {b[:12]}" in v["reason"], v


def test_edit_under_assume_unchanged_is_held(board, remote):
    """823dea4f0cae: git trusts the flag over the file, so the flag itself holds the tree."""
    tid, ws, repo = landed_clone(board, remote)
    git(repo, "update-index", "--assume-unchanged", "README")
    (repo / "README").write_text("unique bytes under the flag\n", encoding="utf-8")
    v = verdict(ws)
    assert not v["removable"] and "repo/README has an index flag" in v["reason"], v


def test_directory_named_like_a_bare_metadata_file_is_remainder(board, remote):
    """9318dba6ed51: `description` is a file in git; a directory by that name is not git's."""
    bare, _seed = remote
    tid, ws = held_card(board, "survivor_unavailable: nested repository requires separate recovery")
    mirror = ws / "m.git"
    git(ws, "clone", "-q", "--bare", str(bare), str(mirror))
    (mirror / "description").unlink()
    (mirror / "description").mkdir()
    (mirror / "description" / "results.json").write_text("{}\n", encoding="utf-8")
    v = verdict(ws)
    assert v["removable"] and v["remainder"] == ["m.git/description/results.json"], v


def test_mode_only_change_is_held(board, remote):
    """33ceaf8427f0 (round 2): chmod +x reuses a known blob; the mode itself is the change."""
    tid, ws, repo = landed_clone(board, remote)
    git(repo, "update-index", "--chmod=+x", "README")
    git(repo, "commit", "-qm", "exec")
    os.chmod(repo / "README", 0o755)
    v = verdict(ws)
    assert not v["removable"] and "README mode 100755" in v["reason"], v


def test_index_flag_scan_that_fails_holds(board, remote, monkeypatch):
    """51d8268bd44b: a failed ls-files is not proof of no flags."""
    tid, ws, repo = landed_clone(board, remote)
    real = ks._git

    def failing(cwd, *args, **kw):
        if args[:2] == ("ls-files", "-v"):
            return subprocess.CompletedProcess(args, 1, b"", b"")
        return real(cwd, *args, **kw)
    monkeypatch.setattr(ks, "_git", failing)
    v = verdict(ws)
    assert not v["removable"] and "index flags cannot be read" in v["reason"], v


def test_added_then_reverted_on_an_unpushed_branch_is_held(board, remote):
    """414ac3859ed6: the middle commit holds the only copy."""
    tid, ws, repo = landed_clone(board, remote)
    git(repo, "checkout", "-qb", "feature")
    (repo / "experiment.py").write_text("only here\n", encoding="utf-8")
    git(repo, "add", "experiment.py")
    git(repo, "commit", "-qm", "try")
    git(repo, "rm", "-q", "experiment.py")
    git(repo, "commit", "-qm", "revert")
    v = verdict(ws)
    assert not v["removable"] and "experiment.py" in v["reason"], v


def submodule_parent(board, remote, tmp_path):
    """Parent main pins sub at A; the child remote's main is at B. Returns (ws, repo, a, b)."""
    sub = tmp_path / "sub.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(sub))
    sseed = clone(sub, tmp_path / "sseed")
    for n in ("a", "b"):
        (sseed / "f").write_text(n, encoding="utf-8")
        git(sseed, "add", "f")
        git(sseed, "commit", "-qm", n)
    git(sseed, "push", "-q", "origin", "HEAD:main")
    a, b = git(sseed, "rev-parse", "HEAD~1"), git(sseed, "rev-parse", "HEAD")
    bare, seed = remote
    git(seed, "pull", "-q", "origin", "main")
    git(seed, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub), "sub")
    git(seed / "sub", "checkout", "-q", a)
    git(seed, "add", "sub")
    git(seed, "commit", "-qm", "pin a")
    git(seed, "push", "-q", "origin", "HEAD:main")
    tid, ws = held_card(board, "survivor_unavailable: nested repository requires separate recovery")
    repo = clone(bare, ws / "repo")
    return ws, repo, a, b, sub


def test_unstaged_submodule_pin_change_is_held(board, remote, tmp_path):
    """4cb52a173acb: the child moved to B; only the parent's work tree records the new pin."""
    ws, repo, a, b, sub = submodule_parent(board, remote, tmp_path)
    # The child checkout, as `submodule update --init` leaves it (that verb is fenced in this suite).
    (repo / "sub").rmdir()
    git(repo, "clone", "-q", "--no-checkout", str(sub), "sub")
    git(repo / "sub", "checkout", "-q", a)
    assert verdict(ws)["removable"], verdict(ws)
    git(repo / "sub", "checkout", "-q", b)
    v = verdict(ws)
    assert not v["removable"] and "repo/sub checkout is not at the pinned" in v["reason"], v


def test_deinitialized_submodule_repository_is_held(board, remote, tmp_path):
    """2fac4638df31: .git/modules/sub keeps refs with no checkout to judge them."""
    ws, repo, a, b, sub = submodule_parent(board, remote, tmp_path)
    # What `submodule deinit` leaves behind: the module's repository with no checkout.
    git(repo, "clone", "-q", "--bare", str(sub), str(repo / ".git" / "modules" / "sub"))
    v = verdict(ws)
    assert not v["removable"] and "repo/.git/modules/sub is a submodule repository with no checkout" in v["reason"], v


def test_bare_detached_head_is_judged(board, remote):
    """f02a6bc4767c."""
    bare, _seed = remote
    tid, ws, repo = landed_clone(board, remote)
    git(repo, "checkout", "-q", "--detach")
    (repo / "DETACHED.md").write_text("only under HEAD\n", encoding="utf-8")
    git(repo, "add", "DETACHED.md")
    git(repo, "commit", "-qm", "detached")
    sha = git(repo, "rev-parse", "HEAD")
    mirror = ws / "m.git"
    git(ws, "clone", "-q", "--bare", str(bare), str(mirror))
    git(mirror, "fetch", "-q", str(repo), sha)
    git(mirror, "update-ref", "--no-deref", "HEAD", sha)
    git(repo, "checkout", "-q", "main")
    import shutil
    shutil.rmtree(repo)
    v = verdict(ws)
    assert not v["removable"] and "DETACHED.md" in v["reason"], v


def test_deletion_of_a_file_main_edited_is_held(board, remote):
    """16f1cdf6db38: main changed the file's bytes but never deleted it."""
    bare, seed = remote
    tid, ws, repo = landed_clone(board, remote)
    git(repo, "rm", "-q", "README")
    git(repo, "commit", "-qm", "drop README")
    land(seed, "README", "readme edited on main\n", "edit")
    v = verdict(ws)
    assert not v["removable"] and "README deleted, still on the default branch" in v["reason"], v


def test_same_length_rewrite_with_mtime_put_back_changes_the_fingerprint(tmp_path):
    """5094ad34f6e1."""
    f = tmp_path / "x"
    f.write_text("aaaa", encoding="utf-8")
    st = f.stat()
    before = ks.tree_fingerprint(tmp_path)
    f.write_text("bbbb", encoding="utf-8")
    os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert ks.tree_fingerprint(tmp_path) != before


def test_local_remote_that_borrows_objects_is_refused(board, tmp_path):
    """a9e4531daa5a: a --shared bare remote reads its objects from the workspace it would outlive."""
    tid, ws = held_card(board, "survivor_unavailable: nested repository requires separate recovery")
    repo = ws / "repo"
    git(ws, "init", "-q", "-b", "main", str(repo))
    identity(repo)
    (repo / "WORK.md").write_text("unique work\n", encoding="utf-8")
    git(repo, "add", "WORK.md")
    git(repo, "commit", "-qm", "work")
    borrowed = tmp_path / "durable" / "borrow.git"
    borrowed.parent.mkdir()
    git(tmp_path, "clone", "-q", "--bare", "--shared", str(repo), str(borrowed))
    git(repo, "remote", "add", "origin", str(borrowed))
    v = verdict(ws)
    assert not v["removable"] and "does not hold its own objects" in v["reason"], v


def test_uncommitted_edit_on_landed_branch_is_held(board, remote):
    tid, ws, repo = squash_tree(board, remote)
    (repo / "README").write_text("an edit nobody committed\n", encoding="utf-8")
    rows = kr.sweep(board, dry_run=False, min_age_days=0)
    assert rows[0]["outcome"] == "held" and "repo/README" in rows[0]["why"], rows
    assert ws.is_dir()


# --------------------------------------------------------------------------- nested repositories


def nested_tree(conn, remote, *, extra=None):
    """repo/ a clean clone; repo/r3/wt-M0 a linked worktree with an emptied index and a pre-rebase commit whose
    change landed; mainwt/ a second clone; copy/ a plain copy whose worktree link is dead."""
    bare, seed = remote
    tid, ws = held_card(conn, "survivor_unavailable: nested repository requires separate recovery (repo/r3/wt-M0)")
    repo = clone(bare, ws / "repo")
    wt = repo / "r3" / "wt-M0"
    git(repo, "worktree", "add", "-q", "-b", "mut", str(wt), "HEAD")
    (wt / "app.py").write_text("def a():\n    return 1\n\n\n\n\n\ndef b():\n    return 3\n", encoding="utf-8")
    git(wt, "commit", "-qam", "b returns 3 (pre-rebase)")
    git(wt, "read-tree", "--empty")   # a mutation sandbox: every file still on disk, the index emptied
    land(seed, "README", "readme v2\n", "main moves first")
    land(seed, "app.py", "def a():\n    return 1\n\n\n\n\n\ndef b():\n    return 3\n", "b returns 3 (#2)")
    clone(bare, ws / "mainwt")
    # A dead worktree link: a plain copy of the clone whose .git file names a worktree dir that is gone.
    copy = ws / "qa" / "copy"
    copy.mkdir(parents=True)
    for name in ("app.py", "README"):
        (copy / name).write_bytes((ws / "mainwt" / name).read_bytes())
    (copy / ".git").write_text(f"gitdir: {ws / 'mainwt' / '.git' / 'worktrees' / 'gone'}\n", encoding="utf-8")
    (ws / "qa" / "review.log").write_text("argus findings\n", encoding="utf-8")
    (repo / "node_modules" / "left").mkdir(parents=True)
    (repo / "node_modules" / "left" / "index.js").write_text("module.exports = 1\n", encoding="utf-8")
    (repo / ".git" / "info" / "exclude").write_text("node_modules/\n", encoding="utf-8")
    if extra:
        extra(ws, wt, copy)
    return tid, ws


def test_nested_repositories_all_landed_are_removed(board, remote):
    tid, ws = nested_tree(board, remote)
    rows = kr.sweep(board, dry_run=False, min_age_days=0)
    assert [r["outcome"] for r in rows] == ["reclaimed"], rows[0].get("why")
    assert not ws.exists()
    survivor = json.loads(board.execute("SELECT survivor FROM task_workspace_survivors WHERE task_id = ?",
                                        (tid,)).fetchone()[0])
    kinds = {c["checkout"]: c["kind"] for c in survivor["checkouts"]}
    assert kinds == {"repo": "repo", "mainwt": "repo", "repo/r3/wt-M0": "linked", "qa/copy": "dangling"}, kinds
    tar = next(a for a in kb.list_attachments(board, tid) if a.filename.endswith(".tar.gz"))
    with tarfile.open(fileobj=io.BytesIO(Path(tar.stored_path).read_bytes()), mode="r:gz") as t:
        assert t.getnames() == ["qa/review.log"], "only the remainder is attached; the dependency folder is not"


@pytest.mark.parametrize("what", ["untracked", "copy-edit", "stash"])
def test_nested_repository_with_unlanded_work_is_held(board, remote, what):
    def extra(ws, wt, copy):
        if what == "untracked":
            (wt / "probe_new.py").write_text("print('only here')\n", encoding="utf-8")
        elif what == "copy-edit":
            (copy / "README").write_text("edited in the copy, nowhere else\n", encoding="utf-8")
        else:
            (ws / "mainwt" / "README").write_text("stashed\n", encoding="utf-8")
            git(ws / "mainwt", "stash", "-q")
    tid, ws = nested_tree(board, remote, extra=extra)
    rows = kr.sweep(board, dry_run=False, min_age_days=0)
    assert [r["outcome"] for r in rows] == ["held"], rows[0].get("why")
    named = {"untracked": "repo/r3/wt-M0/probe_new.py", "copy-edit": "qa/copy/README",
             "stash": "README is not on the default branch by content"}
    assert named[what] in rows[0]["why"], rows
    assert ws.is_dir()


# --------------------------------------------------------------------------- oversized captures


def oversized_tree(conn, *, notes=b"what the snapshot showed\n"):
    tid, ws = held_card(conn, "survivor_unavailable: implementation artifact exceeds attachment limit")
    snap = ws / "snapshot" / "profiles" / "p"
    snap.mkdir(parents=True)
    with open(snap / "turns.db", "wb") as fh:   # sparse: a large stale copy of a live database
        fh.truncate(300 * 1024 * 1024)
    (snap / "turns.db-wal").write_bytes(b"\0" * 4096)
    (ws / "wr-dryrun-1019.json").write_bytes(b"{}" * 1024)
    (ws / ".venv" / "lib").mkdir(parents=True)
    (ws / ".venv" / "lib" / "x.py").write_text("x = 1\n", encoding="utf-8")
    (ws / "evidence.md").write_bytes(notes)
    return tid, ws


def test_oversized_capture_of_rebuildable_bytes_is_removed(board):
    tid, ws = oversized_tree(board)
    # The capture path still holds it: 300 MiB of database snapshot is over its raw cap.
    assert kr._capture_one(board, kr.candidates(board, min_age_days=0)[0], {}, dry_run=True)["outcome"] == "held"
    rows = kr.sweep(board, dry_run=False, min_age_days=0)
    assert [r["outcome"] for r in rows] == ["reclaimed"], rows[0].get("why")
    assert rows[0]["rebuildable"].keys() == {"database snapshot", "dry-run output", "dependency folder"}
    assert not ws.exists()
    tar = next(a for a in kb.list_attachments(board, tid) if a.filename.endswith(".tar.gz"))
    with tarfile.open(tar.stored_path, mode="r:gz") as t:
        assert t.getnames() == ["evidence.md"]
        assert t.extractfile("evidence.md").read() == b"what the snapshot showed\n"


def test_remainder_over_the_cap_is_held_naming_the_file(board, monkeypatch):
    monkeypatch.setattr(ks, "CONTENT_REMAINDER_CAP", 1024)
    tid, ws = oversized_tree(board, notes=b"n" * 4096)
    rows = kr.sweep(board, dry_run=False, min_age_days=0)
    assert [r["outcome"] for r in rows] == ["held"], rows[0].get("why")
    assert "evidence.md 4096" in rows[0]["why"] and "over the 1024 cap" in rows[0]["why"], rows
    assert (ws / "evidence.md").is_file()


def test_tree_changed_after_the_content_verdict_is_held(board, remote, monkeypatch):
    tid, ws, repo = squash_tree(board, remote)
    real = kr.capture

    def late_write(conn, task_id, p):
        out = real(conn, task_id, p)
        (repo / ".git" / "late").write_text("a write inside the repository after the verdict\n", encoding="utf-8")
        return out
    monkeypatch.setattr(kr, "capture", late_write)
    assert kr.sweep(board, dry_run=False, min_age_days=0)[0]["outcome"] == "held"
    assert (repo / ".git" / "late").is_file()


def test_content_check_never_writes_inside_the_tree(board, remote, tmp_path):
    tid, ws = nested_tree(board, remote)
    before = ks.tree_fingerprint(ws)
    with ks.ContentContext() as ctx:
        verdict = ks.content_verdict(ws, ctx)
    assert verdict["removable"], verdict["reason"]
    assert ks.tree_fingerprint(ws) == before


@pytest.mark.parametrize("rel, cls", [
    ("snapshot/var/subs.db", "database snapshot"), ("a/node_modules/x/y.js", "dependency folder"),
    ("p/__pycache__/m.pyc", "dependency folder"), ("wr-dryrun-out.json", "dry-run output"),
    ("x/.cache/blob", "cache"), ("notes.md", None), ("node_modules", None), ("db/readme.txt", None),
])
def test_rebuildable_classes_are_named(rel, cls):
    assert ks.rebuildable_class(rel) == cls


def test_clone_of_a_local_checkout_is_judged_against_that_checkouts_origin(tmp_path):
    """t_1e7a5864 cloned ~/.hermes/hermes-agent: its default branch is that checkout's GitHub origin."""
    local = tmp_path / "hermes-agent"
    git(tmp_path, "init", "-q", str(local))
    git(local, "remote", "add", "origin", "https://github.com/ANG-Ventures/hermes-agent.git")
    assert ks._local_upstream(str(local)) == "https://github.com/ANG-Ventures/hermes-agent.git"
    assert ks._local_upstream(f"file://{local}") == "https://github.com/ANG-Ventures/hermes-agent.git"
    assert ks._local_upstream("https://github.com/x/y.git") is None
    git(local, "remote", "set-url", "origin", str(tmp_path / "elsewhere"))
    assert ks._local_upstream(str(local)) is None
