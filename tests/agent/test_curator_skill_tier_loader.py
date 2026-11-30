"""The fleet skill_tier library is loaded by file path; a dataclass in it must not break the load (t_c9a3fed9).

Live 2026-11-29/30: "Curator could not read the fleet skill_tier windows ('NoneType' object has no attribute
'__dict__'); automatic transitions skip". @dataclass resolves cls.__module__ through sys.modules, so a module
exec'd without being registered there first fails at class creation.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from agent import curator_shared as cs

_TIER_WITH_DATACLASS = '''\
from __future__ import annotations
from dataclasses import dataclass, field

DEFAULT_IDLE_DAYS = 60
DEFAULT_ARCHIVE_DAYS = 120


@dataclass
class Window:
    idle_days: float = DEFAULT_IDLE_DAYS
    names: list = field(default_factory=list)
'''


def _fleet(tmp_path: Path, body: str) -> Path:
    lib = tmp_path.joinpath(*cs.SKILL_TIER_LIB)
    lib.parent.mkdir(parents=True)
    lib.write_text(body, encoding="utf-8")
    return tmp_path


def test_ladder_days_reads_a_tier_library_that_declares_a_dataclass(tmp_path):
    assert cs.ladder_days(_fleet(tmp_path, _TIER_WITH_DATACLASS)) == (60.0, 120.0)


def test_a_tier_library_that_fails_to_exec_is_not_left_in_sys_modules(tmp_path):
    root = _fleet(tmp_path, "raise RuntimeError('broken tier lib')\n")
    sys.modules.pop("_fleet_skill_tier", None)
    with pytest.raises(RuntimeError):
        cs.ladder_days(root)
    assert "_fleet_skill_tier" not in sys.modules
