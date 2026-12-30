#!/usr/bin/env python3
"""Refuse a caller of ``describe_holder_pid`` that has no reasoned row here (t_0c132a23).

It quotes another process's command line, and an argument can be a password no redaction pattern knows. Its text
reached chat replies (a turn stopped by a locked state.db, ``/update``) and the dashboard. Text that can leave the
operator's terminal names the process with ``sqlite_support.name_holder_pid``: PID and program, no arguments.

A caller whose text only a terminal shows gets a row in ``ALLOWED`` that says so. Any use of the name counts (a call,
a reference, an aliased import, the name as a string), and a row whose function no longer uses it fails too.
``tests/`` is not scanned.

Usage: python3 scripts/check_holder_pid_callers.py [paths...]
"""
from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NAME = "describe_holder_pid"
SELF = "scripts/check_holder_pid_callers.py"
# (file, function) -> where its text goes, and why nothing but a terminal shows it
ALLOWED = {
    ("persistence/sqlite/admin/_doctor.py", "DoctorAdmin.set_journal_mode"):
        "terminal: only `hermes sessions set-journal-mode` calls it and prints the refusal; Hermes Console lacks it",
}


def _uses(node: ast.AST) -> bool:
    if isinstance(node, ast.alias):  # a plain import is no use: the call that follows is
        return node.name == NAME and node.asname not in (None, NAME)
    return (isinstance(node, ast.Name) and node.id == NAME or isinstance(node, ast.Attribute) and node.attr == NAME
            or isinstance(node, ast.Constant) and node.value == NAME)


def scan_source(src: str) -> list[tuple[int, str]]:
    """``(line, enclosing function)`` of every use of the name."""
    if NAME not in src:
        return []
    found: list[tuple[int, str]] = []

    def walk(node: ast.AST, inside: tuple[str, ...]) -> None:
        for child in ast.iter_child_nodes(node):
            if _uses(child):
                found.append((getattr(child, "lineno", 0), ".".join(inside) or "<module>"))
            named = isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            walk(child, (*inside, child.name) if named else inside)

    walk(ast.parse(src), ())
    return found


def findings(sources: dict[str, str], allowed: dict[tuple[str, str], str], *, whole: bool) -> list[str]:
    out, used = [], set()
    for rel, src in sources.items():
        for line, function in scan_source(src):
            used.add((rel, function))
            if not allowed.get((rel, function), "").strip():
                out.append(f"{rel}:{line}: {function} uses {NAME}, which quotes a command line that can hold a password:"
                           f" use sqlite_support.name_holder_pid, or add a row with the reason to ALLOWED in {SELF}")
    if whole:
        out += [f"{SELF}: ALLOWED names {rel} {function}, which does not use {NAME}: delete the row"
                for rel, function in sorted(set(allowed) - used)]
    return out


def main(argv: list[str]) -> int:
    listed = argv or subprocess.run(["git", "-C", str(ROOT), "ls-files", "*.py"], check=True, capture_output=True,
                                    text=True, encoding="utf-8", stdin=subprocess.DEVNULL).stdout.splitlines()
    sources = {}
    for name in listed:
        path = ROOT / name
        rel = path.resolve().relative_to(ROOT).as_posix() if argv else name
        if path.is_file() and not rel.startswith("tests/") and rel != SELF:
            sources[rel] = path.read_text(encoding="utf-8-sig")
    problems = findings(sources, ALLOWED, whole=not argv)
    for problem in problems:
        print(problem)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
