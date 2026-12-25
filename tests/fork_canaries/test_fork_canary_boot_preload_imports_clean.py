"""Fork canary: every first-party module the boot preload lists imports (failed=0), as on Python 3.11.

2026-12-23 (t_2f060952): both gateways on the parity tree logged ``import of tui_gateway.slash_worker failed:
NameError: name 'HermesCLI' is not defined``. A bare annotation named a ``TYPE_CHECKING`` import. The fleet runs
Python 3.11, which evaluates annotations when the ``def`` runs; CI runs 3.14, which does not, so CI was green.

The probe imports the tree in a fresh interpreter. From 3.14 on it also evaluates each annotation right before its
``def``, where 3.11 does. An absent optional extra is a skip, not a failure. Only a module with a deferred annotation
is parsed and rewritten; the others load from ordinary bytecode, because compiling the whole tree again took most of
the 60 s limit.

RED: unquote ``cli: "HermesCLI"`` in ``tui_gateway/slash_worker.py::_run_for_surface``.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

_PROBE = r'''
import __future__
import ast, gc, json, os, sys, threading
from importlib.machinery import SourceFileLoader

gc.disable()  # a short-lived import run: collections only rescan the growing module graph
root = sys.argv[1]


def first_party(path):
    return path.startswith(root) and f"{os.sep}site-packages{os.sep}" not in path


def evaluated(body, in_function=False):
    """``body`` with the annotations of each def and class/module variable as expressions where 3.11 evaluates them."""
    out = []
    for node in body:
        notes = []
        is_def = isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        if is_def:
            a = node.args
            args = [*a.posonlyargs, *a.args, *a.kwonlyargs, *filter(None, (a.vararg, a.kwarg))]
            notes = [x.annotation for x in args if x.annotation] + ([node.returns] if node.returns else [])
        inside = is_def or (in_function and not isinstance(node, ast.ClassDef))
        for field in ("body", "orelse", "finalbody"):
            if getattr(node, field, None):
                setattr(node, field, evaluated(getattr(node, field), inside))
        for part in (*getattr(node, "handlers", ()), *getattr(node, "cases", ())):
            part.body = evaluated(part.body, inside)
        out += [ast.copy_location(ast.Expr(n), n) for n in notes] + [node]
        if isinstance(node, ast.AnnAssign) and not in_function:
            out.append(ast.copy_location(ast.Expr(node.annotation), node))
    return out


def annotated(code):
    """Whether 3.14 deferred an annotation anywhere in ``code``."""
    return code.co_name == "__annotate__" or any(annotated(c) for c in code.co_consts if hasattr(c, "co_consts"))


def get_code(self, fullname, _real=SourceFileLoader.get_code):
    code, path = _real(self, fullname), self.get_filename(fullname)
    # Under the __future__ import 3.11 does not evaluate annotations either.
    if not first_party(path) or code.co_flags & __future__.annotations.compiler_flag or not annotated(code):
        return code
    tree = ast.parse(self.get_data(path), path)
    tree.body = evaluated(tree.body)
    return compile(tree, path, "exec", dont_inherit=True)  # never written to a bytecode cache


if sys.version_info >= (3, 14):
    SourceFileLoader.get_code = get_code
sys.path.insert(0, root)
from gateway import boot_preload

out = {}
# Off the main thread, like the gateway: tui_gateway.entry installs signal handlers on it.
worker = threading.Thread(target=lambda: out.update(boot_preload.preload_first_party_modules()))
worker.start()
worker.join()
print(json.dumps(out), file=sys.__stdout__)
'''


def test_every_preloaded_module_imports_with_annotations_evaluated(tmp_path):
    home = tmp_path / ".hermes"
    home.mkdir()
    proc = subprocess.run(
        [sys.executable, "-c", _PROBE, str(REPO_ROOT) + os.sep],
        capture_output=True, text=True, timeout=300, cwd=tmp_path, check=False,
        env={**os.environ, "HOME": str(tmp_path), "HERMES_HOME": str(home)})
    assert proc.returncode == 0, proc.stderr[-3000:]
    result = json.loads(proc.stdout.strip().splitlines()[-1])
    assert result["modules"] > 1000, "the preload walked almost nothing"
    assert (result["failed"], result["errors"]) == (0, {}), proc.stderr[-3000:]
