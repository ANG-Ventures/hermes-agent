"""Checkouts of this repository's product for tests that deploy over one: its git objects are written once per test
process, and every checkout has a repository, an index and files of its own."""
from __future__ import annotations

import functools
import os
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
_NOT_PRODUCT = ("tests", "apps", "evals", "scripts", "skills", "optional-skills", ".github")


def git(tree, *args, stdin=""):
    return subprocess.run(["git", "-C", str(tree), "-c", "user.name=t", "-c", "user.email=t@t.invalid", *args],
                          check=True, capture_output=True, timeout=120, input=stdin.encode()).stdout.decode()


@functools.cache
def commit(store):
    """The commit, in the bare repository ``store``, of the product as it is on disk: untracked files too, the bytes
    unfiltered, a link as the file it names."""
    names = [n for n in git(REPO, "ls-files", "-z", "-co", "--exclude-standard", "--", "*.py", "*.yaml", "*.json",
                            "*.toml", *(f":!{d}/" for d in _NOT_PRODUCT)).split("\0") if n and (REPO / n).is_file()]
    in_store = functools.partial(git, REPO, f"--git-dir={store}")
    in_store("init", "-q", "--bare")
    blobs = in_store("hash-object", "-w", "--no-filters", "--stdin-paths", stdin="\n".join(names)).split()
    in_store("update-index", "-z", "--index-info", stdin="".join(
        f"{'100755' if os.access(REPO / n, os.X_OK) else '100644'} {blob}\t{n}\0"
        for n, blob in zip(names, blobs, strict=True)))
    return in_store("commit-tree", "-m", "X", in_store("write-tree").strip()).strip()


def checkout(tree, store):
    """A repository at ``tree`` with the product as its one commit. It reads the objects of ``store`` and writes its
    own; it is no clone, whose ``origin`` would be a way to write to the store."""
    at = commit(store)
    git(store, "init", "-q", str(tree))
    (tree / ".git" / "objects" / "info" / "alternates").write_text(f"{store / 'objects'}\n", encoding="utf-8")
    git(tree, "reset", "-q", "--hard", at)
