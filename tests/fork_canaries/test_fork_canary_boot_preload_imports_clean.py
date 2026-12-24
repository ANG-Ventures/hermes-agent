"""Fork canary: every first-party module the boot preload lists imports (failed=0), as on Python 3.11.

2026-12-23 (t_2f060952): both gateways on the parity tree logged ``import of tui_gateway.slash_worker failed:
NameError: name 'HermesCLI' is not defined``. A bare annotation named a ``TYPE_CHECKING`` import. The fleet runs
Python 3.11, which evaluates annotations when the ``def`` runs; CI runs 3.14, which does not, so CI was green.

The probe imports the tree in a fresh interpreter. From 3.14 on it also evaluates each annotation right before its
``def``, where 3.11 does. An absent optional extra is a skip, not a failure.

RED: unquote ``cli: "HermesCLI"`` in ``tui_gateway/slash_worker.py::_run_for_surface``.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

_PROBE = r'''
import ast, json, sys, threading
from importlib.machinery import SourceFileLoader

root, cache = sys.argv[1:3]
sys.pycache_prefix = cache  # no bytecode compiled without the rewrite


class Eager(ast.NodeTransformer):
    """Annotations of a def or a class/module variable as plain expressions at the place 3.11 evaluates them."""

    def _def(self, node):
        in_function, self.in_function = self.in_function, True
        self.generic_visit(node)
        self.in_function = in_function
        a = node.args
        args = [*a.posonlyargs, *a.args, *a.kwonlyargs, *filter(None, (a.vararg, a.kwarg))]
        notes = [x.annotation for x in args if x.annotation] + ([node.returns] if node.returns else [])
        return [ast.copy_location(ast.Expr(n), n) for n in notes] + [node]

    visit_FunctionDef = visit_AsyncFunctionDef = _def

    def visit_ClassDef(self, node):
        in_function, self.in_function = self.in_function, False
        self.generic_visit(node)
        self.in_function = in_function
        return node

    def visit_AnnAssign(self, node):
        return node if self.in_function else [node, ast.copy_location(ast.Expr(node.annotation), node)]


def source_to_code(self, data, path, *, _optimize=-1, _real=SourceFileLoader.source_to_code):
    if not str(path).startswith(root):
        return _real(self, data, path)
    tree = ast.parse(data, path)
    if any(isinstance(n, ast.ImportFrom) and n.module == "__future__"
           and any(x.name == "annotations" for x in n.names) for n in tree.body):
        return _real(self, data, path)
    rewrite = Eager()
    rewrite.in_function = False
    return compile(ast.fix_missing_locations(rewrite.visit(tree)), path, "exec", dont_inherit=True)


if sys.version_info >= (3, 14):
    SourceFileLoader.source_to_code = source_to_code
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
        [sys.executable, "-c", _PROBE, str(REPO_ROOT) + os.sep, str(tmp_path / "pycache")],
        capture_output=True, text=True, timeout=300, cwd=tmp_path, check=False,
        env={**os.environ, "HOME": str(tmp_path), "HERMES_HOME": str(home)})
    assert proc.returncode == 0, proc.stderr[-3000:]
    result = json.loads(proc.stdout.strip().splitlines()[-1])
    assert result["modules"] > 1000, "the preload walked almost nothing"
    assert (result["failed"], result["errors"]) == (0, {}), proc.stderr[-3000:]
