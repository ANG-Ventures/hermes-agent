#!/usr/bin/env python3
"""Fail when the blocking steps of lint.yml and router-core-lints.yml and the checks ``scripts/check`` runs differ.

CI does not hold a merge on the fork, so the catch is the push hook, which runs ``scripts/check --blocking``
(``scripts/prepush-lints.py``). From 2026-12-26 to 12-29 nine guards had a lint.yml step and no row there: ten pull
requests put their findings on main, five of them after a local run could have been green (t_ea44d752). On 12-29 two more
did, with findings of router-core-lints.yml, which this file did not read (t_874710fd).

For each step of the one job of each of them, a step without ``continue-on-error: true`` is a step of
its ``WORKFLOWS`` row below, with the reason it judges nothing (a stale row is red too), or every command it runs is one of:

* shell plumbing (``_PLUMBING``: ``set``, ``if [ ... ]``, a ``git fetch`` of the base);
* ``just check --only a,b``: every name is a check of ``scripts/check``;
* ``python <guard>.py ...`` under scripts/ or .github/router-core/: ``_CI_ELSEWHERE`` has a row for that script, with
  ``selftest`` when the workflow runs it;
* ``ruff check``: the ``ruff`` check.

A command of any other shape is red, so a new one is never missed, alone in its step or beside one listed here. The other way round, a check that
``scripts/check --blocking`` runs and no blocking step does is red, unless ``ELSEWHERE`` names the file that runs it
and that file still names its script.

The workflows are read as text: the job's Python has no PyYAML. Usage: python scripts/ci/check_lint_parity.py
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ".github/workflows/lint.yml"
ROUTER_CORE = ".github/workflows/router-core-lints.yml"
# step name (or `uses:` when it has none) -> why it is not a guard
_LINT_YML = {
    "Checkout code": "setup",
    "./.github/actions/setup-pm": "setup",
    "Install pinned ruff": "setup",
    "Name each limit a PR adds with no written reason": "report only: it cannot fail the job",
    "Determine base ref and baseline cache key": "input of the advisory ruff/ty diff",
    "Check the checkout is clean": "judges what the job left behind, not the tree",
}
WORKFLOWS = {
    WORKFLOW: _LINT_YML,
    ROUTER_CORE: {
        "actions/checkout@": "setup",
        "./.github/actions/setup-pm": "setup",
        "acceptance on this tree": "judges the lints, on findings it plants in a copy of the tree",
    },
}
_REPO_GUARDS = ".github/workflows/repo-guards.yml"
# scripts/check name -> (where CI runs it instead, what that file calls it)
ELSEWHERE = {
    "boundary": ("tests/scripts/test_boundary_lint.py", "boundary_lint"),
    "census": ("tests/scripts/test_check_census_tests.py", "check_census_tests"),
    "agents-md": (_REPO_GUARDS, "run: python3 scripts/ci/check_agents_md_size.py"),
    "blob-size": (_REPO_GUARDS, "run: python3 scripts/ci/check_blob_size.py"),
    "case-collisions": (_REPO_GUARDS, "run: python3 scripts/check-case-collisions.py"),
    "dockerfile-downloads": (_REPO_GUARDS, "run: python3 scripts/ci/check_dockerfile_downloads.py"),
    "lazy-deps": (_REPO_GUARDS, "run: python3 scripts/ci/check_lazy_deps_imports.py"),
    "line-endings": (_REPO_GUARDS, "  python3 scripts/ci/check_line_endings.py"),
    "no-tmp": (_REPO_GUARDS, "  python3 scripts/check_no_tmp_literals.py"),
    "profile-archives": (_REPO_GUARDS, "run: python3 scripts/ci/check_profile_archive_boundary.py"),
    "shebangs": (_REPO_GUARDS, "run: python3 scripts/check_bash_shebangs.py"),
}

_STEP = re.compile(r"^      - (.*)$")
_KEY = re.compile(r"^        ([\w-]+):\s*(.*)$")
_ONLY = re.compile(r"--only\s+(.*)", re.S)
_SCRIPT = re.compile(r"(?:uv run [^$`]*?)?\bpython3?\s+((?:scripts|\.github/router-core)/[\w./-]+\.py)((?:\s[^$`]*|\s\"\$@\")?)")
_EXPRESSION = re.compile(r"\$\{\{.*?\}\}", re.S)
_KEYWORD = re.compile(r"(?:(?:if|then|elif|else|do|while|!)(?:\s+|$))+")
_PLUMBING = re.compile(r"(?:fi|done)$|(?:set|\[|echo|git cat-file|git fetch)\s(?:(?!\$\()[^`])*")
_NAME = re.compile(r"[a-z][a-z0-9-]*(?:,[a-z][a-z0-9-]*)*")


@dataclass
class Step:
    line: int
    fields: dict[str, str] = field(default_factory=dict)

    @property
    def name(self) -> str:
        return self.fields.get("name") or self.fields.get("uses", "").split(" #")[0]

    @property
    def advisory(self) -> bool:
        return self.fields.get("continue-on-error", "").split("#")[0].strip() == "true"


def steps(text: str) -> list[Step]:
    """The steps of the workflow's one job: each top-level key with its text, block scalars and comments joined."""
    found: list[Step] = []
    in_steps, key = False, ""
    for number, line in enumerate(text.splitlines(), 1):
        if re.match(r"^    steps:\s*$", line):
            in_steps = True
            continue
        if not in_steps or not line.strip() or line.lstrip().startswith("#"):
            continue
        if len(line) - len(line.lstrip()) < 6:
            in_steps = False
            continue
        start = _STEP.match(line)
        if start:
            found.append(Step(number))
            line = "        " + start.group(1)
        match = _KEY.match(line)
        if match:
            key = match.group(1)
            found[-1].fields[key] = match.group(2).strip()
        elif found:
            found[-1].fields[key] = found[-1].fields.get(key, "") + "\n" + line.strip()
    return found


