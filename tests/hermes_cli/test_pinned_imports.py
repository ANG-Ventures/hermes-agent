"""``hermes_cli.pinned_imports`` on a small checkout that moves on under a live process (t_d0245a39)."""
from __future__ import annotations

import subprocess
import sys

import pytest

_X = {
    "pkg/__init__.py": "",
    "pkg/base.py": "OLD_NAME = 'X'\n",
    "pkg/same.py": "WHERE = 'same'\n",
    "pkg/lazy.py": "from pkg.base import OLD_NAME\ndef source_of_me():\n    return 'X'\n",
    "pkg/moved.py": "WHERE = 'X'\n",
    "pkg/plain/inner.py": "WHERE = 'X'\n",
    "single.py": "WHERE = 'X'\n",
}
_Y = {
    "pkg/base.py": "NEW_NAME = 'Y'\n",
    "pkg/lazy.py": "from pkg.base import NEW_NAME\n\n\n\ndef other():\n    return 'Y'\n",
    "single.py": "def half written by the dep",
}
_PROCESS = """
import inspect, json, subprocess, sys
from pathlib import Path
from hermes_cli import pinned_imports
root = Path(sys.argv[1])
sys.path.insert(0, str(root))
import pkg.base                                 # held from X, as agent.file_safety was
head = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], check=True, capture_output=True, text=True)
pinned_imports.pin_imports(root, head.stdout.strip())
print("ready", flush=True)
sys.stdin.readline()
asked, git = [], pinned_imports._git
pinned_imports._git = lambda *a: asked.append(a) or git(*a)
import pkg.same
unchanged = len(asked)
import colorsys, pkg.lazy, pkg.moved, pkg.plain.inner, single
print(json.dumps({"values": [pkg.lazy.OLD_NAME, pkg.moved.WHERE, pkg.plain.inner.WHERE, single.WHERE, pkg.same.WHERE],
                  "source": inspect.getsource(pkg.lazy.source_of_me), "unchanged": unchanged,
                  "stdlib": "WHERE" in vars(colorsys)}))
"""


def _write(root, files):
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")


@pytest.mark.parametrize("committed", [True, False], ids=["deployed", "mid-deploy"])
def test_a_module_first_imported_after_a_deploy_is_the_one_the_process_started_with(tmp_path, committed):
    import json
    import shutil

    def git(*args):
        subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t.invalid", *args],
                       check=True, capture_output=True, timeout=60)

    _write(tmp_path, _X)
    git("init", "-q")
    git("add", "-Af")
    git("commit", "-qm", "X")
    proc = subprocess.Popen([sys.executable, "-c", _PROCESS, str(tmp_path)], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, text=True)
    assert proc.stdout.readline() == "ready\n"
    _write(tmp_path, _Y)
    (tmp_path / "pkg/moved.py").unlink()
    shutil.rmtree(tmp_path / "pkg/plain")
    if committed:
        git("add", "-A")
        git("commit", "-qm", "Y")
    out, _ = proc.communicate("go\n", timeout=60)
    assert json.loads(out) == {"values": ["X", "X", "X", "X", "same"], "unchanged": 0, "stdlib": False,
                               "source": "def source_of_me():\n    return 'X'\n"}
