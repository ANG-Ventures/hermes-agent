"""skill_view's legacy flat ``<name>.md`` lookup must not list directories inside skill packages
(every match there is package-owned and rejected), while add/rename/remove stay visible."""

import errno
import json
import os
import sys
from unittest.mock import patch

import pytest

from tools.skills_tool import _is_package_owned_markdown, _iter_flat_md_py311, _iter_legacy_flat_md, skill_view


def _sk(name: str) -> str:
    return f"---\nname: {name}\ndescription: d {name}\n---\nbody {name}\n"


def _w(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _view(root, name):
    with patch("tools.skills_tool.SKILLS_DIR", root):
        return json.loads(skill_view(name, preprocess=False))


def test_legacy_lookup_does_not_list_skill_package_internals(tmp_path, monkeypatch):
    root = tmp_path / "skills"
    _w(root / "cat" / "pkg" / "SKILL.md", _sk("pkg"))
    for i in range(5):  # a package with a deep non-support tree (e.g. vendored docs)
        _w(root / "cat" / "pkg" / "docs" / f"d{i}" / "x" / "page.md", "owned")
    _w(root / "cat" / "flat.md", _sk("flat"))
    listed = []
    real = os.scandir

    def counting(p="."):
        listed.append(p)
        return real(p)

    monkeypatch.setattr(os, "scandir", counting)
    assert list(_iter_legacy_flat_md(root, "flat.md")) == [root / "cat" / "flat.md"]
    if sys.version_info[:2] != (3, 12):
        assert str(root) in [os.fspath(p) for p in listed if isinstance(p, (str, os.PathLike))], listed
        pkg = os.path.join(str(root), "cat", "pkg")
        inside = [p for p in listed if isinstance(p, (str, os.PathLike))
                  and (os.fspath(p) + os.sep).startswith(pkg + os.sep)]
        assert not inside, inside
    monkeypatch.setattr(os, "scandir", real)
    assert _view(root, "flat")["path"] == os.path.join("cat", "flat.md")


def _rel(paths, root):
    return [os.path.relpath(p, root) for p in paths]


def _assert_matches_rglob(root, names):
    """Accepted legacy hits equal rglob's in exact order on every supported Python version."""
    for n in names:
        want = _rel([p for p in root.rglob(f"{n}.md") if not _is_package_owned_markdown(p, root)], root)
        got = _rel([p for p in _iter_legacy_flat_md(root, f"{n}.md")
                    if not _is_package_owned_markdown(p, root)], root)
        assert got == want, n


@pytest.mark.skipif(sys.version_info >= (3, 12), reason="the 3.11 walk stands in for 3.11's rglob")
def test_the_python_311_walk_matches_rglob_on_random_trees(tmp_path):
    import random

    rng = random.Random(11)
    for tree in range(60):
        root = tmp_path / f"t{tree}"
        root.mkdir()
        made = [root]
        for _ in range(30):
            at = rng.choice(made) / f"{rng.choice('abcde')}{rng.randint(0, 9)}"
            if at.exists():
                continue
            at.mkdir()
            made.append(at)
            if rng.random() < 0.3:
                (at / "SKILL.md").write_text(_sk("s"))
            kind = rng.choice(["file", "dir", "dangling", "none", "none"])
            flat = at / "x.md"
            if kind == "file":
                flat.write_text("x")
            elif kind == "dir":
                flat.mkdir()
            elif kind == "dangling":
                flat.symlink_to(root / "nowhere")
        _assert_matches_rglob(root, ["x"])


@pytest.mark.parametrize("code, raises", [(errno.EMFILE, True), (errno.ENFILE, True), (errno.EIO, True),
                                          (errno.ENOENT, False), (errno.ENOTDIR, False), (errno.EACCES, False)])
def test_the_python_311_walk_hides_only_a_missing_or_unreadable_directory(tmp_path, monkeypatch, code, raises):
    """Out of file descriptors must not read as "no such skill"."""
    _w(tmp_path / "bad" / "x.md", "x")
    _w(tmp_path / "bad" / "deep" / "x.md", "x")
    real = os.scandir

    def failing(p="."):
        if os.path.basename(p) == "bad":
            raise OSError(code, os.strerror(code), p)
        return real(p)

    monkeypatch.setattr(os, "scandir", failing)
    if raises:
        with pytest.raises(OSError) as caught:
            list(_iter_flat_md_py311(str(tmp_path), "x.md"))
        assert caught.value.errno == code
    else:
        assert list(_iter_flat_md_py311(str(tmp_path), "x.md")) == [tmp_path / "bad" / "x.md"]


def test_legacy_lookup_sees_add_rename_remove(tmp_path):
    root = tmp_path / "skills"
    _w(root / "cat" / "pkg" / "SKILL.md", _sk("pkg"))
    _w(root / "cat" / "pkg" / "sub" / "owned.md", _sk("owned"))
    _w(root / "Owned.md", _sk("Owned"))  # case variant: the filesystem's own case rule decides
    (root / "a" / "owned.md").mkdir(parents=True)  # rglob matches directories too
    _w(tmp_path / "outside" / "owned.md", _sk("owned"))
    (root / "link").symlink_to(tmp_path / "outside", target_is_directory=True)  # never entered
    # Competing sibling branches with a deeper match: the walk order is rglob's.
    for rel in ("a/sib.md", "a/x/y/sib.md", "b/sib.md", "b/z/sib.md", "c/q/r/s/sib.md", "sib.md"):
        _w(root / rel, _sk("sib"))
    _assert_matches_rglob(root, ["owned", "Owned", "flat", "pkg", "sib"])
    (root / "a" / "owned.md").rmdir()
    (root / "Owned.md").unlink()
    assert _view(root, "owned")["success"] is False  # package-owned markdown never shadows
    assert _view(root, "flat")["success"] is False
    _w(root / "cat" / "flat.md", _sk("flat"))
    assert _view(root, "flat")["path"] == os.path.join("cat", "flat.md")
    (root / "cat" / "flat.md").rename(root / "other.md")
    assert _view(root, "flat")["success"] is False
    assert _view(root, "other")["path"] == "other.md"
    (root / "other.md").unlink()
    assert _view(root, "other")["success"] is False
    (root / "cat" / "pkg" / "SKILL.md").unlink()  # package gone: its markdown becomes a legacy skill
    assert _view(root, "owned")["path"] == os.path.join("cat", "pkg", "sub", "owned.md")
    _assert_matches_rglob(root, ["owned", "flat", "other", "sib"])


@pytest.mark.parametrize("name", ["cat/foo", "../flat", "./foo", "/foo", "alias/foo", "a\\b", "C:foo"])
def test_path_shaped_names_keep_rglob_exactly(tmp_path, name):
    """Multi-component, separator, drive and dot names are rglob's, errors and duplicates included."""
    root = tmp_path / "skills"
    for rel in ("pkg/SKILL.md", "pkg/foo.md", "flat.md", "a/cat/foo.md", "b/x/cat/foo.md"):
        _w(root / rel, _sk("s"))
    _w(tmp_path / "out" / "foo.md", _sk("s"))
    (root / "alias").symlink_to(tmp_path / "out", target_is_directory=True)

    def run(walk):
        try:  # rglob may raise on the call itself or while iterating
            return [os.fspath(p) for p in walk(root, f"{name}.md")]
        except Exception as exc:  # the exception type is the compared result
            return type(exc)

    assert run(_iter_legacy_flat_md) == run(type(root).rglob)
