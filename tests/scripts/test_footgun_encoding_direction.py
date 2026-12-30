"""Encoding-direction diagnostics through the real file scanner, not a cloned loop."""
import importlib.util
from pathlib import Path
import sys

import pytest

READ = "read with encoding='utf-8' (BOM-intolerant — use 'utf-8-sig')"
WRITE = "write with encoding='utf-8-sig' (emits a BOM)"


@pytest.fixture(scope="module")
def linter():
    path = Path(__file__).resolve().parents[2] / "scripts/check-windows-footguns.py"
    spec = importlib.util.spec_from_file_location("encoding_footguns", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("source,expected", [
    ('data = path.read_text(encoding="utf-8")', [(1, READ)]),
    ("with open(path, 'r', encoding='utf-8') as f:", [(1, READ)]),
    ("with open(path, encoding='utf-8') as f:", [(1, READ)]),
    ("f = os.fdopen(fd, 'r', encoding='utf-8')", [(1, READ)]),
    ('data = path.read_text(encoding="utf_8")', [(1, READ)]),
    ("with open(path, mode='r', encoding='utf-8') as f:", [(1, READ)]),
    ('path.read_text(encoding="utf-8-sig")', []),
    ('Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")', []),
    ("with open('/sys/fs/cgroup/cgroup.procs', encoding='utf-8') as f:", []),
    ('Path(proc_root, "stat").read_text(encoding="utf-8")  # /proc/ in prose only', [(1, READ)]),
    ('path.write_text(data, encoding="utf-8")', []),
    ("open(path, 'w', encoding='utf-8')", []),
    ("open(path, 'a', encoding='utf-8')", []),
    ("open(path, 'r+', encoding='utf-8')", []),
    ("subprocess.run(cmd, text=True, encoding='utf-8')", []),
    ("path.read_text(encoding='utf-8')  # windows-footgun: ok — owned file", []),
    ("# use path.read_text(encoding='utf-8') here", []),
    ('path.write_text(data, encoding="utf-8-sig")', [(1, WRITE)]),
    ("open(path, 'w', encoding='utf-8-sig')", [(1, WRITE)]),
    ("open(path, 'a', encoding='utf-8-sig')", [(1, WRITE)]),
    ("os.fdopen(fd, 'w', encoding='utf-8-sig')", [(1, WRITE)]),
    ('path.open("a", encoding="utf-8-sig")', [(1, WRITE)]),
    ('path.open("a+", encoding="utf-8-sig")', [(1, WRITE)]),
    ('path.open("r+", encoding="utf-8-sig")', [(1, WRITE)]),
    ('path.write_text(data, encoding="utf_8_sig")', [(1, WRITE)]),
    ("open(path, 'r', encoding='utf-8-sig')", []),
    ("open(path, encoding='utf-8-sig')", []),
    ("codec = 'utf-8-sig'", []),
    ('open(os.path.join(root, "install-stamp.json"), encoding="utf-8-sig")', []),
    ('path.open("r", encoding="utf-8-sig")', []),
    ('path.open("a", encoding="utf-8")', []),
    ('something.open(encoding="utf-8")', []),
    ("path.write_text(data, encoding='utf-8-sig')  # windows-footgun: ok — BOM required", []),
    ("open(p, 'x', encoding='utf-8-sig')", [(1, WRITE)]),
    ("enc = 'utf-8'", []),
    ("path.read_text(encoding='utf-8') # merely mentions windows-footgun", [(1, READ)]),
    ("path.read_text(encoding='utf-8') if hasattr(path, 'read_text') else ''", [(1, READ)]),
    ("path.read_text(encoding='utf-8') if sys.platform != 'win32' else ''", []),
    ('"""Example:\npath.read_text(encoding="utf-8")\n"""\npath.read_text(encoding="utf-8")', [(4, READ)]),
])
def test_encoding_diagnostics(linter, tmp_path, source, expected):
    path = tmp_path / "input.py"
    path.write_text(source + "\n", encoding="utf-8")
    rules = [rule for rule in linter.FOOTGUNS if rule.name in {READ, WRITE}]
    assert {rule.name for rule in rules} == {READ, WRITE}
    assert [(line, rule.name) for line, _, rule in linter.scan_file(path, rules)] == expected


OPEN = "open() without encoding= on text mode"
FDOPEN = "os.fdopen() without encoding= on text mode"


@pytest.mark.parametrize("source,expected", [
    # The three lines the push hook refused wrongly (8809de875983, 2205f7aa770e, 0ba20fc289eb).
    ('with open(os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666), "wb") as handle:', []),
    ('with os.fdopen(os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666), "wb") as handle:', []),
    ('with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as fh:', []),
    ('open(os.open(str(d / ")"), flags), "wb")', []),
    # The same shapes with a real fault in the outer call are still flagged.
    ('open(os.open(p, flags, 0o600), "w")', [OPEN]),
    ('os.fdopen(os.open(p, flags, 0o600), "w")', [FDOPEN]),
    ("os.fdopen(os.open(p, flags))", [FDOPEN]),
    ('os.fdopen(os.open(p, flags), "r", encoding="utf-8")', [READ]),
    ('os.fdopen(os.open(p, flags), encoding="utf-8")', [READ]),
    ('os.fdopen(os.open(p, flags), "w", encoding="utf-8-sig")', [WRITE]),
])
def test_nested_os_open_is_judged_by_the_outer_call(linter, tmp_path, source, expected):
    path = tmp_path / "input.py"
    path.write_text(source + "\n", encoding="utf-8")
    assert [rule.name for _, _, rule in linter.scan_file(path, linter.FOOTGUNS)] == expected


@pytest.mark.parametrize("source,expected", [
    # Judged by the outer call: these were flagged for the nested call's comma or bracket.
    ('open(os.path.join(a, b), "wb")', []),
    ('open(str(p), "a", encoding="utf-8")', []),
    ('open(self.home / f"turn-{digest(name)[:24]}.lock", "ab")', []),
    ('open(out / (tag + "-serve.log"), "w", encoding="utf-8")', []),
    ('os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8", buffering=1)', []),
    # A fault in the outer call shows, also where the nested call hid it.
    ('open(lock_file(), "a+", encoding="utf-8-sig")', [WRITE]),
    ('open(os.path.join(d, "x.log"), "a", encoding="utf-8-sig")', [WRITE]),
    ('json.load(open(os.path.join(a, "b.json")))', [OPEN]),
    ('open(os.path.join(a, "w"), encoding="utf-8")', [READ]),
    ('open(os.path.join(a, b), encoding="utf-8-sig")', []),
    # The nested call is judged too, and its encoding= does not count for the outer call.
    ('open(json.load(open(p))["out"], "wb")', [OPEN]),
    ('open(Path(p).read_text(encoding="utf-8"), "wb")', [READ]),
    ('open(target(p, encoding="utf-8-sig"), "w")', [OPEN]),
    # Kernel pseudo-files stay exempt; a quoted fragment hides no real open.
    ('open(Path("/proc/1/stat"), encoding="utf-8")', []),
    ('log("open("); open(str(p), "w")', [OPEN]),
])
def test_nested_call_is_judged_by_the_outer_call(linter, tmp_path, source, expected):
    path = tmp_path / "input.py"
    path.write_text(source + "\n", encoding="utf-8")
    assert [rule.name for _, _, rule in linter.scan_file(path, linter.FOOTGUNS)] == expected
