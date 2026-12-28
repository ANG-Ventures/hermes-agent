"""Skill name -> file table, so a lookup by name checks a few files instead of walking every skill folder.

``skill_view`` used to walk all of ~2,100 skill folders for each lookup (about 10,000 file calls, 20 s in a
busy gateway). The background refresh (``agent.skills_refresh``) walks them anyway; the table here is one more
answer of that pass and costs it no second walk. A lookup trusts the table only for a name it holds, and only
while every file it names still has the size, times and declared name the pass saw. Anything else (no table
yet, unknown name, changed or missing file, unusual name) is answered by the full walk, as without a table.

The one thing a lookup cannot see is a second skill of the same name that another process added since the
last pass: the "share this name" refusal then comes one refresh later. ``skill_manage`` never writes on the
table's word (``tools.skill_manager_tool._find_skill``). A flat ``<name>.md`` inside an excluded folder
(``.archive``, ``.git`` ...) is not in the table, so it does not compete with a real skill of that name.

``skills.name_index: false`` turns the table off for a profile; so does ``skills.background_refresh: false``,
because nothing would keep it current.
"""
from __future__ import annotations

import os
import sys
import unicodedata
from pathlib import Path
from typing import Any, Iterable, NamedTuple, Optional, Sequence

from agent import skills_refresh
from agent.skill_utils import _is_dir_redirect, _skills_cfg_get
from utils.files import file_signature


class _Skill(NamedTuple):
    path: Path
    signature: tuple
    declared: Any


class _Root(NamedTuple):
    skills: dict[str, _Skill]  # by path, in the walk's order
    names: dict[str, list[_Skill]]  # by directory name and by declared name
    markdown: dict[str, list[str]]  # loose Markdown files by folded file name


def enabled() -> bool:
    """False when the active profile's config.yaml switches the table, or the refresh that fills it, off."""
    return _skills_cfg_get("name_index") is not False and skills_refresh.enabled()


def _fold(text: str) -> str:
    """Equal for two spellings any supported filesystem may treat as one file; the filesystem then decides."""
    return unicodedata.normalize("NFC", text).casefold()


@skills_refresh.once_per_pass
def _read_root(folder: Path) -> _Root:
    from agent.prompt_builder import _build_skills_manifest  # health: allow PLC0415 -- heavy import, needed only here
    from tools.skills_tool import _declared_skill_name  # health: allow PLC0415 -- skills_tool imports this module
    manifest = _build_skills_manifest(folder)
    found = _Root({}, {}, {})
    files = {os.path.join(folder, rel): tuple(version[:4]) for rel, version in manifest.items()
             if os.path.basename(rel) == "SKILL.md"}
    for path in sorted(files):
        skill_md = Path(path)
        skill = _Skill(skill_md, files[path], _declared_skill_name(skill_md, unchanged=files[path]))
        found.skills[path] = skill
        names = {skill_md.parent.name, skill.declared if isinstance(skill.declared, str) else skill_md.parent.name}
        for name in names:
            found.names.setdefault(name, []).append(skill)
    for path in manifest.markdown:
        found.markdown.setdefault(_fold(os.path.basename(path)), []).append(path)
    return found


def _through_link(path: Path, folder: str) -> bool:
    """A directory between *folder* and *path* is a symlink or junction."""
    return any(_is_dir_redirect(str(parent)) for parent in path.parents if len(str(parent)) > len(folder))


class NameTable:
    """The names under one ordered list of skill folders, as one pass saw them."""

    def __init__(self, folders: Iterable[Path]) -> None:
        self._roots = {str(folder): _read_root(folder) for folder in folders}

    def matches(self, folder: Path, name: str) -> tuple[list[Path], list[Path]]:
        """What the full walk of *folder* yields for *name*: SKILL.md files, legacy flat ``<name>.md`` files."""
        root = self._roots[str(folder)]
        return [skill.path for skill in root.names.get(name, ())], self._flat(str(folder), root, name)

    @staticmethod
    def _flat(folder: str, root: _Root, name: str) -> list[Path]:
        *above, last = f"{name}.md".split("/")
        exists = os.path.lexists if sys.version_info >= (3, 13) else os.path.exists  # as rglob on that version
        found = []
        for path in root.markdown.get(_fold(last), ()):
            parts = Path(path).parent.relative_to(folder).parts
            base = len(parts) - len(above)
            if base < 0 or list(map(_fold, parts[base:])) != list(map(_fold, above)):
                continue
            candidate = Path(folder, *parts[:base], *above, last)
            # That walk enters no linked directory, but follows one that *name* itself spells out.
            if exists(candidate) and not _through_link(Path(folder, *parts[:base], last), folder):
                found.append(candidate)
        return found

    def confirms(self, name: str, candidates: Sequence[tuple[Optional[Path], Path]]) -> bool:
        """True when the table answers for *name* with these candidates: there is one, and each is a file it
        holds, unchanged. Several views of a linked directory are left to the full walk, which prunes them."""
        hits = [(skill.path, folder) for folder, root in self._roots.items() for skill in root.names.get(name, ())]
        if not candidates or (len(hits) > 1 and any(_through_link(path, folder) for path, folder in hits)):
            return False
        return all(any(self._holds(root, skill_dir, path) for root in self._roots.values())
                   for skill_dir, path in candidates)

    @staticmethod
    def _holds(root: _Root, skill_dir: Optional[Path], path: Path) -> bool:
        if skill_dir is None:
            return any(_fold(held) == _fold(str(path)) for held in root.markdown.get(_fold(path.name), ()))
        skill = root.skills.get(str(path))
        return skill is not None and _unchanged(skill)

    def directory(self, name: str) -> Optional[Path]:
        """The skill directory ``skill_manage`` finds for a bare *name*: the first directory of that name, else
        the only skill that declares it. None when the table cannot tell."""
        hits = [skill for root in self._roots.values() for skill in root.names.get(name, ())]
        named = [skill for skill in hits if skill.path.parent.name == name][:1]
        if not named and len({os.path.realpath(skill.path) for skill in hits}) == 1:
            named = hits[:1]
        return named[0].path.parent if named and _unchanged(named[0]) else None


def _unchanged(skill: _Skill) -> bool:
    from tools.skills_tool import _declared_skill_name  # health: allow PLC0415 -- skills_tool imports this module
    try:
        if file_signature(os.stat(skill.path)) != skill.signature:
            return False
    except OSError:
        return False
    # Reads the file again only when it was written too recently for its times to prove anything.
    return _declared_skill_name(skill.path) == skill.declared


def table_for(name: str, folders: Sequence[Path]) -> Optional[NameTable]:
    """The table over *folders* if it may be asked for *name*, else None (the background pass then builds a
    missing one). A name with glob, drive, backslash or hidden-file syntax means something else to the walk."""
    if any(ch in name for ch in "*?[\\:\0") or any(not part or part.startswith(".") for part in name.split("/")):
        return None
    if not enabled():
        return None
    folders = tuple(folders)
    return skills_refresh.read((skills_refresh.NAMES, tuple(map(str, folders))),
                               lambda: NameTable(folders) if enabled() else None)