def _names(run: str) -> set[str] | None:
    """The check names after ``--only``: a plain list, or every quoted list of a ``${{ }}`` expression."""
    match = _ONLY.search(run)
    if match is None:
        return None
    value = match.group(1)
    lists = re.findall(r"'([^']*)'", value) if value.startswith("${{") else value.split()[:1]
    return {name for text in lists if _NAME.fullmatch(text) for name in text.split(",")}


def _commands(run: str) -> list[str]:
    """The commands of a ``run:`` text, one string each, without the shell keywords in front of them."""
    kept: list[str] = []  # a ${{ }} expression holds && and || of its own

    def stash(match: re.Match[str]) -> str:
        kept.append(match.group(0))
        return f"\0{len(kept) - 1}\0"

    folded = re.match(r">[+-]?\s*\n", run)
    body = _EXPRESSION.sub(stash, re.sub(r"^[|>][+-]?\s*\n", "", run)).replace("\\\n", " ")
    if folded:
        body = body.replace("\n", " ")
    parts = (_KEYWORD.sub("", part.strip()) for part in re.split(r"\n|;|&&|\|\|?|(?<!>)&(?!\d)", body))
    return [re.sub(r"\0(\d+)\0", lambda m: kept[int(m.group(1))], part) for part in parts if part]


def _judge(path: str, text: str, check: ModuleType, root: Path) -> tuple[list[str], set[str]]:
    """(findings, names of scripts/check that a blocking step runs) of one workflow."""
    out: list[str] = []
    rows = {row.argv[0]: (name, row) for name, row in check._CI_ELSEWHERE.items()}
    ran: set[str] = set()
    runs: dict[str, tuple[str, set[bool]]] = {}  # script -> (first step, {with --selftest, without})
    unused = set(WORKFLOWS[path])
    blocking = 0
    for step in steps(text):
        exempt = next((name for name in WORKFLOWS[path] if step.name.startswith(name)), None)
        if exempt is not None:
            unused.discard(exempt)
            continue
        if step.advisory:
            continue
        blocking += 1
        where = f"{path}:{step.line}: step {step.name!r}"
        unread = []
        for command in _commands(step.fields.get("run", "")) or [step.name]:
            script = _SCRIPT.fullmatch(command)
            only = _names(command) if re.match(r"just check |python3? scripts/check ", command) else None
            if script:
                runs.setdefault(script.group(1), (where, set()))[1].add("--selftest" in script.group(2))
            elif only:
                ran |= only
                out += [f"{where} runs check {name!r}, which scripts/check does not have"
                        for name in sorted(only - set(check._CHECKS))]
            elif re.match(r"ruff check\b", command):
                ran.add("ruff")
            elif not _PLUMBING.fullmatch(command):
                unread.append(command)
        out += [f"{where} blocks and this lint cannot tell what {command!r} judges: run a guard that"
                " scripts/check has, or name the step in WORKFLOWS (scripts/ci/check_lint_parity.py) with the reason"
                for command in unread]
    for script, (where, modes) in sorted(runs.items()):
        if not (root / script).is_file():
            out.append(f"{where} runs {script}, which does not exist")
        if script not in rows:
            out.append(f"{where} runs {script}, which scripts/check does not: add a row to _CI_ELSEWHERE there")
            continue
        name, row = rows[script]
        if False in modes:  # a self-test judges the guard, not the tree
            ran.add(name)
        if (True in modes) != row.selftest:
            out.append(f"{where} {'runs' if True in modes else 'does not run'} {script} --selftest;"
                       f" set selftest={True in modes} on {name!r} in scripts/check")
    if not blocking:
        out.append(f"{path}: no blocking step found; this lint read nothing")
    out += [f"WORKFLOWS names step {name!r}, which {path} no longer has" for name in sorted(unused)]
    return out, ran


def findings(texts: dict[str, str], check: ModuleType, root: Path = ROOT) -> list[str]:
    """``texts``: {path of a workflow in ``WORKFLOWS``: its text}."""
    out: list[str] = []
    ran: set[str] = set()
    for path in WORKFLOWS:
        found, names = _judge(path, texts[path], check, root)
        out += found
        ran |= names
    for name in sorted(set(check._CHECKS) - check._ADVISORY_IN_CI - ran):
        place, call = ELSEWHERE.get(name, (" or ".join(WORKFLOWS), ""))
        if not call or call not in (root / place).read_text(encoding="utf-8-sig"):
            out.append(f"scripts/check runs {name!r} as a check CI blocks on, but no blocking step of {place} runs it")
    return out


def load_check(root: Path = ROOT) -> ModuleType:
    loader = importlib.machinery.SourceFileLoader("_hermes_scripts_check", str(root / "scripts/check"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[loader.name] = module  # its dataclasses look their module up
    loader.exec_module(module)
    return module


def main() -> int:
    found = findings({path: (ROOT / path).read_text(encoding="utf-8-sig") for path in WORKFLOWS}, load_check())
    for line in found:
        print(line)
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
