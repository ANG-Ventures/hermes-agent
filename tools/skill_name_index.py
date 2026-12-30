"""Skill name -> file table, so a lookup by name checks a few files instead of walking every skill folder.

``skill_view`` used to walk all of ~2,100 skill folders for each lookup (about 10,000 file calls, 20 s in a
busy gateway). The background refresh (``agent.skills_refresh``) walks them anyway; the table here is one more
answer of that pass and costs it no second walk. A lookup trusts the table only for a name it holds, and only
while every file it names still has the size, times and declared name the pass saw. Anything else (no table
yet, unknown name, changed or missing file, a name some loose ``<name>.md`` shares, unusual name) is answered by
the full walk, as without a table.

The one thing a lookup cannot see is a second skill of the same name that another process added since the
last pass: the "share this name" refusal then comes one refresh later. ``skill_manage`` never writes on the
table's word (``tools.skill_manager_tool._find_skill``). A flat ``<name>.md`` inside an excluded folder
(``.archive``, ``.git`` ...) is not in the table, so it does not compete with a real skill of that name.

The names a failed lookup lists come from the table too, so they may be one refresh old.

``skills.name_index: false`` turns the table off for a profile; so does ``skills.background_refresh: false``,
because nothing would keep it current.
"""
from __future__ import annotations

import os
import unicodedata
from pathlib import Path
from typing import Any, Iterable, NamedTuple, Optional, Sequence

from agent import skill_folders, skills_refresh
from agent.skill_utils import _is_dir_redirect, _skills_cfg_get
from utils.files import file_signature


class _Skill(NamedTuple):
    path: Path
    signature: tuple
    declared: Any


class _Root(NamedTuple):
    skills: dict[str, _Skill]  # by path, in the walk's order
    names: dict[str, list[_Skill]]  # by directory name and by declared name
    markdown: set[str]  # folded file names of the loose Markdown: a name among them may be a legacy flat skill


def enabled() -> bool:
    """False when the active profile's config.yaml switches the table, or the refresh that fills it, off."""
    return _skills_cfg_get("name_index") is not False and skills_refresh.enabled()


def _fold(text: str) -> str:
    """Equal for two spellings any supported filesystem may treat as one file; the filesystem then decides."""
    return unicodedata.normalize("NFC", text).casefold()


@skill_folders.once_per_pass
def _read_root(folder: Path) -> _Root:
    from agent.prompt_builder import _build_skills_manifest  # health: allow PLC0415 -- heavy import, needed only here
    from tools.skills_tool import _declared_skill_name  # health: allow PLC0415 -- skills_tool imports this module
    manifest = _build_skills_manifest(folder)
    found = _Root({}, {}, {_fold(os.path.basename(path)) for path in manifest.markdown})
    files = {os.path.join(folder, rel): tuple(version[:4]) for rel, version in manifest.items()
             if os.path.basename(rel) == "SKILL.md"}
    for path in sorted(files):
        skill_md = Path(path)
        skill = _Skill(skill_md, files[path], _declared_skill_name(skill_md, unchanged=files[path]))
        found.skills[path] = skill
        names = {skill_md.parent.name, skill.declared if isinstance(skill.declared, str) else skill_md.parent.name}
        for name in names:
            found.names.setdefault(name, []).append(skill)
    return found


def _through_link(path: Path, folder: str) -> bool:
    """A directory between *folder* and *path* is a symlink or junction."""
    return any(_is_dir_redirect(str(parent)) for parent in path.parents if len(str(parent)) > len(folder))


class NameTable:
    """The names under one ordered list of skill folders, as one pass saw them."""

    def __init__(self, folders: Iterable[Path]) -> None:
        self._roots = {str(folder): _read_root(folder) for folder in folders}

    def matches(self, folder: Path, name: str) -> tuple[list[Path], list[Path]]:
        """What the full walk of *folder* yields for *name*: SKILL.md files, and no legacy flat ``<name>.md``
        (:meth:`confirms` leaves a name that has one to that walk)."""
        return [skill.path for skill in self._roots[str(folder)].names.get(name, ())], []

    def confirms(self, name: str, candidates: Sequence[tuple[Optional[Path], Path]]) -> bool:
        """True when the table answers for *name* with these candidates: there is one, and each is a file it
        holds, unchanged. Several views of a linked directory are left to the full walk, which prunes them, and
        so is a name that a loose Markdown file shares."""
        flat = _fold(f"{name.rsplit('/', 1)[-1]}.md")
        if any(flat in root.markdown for root in self._roots.values()):
            return False
        hits = [(skill.path, folder) for folder, root in self._roots.items() for skill in root.names.get(name, ())]
        if not candidates or (len(hits) > 1 and any(_through_link(path, folder) for path, folder in hits)):
            return False
        held = [[root.skills[str(path)] for root in self._roots.values() if str(path) in root.skills]
                for _, path in candidates]
        return all(any(map(_unchanged, skills)) for skills in held)

    def directory(self, name: str) -> Optional[Path]:
        """The skill directory ``skill_manage`` finds for a bare *name*: the first directory of that name, else
        the only skill that declares it. None when the table cannot tell."""
        hits = [skill for root in self._roots.values() for skill in root.names.get(name, ())]
        named = [skill for skill in hits if skill.path.parent.name == name][:1]
        if not named and len({os.path.realpath(skill.path) for skill in hits}) == 1:
            named = hits[:1]
        return named[0].path.parent if named and _unchanged(named[0]) else None

    def skills(self, folder: Path) -> Optional[list[tuple[Path, Any]]]:
        """``(SKILL.md, declared name)`` of every skill under *folder*, in the walk's order. None when one file is
        there twice: that may be a link loop, which only the catalog's own walk prunes."""
        found = self._roots[str(folder)].skills.values()
        if len({skill.signature for skill in found}) < len(found):
            return None
        return [(skill.path, skill.declared) for skill in found]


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
    """:func:`table_over` *folders* if it may be asked for *name*, else None. A name with glob, drive, backslash
    or hidden-file syntax means something else to the walk."""
    if any(ch in name for ch in "*?[\\:\0") or any(not part or part.startswith(".") for part in name.split("/")):
        return None
    return table_over(folders)


def table_over(folders: Sequence[Path]) -> Optional[NameTable]:
    """The table over *folders*; None while there is none (the background pass then builds it) or it is off."""
    if not enabled():
        return None
    folders = tuple(folders)
    return skills_refresh.read((skills_refresh.NAMES, tuple(map(str, folders))),
                               lambda: NameTable(folders) if enabled() else None)
