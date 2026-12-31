"""scripts/check_census_tests.py: a census test that is red, renamed or never ran turns ``scripts/check`` red (t_67334ae3)."""

from __future__ import annotations

import ast
import sys

import pytest

from scripts import check_census_tests as census
from tests.scripts.prepush_walk import _hook
from tests.scripts.test_code_health_cli import _load_checker

_FINDINGS = "def test_a():\n    found = {0}\n    assert not found, f'unregistered: {{found}}'\n\n\ndef test_b():\n    assert {1}\n"


def _report(tmp_path, found, b=True, tests=("test_x.py::test_a", "test_x.py::test_b")):
    (tmp_path / "test_x.py").write_text(_FINDINGS.format(found, b), encoding="utf-8")
    return census.run_group(sys.executable, tests, tmp_path)


def test_every_row_names_a_test_that_exists():
    rows = [row for group in census.GROUPS for row in group]
    assert len(rows) == len(set(rows))
    for row in rows:
        path, name = row.split("::")
        tree = ast.parse((census.ROOT / path).read_text(encoding="utf-8-sig"))
        assert name in {node.name for node in tree.body if isinstance(node, ast.FunctionDef)}, row


def test_a_python_change_runs_the_census_and_a_docs_change_does_not():
    check = _load_checker()
    assert "census" in check._ci_steps_for(["hermes_cli/kanban_db.py"])
    assert "census" in check._ci_steps_for(["tests/hermes_cli/fixtures/kanban_callsite_map.json"])
    assert "census" not in check._ci_steps_for(["README.md"])


def test_green_prints_nothing_and_red_names_the_test_and_its_message(tmp_path):
    assert _report(tmp_path, []) == []
    lines = _report(tmp_path, ["one"])
    assert lines[0] == "test_x::test_a: red"
    assert "unregistered: ['one']" in lines[1] and lines[-1] == "test_a: one"
    assert all(line.startswith("note: ") for line in lines[1:-1])


def test_a_renamed_test_and_a_file_that_does_not_import_are_red(tmp_path):
    assert "with no failed test" in _report(tmp_path, [], tests=("test_x.py::test_gone",))[0]
    (tmp_path / "test_x.py").write_text("import no_such_module_here\n", encoding="utf-8")
    assert census.run_group(sys.executable, ("test_x.py::test_a",), tmp_path)


def test_the_push_hook_refuses_a_new_red_test_and_not_a_smaller_inherited_one(tmp_path):
    """The hook compares the red checks' lines with the merge-base's; tests/scripts/prepush_walk.py leaves census to this."""
    added = _hook().added
    base = {"census": _report(tmp_path, ["one", "two"])}
    assert added({"census": _report(tmp_path, ["two"])}, base) == []
    assert added({"census": _report(tmp_path, ["one", "two"], b=False)}, base) == ["census"]
    assert added(base, {}) == ["census"]


@pytest.mark.parametrize("check", [
    "assert not found, f'unregistered: {found}'",
    "assert not found, 'unregistered:\\n  ' + '\\n  '.join(found)",
    "assert {*found, *ok} == set(ok)",
    "assert found == []",
])
def test_the_push_hook_refuses_one_more_finding_in_a_test_main_has_red(tmp_path, check):
    def red(found, ok=("a.py:reg_1",)):
        (tmp_path / "test_x.py").write_text(f"def test_a():\n    found, ok = {found}, {ok}\n    {check}\n", encoding="utf-8")
        return {"census": census.run_group(sys.executable, ("test_x.py::test_a",), tmp_path)}

    added = _hook().added
    many = [f"mod_{i}.py:scratch_pin" for i in range(40)]  # more than pytest prints without -vv
    assert added(red([*many, "mod_z.py:scratch_pin"]), red(many)) == ["census"]
    assert added(red(many[1:]), red(many)) == []
    assert added(red(many, ok=("a.py:reg_1", "a.py:reg_2")), red(many)) == []  # a registered name is no finding


@pytest.mark.parametrize("check", [
    "assert not found, f'new connect: {sorted(found.items())}'",  # test_untracked_board_connect_lint.py
    "assert not found, 'new read:\\n  ' + '\\n  '.join(f'{a} {b} (x{n}, baseline x1)' for (a, b), n in found.items())",
    "rows = [{'callee': f'{a}.{b}', 'count': n} for (a, b), n in found.items()]\n"
    "    assert [{**row, 'count': 1} for row in rows] == rows",  # test_kanban_callsite_map.py
], ids=["pairs", "times", "map"])
def test_the_push_hook_refuses_one_more_call_at_a_site_main_has_red(tmp_path, check):
    def red(*counts):
        found = {(f"hermes_cli/mod_{i}.py", f"_open_{i}"): n for i, n in enumerate(counts)}
        (tmp_path / "test_x.py").write_text(f"def test_a():\n    found = {found}\n    {check}\n", encoding="utf-8")
        return {"census": census.run_group(sys.executable, ("test_x.py::test_a",), tmp_path)}

    added = _hook().added
    assert added(red(4, 3), red(3, 3)) == ["census"]
    assert added(red(2, 4), red(3, 3)) == ["census"]  # one site's fix does not pay for another's call
    assert added(red(3, 3), red(3, 3)) == added(red(2, 3), red(3, 3)) == []


