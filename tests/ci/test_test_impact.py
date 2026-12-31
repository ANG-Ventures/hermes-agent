"""Tests for scripts/ci/test_impact.py, the pull_request test-impact pre-filter.

The load-bearing property: a change to a SHARED module selects every test that
reaches it transitively, not just the test that imports it directly. Break the
reverse-closure walk and ``test_shared_module_selects_transitive_dependents``
goes red.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import run_tests_parallel as rtp
from scripts.ci import classify_changes

_REPO = Path(__file__).resolve().parents[2]
_PATH = _REPO / "scripts" / "ci" / "test_impact.py"
_spec = importlib.util.spec_from_file_location("test_impact", _PATH)
assert _spec is not None and _spec.loader is not None
ti = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ti)


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    # pkg.core <- pkg.mid <- pkg.leaf (module-scope imports), plus a lazy
    # function-level import that must NOT create an edge.
    _write(tmp_path, "pkg/__init__.py", "")
    _write(tmp_path, "pkg/core.py", "VALUE = 1\n")
    _write(tmp_path, "pkg/mid.py", "from pkg import core\n")
    _write(tmp_path, "pkg/leaf.py", "import pkg.mid\n")
    _write(tmp_path, "pkg/lazy.py", "def f():\n    import pkg.core\n")
    _write(tmp_path, "pkg/other.py", "X = 2\n")
    _write(tmp_path, "pkg/orphan.py", "Y = 3\n")
    _write(tmp_path, "scripts/tool.py", "Z = 4\n")
    _write(tmp_path, "tests/__init__.py", "")
    _write(tmp_path, "tests/test_core.py", "from pkg.core import VALUE\n")
    _write(tmp_path, "tests/test_leaf.py", "import pkg.leaf\n")
    _write(tmp_path, "tests/test_lazy.py", "from pkg import lazy\n")
    _write(tmp_path, "tests/test_other.py", "import pkg.other\n")
    _write(
        tmp_path,
        "tests/test_patch.py",
        "def test_x(monkeypatch):\n    monkeypatch.setattr('pkg.other.X', 3)\n",
    )
    _write(
        tmp_path,
        "tests/test_tool.py",
        "P = 'scripts/tool.py'\n",
    )
    _write(tmp_path, "tests/sub/conftest.py", "import pkg.other\n")
    _write(tmp_path, "tests/sub/test_in_sub.py", "def test_a():\n    pass\n")
    return tmp_path


def _select(repo: Path, *changed: str) -> list[str] | None:
    files, _reason = ti.select(list(changed), repo, {})
    return files


def test_shared_module_selects_transitive_dependents(repo: Path) -> None:
    selected = _select(repo, "pkg/core.py")
    assert selected is not None
    # direct importer AND the test reaching core through mid -> leaf
    assert "tests/test_core.py" in selected
    assert "tests/test_leaf.py" in selected
    assert "tests/test_other.py" not in selected


def test_function_level_import_is_not_an_edge(repo: Path) -> None:
    selected = _select(repo, "pkg/core.py")
    assert selected is not None
    assert "tests/test_lazy.py" not in selected


def test_dotted_string_and_conftest_imports_select(repo: Path) -> None:
    selected = _select(repo, "pkg/other.py")
    assert selected is not None
    assert {"tests/test_other.py", "tests/test_patch.py", "tests/sub/test_in_sub.py"} <= set(
        selected
    )


def test_path_mention_selects_script_consumer(repo: Path) -> None:
    assert _select(repo, "scripts/tool.py") == ["tests/test_tool.py"]


def test_changed_test_file_selects_itself(repo: Path) -> None:
    assert _select(repo, "tests/test_other.py") == ["tests/test_other.py"]


def test_nested_conftest_selects_its_directory(repo: Path) -> None:
    assert _select(repo, "tests/sub/conftest.py") == ["tests/sub/test_in_sub.py"]


def test_repo_wide_scanner_rides_every_narrowed_selection(repo: Path) -> None:
    # hermes-agent#1652: a ratchet that walks tests/ shares no import edge with
    # the diff, so the PR run skipped it and the merge group ejected the PR.
    _write(
        repo,
        "tests/test_ratchet.py",
        "from pathlib import Path\n"
        "TESTS = Path(__file__).resolve().parent\n"
        "def test_scan():\n"
        "    assert list(TESTS.rglob('*.py'))\n",
    )
    # tmp-only tree walk: not a repo scanner
    _write(
        repo,
        "tests/test_tmp_walk.py",
        "def test_x(tmp_path):\n    assert not list(tmp_path.rglob('*'))\n",
    )
    selected = _select(repo, "pkg/other.py")
    assert selected is not None
    assert "tests/test_ratchet.py" in selected
    assert "tests/test_tmp_walk.py" not in selected
    assert "tests/test_core.py" not in selected


@pytest.mark.parametrize(
    "walk",
    ["ROOT.glob('tests/**/*.py')", "ROOT.glob(\"**/*.py\")", "ROOT.glob(f'{SUB}/**/x.py')"],
)
def test_prefixed_recursive_glob_is_a_repo_scanner(repo: Path, walk: str) -> None:
    # Prism P1 on #1658: a recursive glob with a directory prefix was missed.
    _write(
        repo,
        "tests/test_glob_ratchet.py",
        "from pathlib import Path\n"
        "ROOT = Path(__file__).resolve().parents[1]\n"
        "SUB = 'tests'\n"
        f"def test_scan():\n    assert list({walk})\n",
    )
    selected = _select(repo, "pkg/other.py")
    assert selected is not None
    assert "tests/test_glob_ratchet.py" in selected


@pytest.mark.parametrize(
    "test_body",
    [
        "from pathlib import Path\nS = Path(__file__).parents[1] / 'scripts' / 'tree_lint.py'\n",
        "from scripts import tree_lint\n",
    ],
    ids=["loaded-by-path", "imported"],
)
def test_test_of_a_repo_walking_script_is_a_repo_scanner(repo: Path, test_body: str) -> None:
    # hermes-agent#1419: the walk lives in the script, not in the test file.
    _write(
        repo,
        "scripts/tree_lint.py",
        "from pathlib import Path\n"
        "ROOT = Path(__file__).resolve().parents[1]\n"
        "def collect():\n    return list(ROOT.rglob('*.py'))\n",
    )
    _write(repo, "tests/test_tree_lint.py", test_body)
    selected = _select(repo, "pkg/other.py")
    assert selected is not None
    assert "tests/test_tree_lint.py" in selected
    # scripts/tool.py does not walk the repo, so its test stays out.
    assert "tests/test_tool.py" not in selected


def test_agent_only_change_selects_the_boundary_lint_test(repo: Path) -> None:
    # The real lint and its real test, in the small tree (indexing the checkout is slow).
    for rel in ("scripts/boundary_lint.py", "tests/scripts/test_boundary_lint.py"):
        _write(repo, rel, (_REPO / rel).read_text(encoding="utf-8"))
    _write(repo, "agent/turn_iteration_prep.py", "X = 1\n")
    _write(repo, "tests/test_prep.py", "import agent.turn_iteration_prep\n")
    selected = _select(repo, "agent/turn_iteration_prep.py")
    assert selected is not None
    assert "tests/test_prep.py" in selected
    assert "tests/scripts/test_boundary_lint.py" in selected


_PARSING_HELPER = (
    "import ast\nfrom pathlib import Path\nROOT = Path(__file__).resolve().parents[1]\n"
    "def tree(rel):\n    return ast.parse((ROOT / rel).read_text())\n"
)


@pytest.mark.parametrize("link", ["tests.source_graph", "tests.graph_facade"], ids=["direct", "through-a-helper"])
def test_test_of_a_source_parsing_helper_is_a_repo_scanner(repo: Path, link: str) -> None:
    # hermes-agent#1939: the helper follows imports from one entry module, so it has no tree walk.
    _write(repo, "tests/source_graph.py", _PARSING_HELPER)
    _write(repo, "tests/graph_facade.py", "from tests.source_graph import tree\n")
    _write(repo, "tests/test_graph.py", f"from {link} import tree\n")
    # Negative controls: a helper that parses text it is given, and a conftest.py that parses the checkout.
    _write(repo, "tests/snippets.py", "import ast\ndef tree(text):\n    return ast.parse(text)\n")
    _write(repo, "tests/test_snippets.py", "from tests.snippets import tree\n")
    _write(repo, "tests/lane/conftest.py", _PARSING_HELPER)
    _write(repo, "tests/lane/test_in_lane.py", "from tests.lane.conftest import tree\n")
    assert _select(repo, "pkg/core.py") == ["tests/test_core.py", "tests/test_graph.py", "tests/test_leaf.py"]


def test_a_source_parsing_helper_reached_through_other_test_files_is_a_repo_scanner(repo: Path) -> None:
    _write(repo, "tests/source_graph.py", _PARSING_HELPER)
    _write(repo, "tests/test_bridge.py", "from tests.source_graph import tree\nimport tests.test_loop\n")
    _write(repo, "tests/test_loop.py", "import tests.test_bridge\n")
    _write(repo, "tests/test_consumer.py", "from tests.test_bridge import tree\n")
    _write(repo, "tests/facade.py", "from tests.test_consumer import tree\n")
    _write(repo, "tests/test_far_consumer.py", "from tests.facade import tree\n")
    # Negative control: the link imports the helper inside a function only.
    _write(repo, "tests/test_lazy_bridge.py", "def make():\n    from tests.source_graph import tree\n")
    _write(repo, "tests/test_past_lazy_bridge.py", "from tests.test_lazy_bridge import make\n")
    scanners = {f"tests/test_{name}.py" for name in ("bridge", "loop", "consumer", "far_consumer", "lazy_bridge")}
    assert _select(repo, "pkg/core.py") == sorted(scanners | {"tests/test_core.py", "tests/test_leaf.py"})
    assert _select(repo, "pkg/orphan.py") is None  # they are no proof that a change is covered


@pytest.fixture
def chain(repo: Path) -> Path:
    """test_far -> test_middle -> helper -> test_near -> pkg.core, and test_near <-> test_ring."""
    _write(repo, "tests/test_near.py", "import pkg.core\nimport tests.test_ring\n")
    _write(repo, "tests/test_ring.py", "import tests.test_near\n")
    _write(repo, "tests/helper.py", "from tests.test_near import x\n")
    _write(repo, "tests/test_middle.py", "from tests.helper import x\n")
    _write(repo, "tests/test_far.py", "def test_a():\n    from tests.test_middle import x\n")
    # It imports pkg.core inside a function only: test_past_lazy does not reach it.
    _write(repo, "tests/test_lazy_link.py", "def make():\n    import pkg.core\n")
    _write(repo, "tests/test_past_lazy.py", "from tests.test_lazy_link import make\n")
    return repo


_CHAIN = [f"tests/test_{name}.py" for name in ("far", "middle", "near", "ring")]


def test_a_module_reached_through_other_test_files_selects_the_whole_chain(chain: Path) -> None:
    # hermes-agent#1648: the only path to the changed module went through test_*.py files.
    expected = {*_CHAIN, "tests/test_core.py", "tests/test_leaf.py", "tests/test_lazy_link.py"}
    assert _select(chain, "pkg/core.py") == sorted(expected)


def test_a_changed_test_file_selects_the_tests_that_import_it(chain: Path) -> None:
    assert _select(chain, "tests/test_near.py") == _CHAIN
    assert _select(chain, "tests/test_far.py") == ["tests/test_far.py"]


def test_a_test_import_never_narrows_a_full_run(repo: Path) -> None:
    # Each of these ran the full suite before the selector followed imports of test files.
    _write(repo, "tests/e2e/test_live.py", "import pkg.orphan\n")  # not a file of the slices
    _write(repo, "tests/test_uses_live.py", "from tests.e2e.test_live import x\n")
    _write(repo, "tests/test_uses_deleted.py", "from tests.test_deleted import x\n")
    for changed in (
        ["pkg/orphan.py"],
        ["pkg/orphan.py", "tests/test_uses_live.py"],
        ["tests/e2e/test_live.py"],
        ["tests/test_deleted.py"],
    ):
        assert _select(repo, *changed) is None, changed


@pytest.mark.parametrize(
    "changed",
    [
        ["tests/conftest.py"],
        ["pyproject.toml"],
        ["uv.lock"],
        [".github/workflows/tests.yml"],
        ["scripts/run_tests_parallel.py"],
        ["scripts/ci/test_impact.py"],
        ["pkg/orphan.py"],  # no test reaches it: unseen linkage -> full
        ["pkg/core.py", "pkg/orphan.py"],
        ["docs/readme.md"],  # nothing selected -> full
        ["../escape.py"],
        [],
    ],
)
def test_ambiguity_fails_open_to_full(repo: Path, changed: list[str]) -> None:
    assert _select(repo, *changed) is None


def test_selection_above_share_cap_runs_full(repo: Path) -> None:
    durations = {"tests/test_core.py": 1000.0}
    files, reason = ti.select(["pkg/core.py"], repo, durations)
    assert files is None and "suite duration" in reason


@pytest.mark.parametrize("pct,narrowed", [
    ("", True), ("90", True), ("60", False), ("75", False), ("80", True),
    ("abc", False), ("-5", False), ("900", False), ("nan", False),  # no percentage: the old cut-off
])
def test_an_80_percent_selection_runs_narrowed_unless_the_cut_off_is_lower(repo: Path, tmp_path: Path, pct, narrowed) -> None:
    selected, _ = ti.select(["pkg/core.py"], repo)
    every = ti._Index(repo).test_files
    rest = [t for t in every if t not in selected]
    weights = {t: 80 / len(selected) for t in selected} | {t: 20 / len(rest) for t in rest}
    durations = tmp_path / "durations.json"
    durations.write_text(json.dumps(weights), encoding="utf-8")
    out = tmp_path / "files.txt"
    result = _cli(repo, "pull_request", "pkg/core.py", out, "--durations", str(durations), f"--max-pct={pct}")
    assert out.exists() is narrowed and (result["slices"] > 0) is narrowed
    if narrowed:
        assert out.read_text(encoding="utf-8").split() == selected


def _cli(repo: Path, event: str, changed: str, out: Path, *extra: str) -> dict:
    proc = subprocess.run(
        [
            sys.executable,
            str(_PATH),
            "--repo-root",
            str(repo),
            "--event",
            event,
            "--full-slices",
            "16",
            "--files-out",
            str(out),
            *extra,
            changed,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


@pytest.mark.parametrize("event", ["merge_group", "push", "workflow_dispatch"])
def test_cli_never_narrows_the_gate(repo: Path, tmp_path: Path, event: str) -> None:
    out = tmp_path / "files.txt"
    result = _cli(repo, event, "pkg/core.py", out)
    assert result["slices"] == 0
    assert not out.exists()


def test_cli_pull_request_writes_selection(repo: Path, tmp_path: Path) -> None:
    out = tmp_path / "files.txt"
    result = _cli(repo, "pull_request", "pkg/core.py", out)
    assert result["slices"] >= 1
    assert "tests/test_leaf.py" in out.read_text(encoding="utf-8").split()


_STREAM_STOP_TESTS = [f"tests/gateway/test_stream_consumer_{name}.py"
                      for name in ("stop_inside_card", "stop_shows_held_text", "value_before_card")]


@pytest.mark.parametrize("changed", ["agent/redact_cards.py", "tests/waiting.py"])
def test_a_change_the_split_stream_tests_depend_on_selects_all_three(tmp_path: Path, changed: str) -> None:
    """The three files share their stop cases through ``tests/gateway/stream_stops.py``."""
    for rel in (*_STREAM_STOP_TESTS, "tests/gateway/stream_stops.py", changed):
        _write(tmp_path, rel, (_REPO / rel).read_text(encoding="utf-8"))
    files, reason = ti.select([changed], tmp_path, {}, max_share=1.0)
    assert files == _STREAM_STOP_TESTS, reason


_REFUSED_TESTS = [f"tests/tools/builtin/files/test_search_refused{part}.py" for part in ("", "_long_lists", "_odd_cases")]
_REFUSED_LANES = "tests/tools/builtin/files/search_refused_lanes.py"


@pytest.mark.parametrize("changed", [_REFUSED_LANES, "tools/builtin/files/refused.py", "tools/terminal_tool.py"])
def test_a_change_the_split_search_tests_depend_on_selects_all_three(tmp_path: Path, changed: str) -> None:
    """The selector follows only the imports at the top of a helper, so ``terminal_tool`` has to be one there."""
    for rel in {*_REFUSED_TESTS, _REFUSED_LANES, changed}:
        _write(tmp_path, rel, (_REPO / rel).read_text(encoding="utf-8"))
    files, reason = ti.select([changed], tmp_path, {}, max_share=1.0)
    assert files == _REFUSED_TESTS, reason


def test_a_change_to_the_split_search_tests_helper_starts_the_os_lanes() -> None:
    assert classify_changes.classify([_REFUSED_LANES], root=_REPO)["os_tests"]


def test_runner_generates_matrix_from_files_from(tmp_path: Path) -> None:
    listed = ["tests/ci/test_evaluate_needs.py", "tests/ci/test_classify_changes.py"]
    listing = tmp_path / "files.txt"
    listing.write_text("\n".join(listed) + "\n", encoding="utf-8")
    proc = subprocess.run(
        [
            sys.executable,
            str(_REPO / "scripts" / "run_tests_parallel.py"),
            "--generate-slices",
            "2",
            "--files-from",
            str(listing),
        ],
        capture_output=True,
        text=True,
        check=True,
        cwd=_REPO,
    )
    matrix = json.loads(proc.stdout)
    got = sorted(
        f for s in matrix["slice"] for f in rtp._split_pathspec(s["files"])
    )
    assert got == sorted(listed)
