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
    ("with open(path, 'r', encoding='utf-8') as f: pass", [(1, READ)]),
    ("with open(path, encoding='utf-8') as f: pass", [(1, READ)]),
    ("f = os.fdopen(fd, 'r', encoding='utf-8')", [(1, READ)]),
    ('data = path.read_text(encoding="utf_8")', [(1, READ)]),
    ("with open(path, mode='r', encoding='utf-8') as f: pass", [(1, READ)]),
    ('path.read_text(encoding="utf-8-sig")', []),
    ('Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")', []),
    ("with open('/sys/fs/cgroup/cgroup.procs', encoding='utf-8') as f: pass", []),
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
BARE = "bare Path.read_text()/write_text() without encoding="


@pytest.mark.parametrize("source,expected", [
    # The three lines the push hook refused wrongly (8809de875983, 2205f7aa770e, 0ba20fc289eb).
    ('with open(os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666), "wb") as handle: pass', []),
    ('with os.fdopen(os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666), "wb") as handle: pass', []),
    ('with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as fh: pass', []),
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


@pytest.mark.parametrize("source,expected", [
    # A quoted `open(` inside a real call (Prism 8fc98fff223f).
    ('log("cannot open("); open(str(p), "wb")', []),
    ('open(names["open("], "wb")', []),
    ('open(names["open(x, "], "w")', [(1, OPEN)]),
    # Two calls on one line keep their own mode and encoding (Prism 51f51cc458d8).
    ('open(b, "a", encoding="utf-8").write(open(str(a), encoding="utf-8-sig").read())', []),
    ('open(a, "w", encoding="utf-8"); open(str(b), "a", encoding="utf-8-sig")', [(1, WRITE)]),
    ('open(str(a), "r", encoding="utf-8-sig"); open(b, "a", encoding="utf-8-sig")', [(1, WRITE)]),
    ('open(a, encoding="utf-8-sig"); open(b)', [(1, OPEN)]),
    ('dst.write_text(src.read_text(encoding="utf-8-sig"), encoding="utf-8")', []),
    ('dst.write_text(src.read_text(), encoding="utf-8")', [(1, BARE)]),
    # A call continued on the next line is read whole, and reported where it starts.
    ('open(os.path.join(a,\n    b), "wb")', []),
    ('open(\n    p,\n    "w",\n    encoding="utf-8",\n)', []),
    ('open(os.path.join(a,\n    b), "w")', [(1, OPEN)]),
    ('x = 1\nopen(p,\n     "a", encoding="utf-8-sig")', [(2, WRITE)]),
    ('(root\n / "a").read_text(\n    encoding="utf-8")', [(2, READ)]),
    # Mode and encoding by keyword, by position, by condition, or out of sight.
    ('open(p, mode="rb")', []),
    ('open(p, "w", -1, "utf-8")', []),
    ('open(p, "r", -1, "utf-8")', [(1, READ)]),
    ('open(p, "wb" if raw else "w")', [(1, OPEN)]),
    ('open(p, "w", **opts)', []),
    ('open(p, mode, encoding="utf-8")', []),
    ('archive.open("member.txt", encoding="utf-8")', []),
    # The marker counts on every line of its own call, and only there.
    ('open(\n    p,\n    "w",  # windows-footgun: ok\n)', []),
    ('open(p, "w")\nopen(q, "w")  # windows-footgun: ok', [(1, OPEN)]),
    # A script in a string runs with the same default; prose and docstrings hold no call.
    ("run([sys.executable, '-c', f\"import json; json.dump({{}}, open({str(p)!r}, 'w'))\"])", [(1, OPEN)]),
    ("write('import sys\\nwith open(%r, \"a\") as f: pass\\n' % log)", [(1, OPEN)]),
    ("S = \"\"\"\nimport sys\nopen(a, 'rb')\nopen(b)\n\"\"\"", [(4, OPEN)]),
    ("S = \"\"\"\nopen(b)  # windows-footgun: ok\n\"\"\"", []),
    ("run(f\"{py} -c \\\"import json; json.load(open(r'{p}'))\\\"\")", [(1, OPEN)]),
    ("run(f\"{py} -c \\\"import json; json.load(open(r'{p}', 'rb'))\\\"\")", []),
    ("log(f'3 processes hold the DB open (the host gateway (PID {pid}) and others)')", []),
    ("def f():\n    'open(p)'", []),
    # Python inside a shell command is a script of its own, whatever it calls (Prism 33efc0da2298, 8c0843e88344).
    ("s = \"python - <<'PY'\\nfrom pathlib import Path\\nPath('a').read_text()\\nPY\"", [(1, BARE)]),
    ('s = """\npython - <<PY\nimport sys\nopen(a, "rb")\nopen(b)\nPY\necho done\n"""', [(5, OPEN)]),
    ("s = \"python3 -c \\\"print('open(p)'); Path('out').write_text('x', encoding='utf-8-sig')\\\"\"", [(1, WRITE)]),
    ("s = \"python3 -c \\\"print('open(p)')\\\"\"", []),
    ("s = \"bash -c 'python3 -c \\\"open(p)\\\"'\"", [(1, OPEN)]),
    # A receiver spelled as a Path opens for reading by default; any other stays unknown (Prism 7c6901372569).
    ('Path("a").open(encoding="utf-8")', [(1, READ)]),
    ('(pathlib.Path.home() / "a").parent.joinpath("b").open(encoding="utf-8")', [(1, READ)]),
    ('Path("a").open("w", encoding="utf-8")', []),
    ('Path("a").open(encoding="utf-8-sig")', []),
    # A marker on a flagged inner call is not the outer call's (Prism f9436018147e).
    ('dst.write_text(\n    src.read_text(),  # windows-footgun: ok\n    encoding="utf-8-sig",\n)', [(1, WRITE)]),
    ('dst.write_text(\n    str(src),  # windows-footgun: ok\n    encoding="utf-8-sig",\n)', []),
    ('dst.write_text(src.read_text(), encoding="utf-8-sig")  # windows-footgun: ok', []),
    # Each call of a script is on the line of the literal that spells it (Prism ef5727dbbf10).
    ("s = ('open(\"a\")\\n'  # windows-footgun: ok\n     'open(\"b\")\\n\\n'\n     'pass')", [(2, OPEN)]),
    ("s = ('import sys; '\n     'open(\"b\")\\n')", [(2, OPEN)]),
    ("s = ('open(\"a\"); '  # windows-footgun: ok\n     'open(\"b\")')", [(2, OPEN)]),
    ('log("Path.read_text()/write_text() without encoding= is refused")', []),
    # Only the file that is opened makes a pseudo-file read (Prism 829ef82b250d).
    ('open(p, encoding="utf-8", errors="strict" if Path("/proc/version").exists() else "replace")', [(1, READ)]),
    ('open(f"/proc/{pid}/stat", encoding="utf-8")', []),
    ('open(file="/sys/a", encoding="utf-8")', []),
    # Also when both calls cover the same lines (Prism 7e4add7dc4d6); a marker on the reported line covers that line.
    ('open(open(\n    "p", encoding="utf-8",  # windows-footgun: ok\n).name)', [(1, OPEN)]),
    ('dst.write_text(src.read_text(),  # windows-footgun: ok\n    encoding="utf-8-sig")', []),
    # An escaped line break right before the name hides no call (Prism c02ae8167088).
    ("run([sys.executable, '-c', \"pass\\nopen('c', 'w', encoding='utf-8-sig')\"])", [(1, WRITE)]),
    ("run([sys.executable, '-c', \"pass\\x0aopen('c', 'w', encoding='utf-8-sig')\"])", [(1, WRITE)]),
    ("s = ('import sys'\n     '\\nopen(\"b\")')", [(2, OPEN)]),
    # Python ends a line on a carriage return too (Prism 3bcbdc65c418).
    ("s = \"open('a')\\ropen('b')\"", [(1, OPEN)]),
])
def test_calls_are_read_from_the_syntax_tree(linter, tmp_path, source, expected):
    path = tmp_path / "input.py"
    path.write_text(source + "\n", encoding="utf-8")
    assert [(line, rule.name) for line, _, rule in linter.scan_file(path, linter.FOOTGUNS)] == expected


def test_file_that_does_not_parse_is_read_by_line_and_named(linter, tmp_path, monkeypatch):
    (tmp_path / "broken.py").write_text('open(p, "w")\nopen(os.path.join(a, b), "wb")\ndef f(:\n', encoding="utf-8")
    (tmp_path / "whole.py").write_text('open(p, "wb")\n', encoding="utf-8")
    monkeypatch.setattr(linter, "REPO_ROOT", tmp_path)
    code, output = linter._scan_and_format([tmp_path], root=tmp_path)
    assert code == 1
    assert "broken.py:1: [" + OPEN + "]" in output and "broken.py:2" not in output
    assert "broken.py: does not parse" in output and "read line by line" in output
    assert "whole.py" not in output