def test_one_site_does_not_pay_for_another_that_ends_in_the_same_words(tmp_path):
    """test_no_sync_fs_walk_on_loop.py: ``read:.read_text`` stands before the count of every such site."""
    def red(*counts):
        lines = [f"a.py {site} -> read:.read_text (x{n}, baseline x1)" for site, n in zip(("watch", "send"), counts)]
        (tmp_path / "test_x.py").write_text(f"def test_a():\n    assert False, '\\n  '.join({['new read:', *lines]})\n", encoding="utf-8")
        return {"census": census.run_group(sys.executable, ("test_x.py::test_a",), tmp_path)}

    added = _hook().added
    assert added(red(4, 5), red(5, 4)) == ["census"]
    assert added(red(5, 4), red(5, 4)) == added(red(4, 4), red(5, 4)) == []


def test_a_count_is_judged_by_how_far_it_is_from_its_baseline(tmp_path):
    """Prism 8247226c9a42: test_no_sync_fs_walk_on_loop.py is red for a baseline that is too high as well."""
    def red(n):
        (tmp_path / "test_x.py").write_text(
            f"def test_a():\n    assert False, 'read:\\n  a.py f -> read:.read_text (x{n}, baseline x3)'\n", encoding="utf-8")
        return {"census": census.run_group(sys.executable, ("test_x.py::test_a",), tmp_path)}

    added = _hook().added
    assert added(red(2), red(1)) == added(red(4), red(5)) == []
    assert added(red(1), red(2)) == added(red(0), red(1)) == added(red(5), red(4)) == ["census"]
    assert added(red(4), red(2)) == ["census"]  # as far off, on the other side


@pytest.mark.parametrize("stored, inherited, pushed, fixed", [
    ((3, 1), (2, 1), (2, 2), (3, 1)),  # a call fewer in one function does not pay for one more in another
    ((1, 0), (0, 0), (0, 1), (1, 0)),  # nor a row gone for a new row
])
def test_one_function_does_not_pay_for_another_that_calls_the_same(tmp_path, stored, inherited, pushed, fixed):
    """test_kanban_callsite_map.py: the same callee stands under many functions of the map."""
    def map_of(edit, diagnostics):
        rows = {name: [{"kind": "store", "callee": "kanban_db.get_task", "count": n}] if n else []
                for name, n in (("_cmd_diagnostics", diagnostics), ("_cmd_edit", edit))}
        return {"surfaces": {"kanban.py": {"by_function": rows}}, "handlers": {"edit": "kanban._cmd_edit"}}

    def red(live):
        (tmp_path / "test_x.py").write_text(
            f"def test_a():\n    stored = {map_of(*stored)}\n    assert stored == {map_of(*live)}, 'stale map'\n", encoding="utf-8")
        return {"census": census.run_group(sys.executable, ("test_x.py::test_a",), tmp_path)}

    added = _hook().added
    assert added(red(pushed), red(inherited)) == ["census"]
    assert added(red(inherited), red(inherited)) == added(red(fixed), red(inherited)) == added(red(inherited), red(pushed)) == []


def test_one_call_is_only_the_name_and_a_huge_number_is_cut():
    assert census._names("new: [(('a.py', 'f'), 1)]") == ["a.py", "f"]
    assert len(census._names("new: [(('a.py', 'f'), 1700000000)]")) == census._MAX_CALLS + 1


def test_a_line_number_is_not_a_count(tmp_path):
    def red(line):
        return {"census": _report(tmp_path, [f"a.py::f::set (line {line})", f"b.py:{line}"])}
    assert _hook().added(red(40), red(12)) == []


def test_no_interpreter_with_pytest_is_red_and_says_so(monkeypatch, capsys):
    monkeypatch.setattr(census, "test_python", lambda: None)
    assert census.main() == 1
    assert "did not run" in capsys.readouterr().out


@pytest.mark.platforms("posix")
def test_an_interpreter_without_what_the_conftest_imports_is_passed_over(tmp_path, monkeypatch):
    """A pool host's /usr/bin/python3 had pytest and PyYAML but no ruamel.yaml: every group was red (t_1b2bfb06)."""
    bare = tmp_path / "python"
    bare.write_text(f"#!{sys.executable}\nimport sys\nsys.modules['ruamel'] = None\nexec(sys.argv[2])\n", encoding="utf-8")
    bare.chmod(0o755)
    monkeypatch.delenv("__HERMES_TEST_PYTHON", raising=False)
    monkeypatch.setenv("HERMES_PYTHON", str(bare))
    assert census.test_python() == sys.executable


@pytest.mark.parametrize("name", ["GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "PYTEST_ADDOPTS", "HERMES_HOME"])
def test_the_tests_do_not_inherit_the_callers_git_pytest_or_home_settings(tmp_path, monkeypatch, name):
    monkeypatch.setenv(name, "--no-such-option")
    (tmp_path / "test_x.py").write_text(f"import os\n\n\ndef test_a():\n    assert {name!r} not in os.environ\n", encoding="utf-8")
    assert census.run_group(sys.executable, ("test_x.py::test_a",), tmp_path) == []
