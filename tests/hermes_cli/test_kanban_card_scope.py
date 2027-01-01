"""Card handback scope: ``## Declared file scope``, ``scope: any``, create-time warning.

t_21755425: card t_a964f306 named one example path in prose, that single token
became the card's whole declared scope, and the branch-base guard refused a
finished 16-file handback as out of scope. The scope is now ONLY the heading's
entries when the heading exists, ``scope: any`` makes it unrestricted, and a
body whose scope is merely inferred from prose warns at create time.
"""

from __future__ import annotations

import itertools
import json
import os
import random
import subprocess
import sys
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_branch_base as bb
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_attrs as attrs
from tools import kanban_tools as kt

REPO = Path(__file__).resolve().parents[2]

# The t_a964f306 shape: one example path in prose, no declaration.
PROSE_BODY = (
    "GOAL: lint every capability timing file such as capabilities/device_timing.yaml,\n"
    "and page when one drifts. Build the lint, the CI workflow, and the pager.\n"
)

HEADING_BODY = (
    "Fix the bug; see the example in capabilities/device_timing.yaml.\n\n"
    "## Declared file scope\n"
    "ANG-Ventures/hermes-agent:\n"
    "- hermes_cli/kanban_db.py\n"
    "- `tests/hermes_cli/`\n"
    "- docs/*.md\n\n"
    "## Acceptance\n"
    "mentions scripts/other.py which must not widen the scope\n"
)


def test_prose_only_body_infers_scope_and_warns():
    scope, source = kb.card_declared_scope(PROSE_BODY)
    assert source == "inferred"
    assert scope == ["capabilities/device_timing.yaml"]
    warning = kb.inferred_scope_warning(PROSE_BODY)
    assert warning is not None
    assert "capabilities/device_timing.yaml" in warning
    assert "## Declared file scope" in warning and "scope: any" in warning


def test_heading_scope_is_only_its_entries():
    scope, source = kb.card_declared_scope(HEADING_BODY)
    assert source == "heading"
    assert scope == sorted(["docs/*.md", "tests/hermes_cli/", "hermes_cli/kanban_db.py"])
    assert kb.inferred_scope_warning(HEADING_BODY) is None


@pytest.mark.parametrize("body", [
    PROSE_BODY + "\nscope: any\n",
    PROSE_BODY + "\n## Declared file scope\nany\n",
    PROSE_BODY + "\n## Declared file scope\n- `Any`\n",
])
def test_scope_any_is_unrestricted(body):
    assert kb.card_declared_scope(body) == ([], "any")
    assert kb.inferred_scope_warning(body) is None


def test_nested_headings_stay_inside_the_section():
    body = ("## Declared file scope\n### ANG-Ventures/hermes-agent\n- hermes_cli/a.py\n"
            "### ANG-Ventures/hermes-home\n- scripts/b.py\n## Acceptance\n- gateway/run.py\n")
    assert kb.card_declared_scope(body) == (sorted(["scripts/b.py", "hermes_cli/a.py"]), "heading")


def test_fenced_examples_do_not_declare_scope():
    body = ("Example for authors:\n```\n## Declared file scope\n- docs/x.md\nscope: any\n```\n\n"
            "## Declared file scope\n- hermes_cli/kanban_db.py\n")
    assert kb.card_declared_scope(body) == (["hermes_cli/kanban_db.py"], "heading")
    only_fenced = "edit hermes_cli/a.py\n```\nscope: any\n```\n"
    assert kb.card_declared_scope(only_fenced)[1] == "inferred"


@pytest.mark.parametrize("example", [
    # Prism cc6692a839eb: ``` inside a ~~~ example closed the fence early
    "~~~markdown\n```\nscope: any\n~~~\n",
    # a longer opener is not closed by a shorter run
    "````\n```\nscope: any\n````\n",
    # a fence line with an info string never closes
    "```\n```python\nscope: any\n```\n",
    # an indented marker is a line of the example
    "```\n    ```\nscope: any\n```\n",
])
def test_fence_closes_only_on_matching_delimiter(example):
    body = f"## Declared file scope\n- hermes_cli/a.py\n## Examples\n{example}"
    assert kb.card_declared_scope(body) == (["hermes_cli/a.py"], "heading")


@pytest.mark.parametrize("line", [
    "ANG-Ventures/hermes-agent: hermes_cli/a.py",
    "Files: hermes_cli/a.py",
    "- Files: `hermes_cli/a.py`",
])
def test_inline_label_keeps_paths(line):
    """Prism 994ce9334b80: ``label: path`` lines were skipped whole -> empty scope."""
    body = f"## Declared file scope\n{line}\n## Acceptance\nalso scripts/b.py\n"
    assert kb.card_declared_scope(body) == (["hermes_cli/a.py"], "heading")


def test_empty_declaration_is_not_unrestricted():
    """Prism 994ce9334b80: a heading with only labels returned ([], heading),
    which check_checkout() reads as unrestricted; fall back to inference."""
    body = ("edit hermes_cli/a.py\n## Declared file scope\n### ANG-Ventures/hermes-agent\n"
            "ANG-Ventures/hermes-home:\n## Acceptance\nDone\n")
    scope, source = kb.card_declared_scope(body)
    assert (scope, source) == (["hermes_cli/a.py"], "inferred")
    assert kb.inferred_scope_warning(body) is not None


@pytest.mark.parametrize("junk", ["- ` `", "- `", "-", "* ``", "  "])
def test_degenerate_heading_lines_do_not_crash(junk):
    body = f"## Declared file scope\n{junk}\n- hermes_cli/a.py\n"
    assert kb.card_declared_scope(body) == (["hermes_cli/a.py"], "heading")


def test_no_paths_no_warning_and_explicit_path_cards_unchanged():
    assert kb.inferred_scope_warning("just do the thing") is None
    assert kb.inferred_scope_warning(None) is None
    body = "edit `hermes_cli/foo.py` and gateway/run.py"
    # backward compatible: no heading -> the historic explicit-path extraction
    assert kb.card_declared_scope(body) == (
        sorted(kb._extract_explicit_dispatch_file_paths(body)), "inferred")


# --- handback E2E through complete_task -> enforce_handoff ------------------


def _git(cwd: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if k not in bb._SCRUB_ENV}
    return subprocess.run(
        ["git", "-C", str(cwd), "-c", "user.name=T", "-c", "user.email=t@example.com",
         "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
        check=True, capture_output=True, text=True, env=env).stdout.strip()


def _commit(repo: Path, files: dict[str, str], msg: str) -> None:
    for rel, text in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", msg)


@pytest.fixture
def board(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _fresh_broad_workspace(tmp_path: Path, trunk=("README.md", "capabilities/device_timing.yaml")) -> Path:
    """A fresh branch (not stale) touching files far outside the prose path, which ``trunk`` has."""
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    dev = tmp_path / "maintainer"
    subprocess.run(["git", "clone", "-q", str(bare), str(dev)], check=True, capture_output=True)
    _git(dev, "checkout", "-q", "-b", "main")
    _commit(dev, dict.fromkeys(trunk, "base\n"), "init")
    _git(dev, "push", "-q", "origin", "main")
    ws = tmp_path / "ws"
    work = ws / "repo"
    subprocess.run(["git", "clone", "-q", str(bare), str(work)], check=True, capture_output=True)
    _git(work, "checkout", "-q", "-b", "wt/t_x")
    _commit(work, {"scripts/lint_timing.py": "x = 1\n",
                   ".github/workflows/timing.yml": "on: push\n"}, "card work")
    return ws


def _create_and_complete(body: str, ws: Path) -> str:
    with kb.connect() as conn:
        tid = kb.create_task(conn, title="scope", assignee="worker", body=body,
                             workspace_kind="scratch", workspace_path=str(ws))
        # created_at must precede the card's commits (foreign-commit cutoff)
        conn.execute("UPDATE tasks SET created_at=? WHERE id=?", (int(time.time()) - 60, tid))
        kb.claim_task(conn, tid)
        run = conn.execute("SELECT current_run_id FROM tasks WHERE id=?", (tid,)).fetchone()[0]
        # structured metadata is a receipt, so the default-on receipt gate
        # does not refuse before the scope guard is reached
        kb.complete_task(conn, tid, summary="done", expected_run_id=run,
                         metadata={"changed_files": ["scripts/lint_timing.py"]})
        return conn.execute("SELECT status FROM tasks WHERE id=?", (tid,)).fetchone()[0]


def test_e2e_prose_scope_still_refuses_broad_handback(board, tmp_path):
    ws = _fresh_broad_workspace(tmp_path)
    with pytest.raises(bb.StaleBaseError) as ei:
        _create_and_complete(PROSE_BODY, ws)
    assert "outside the card's declared scope" in str(ei.value)


# Prose of the t_9b1f298d brief: config keys, an attribute and a log file, none of them a path in the repo.
DOTTED_BODY = "Set `model.default` and model.provider, keep `moved.model_override`, then read agent.log.\n"


def test_dotted_names_and_bare_log_files_are_no_scope():
    assert kb.card_declared_scope(DOTTED_BODY) == ([], "inferred")
    assert kb.inferred_scope_warning(DOTTED_BODY) is None
    body = DOTTED_BODY + "Fix hermes_cli/kanban.py; see ~/.hermes/logs/agent.log and /var/log/x.log.\n"
    assert kb.card_declared_scope(body)[0] == ["hermes_cli/kanban.py"]
    declared = DOTTED_BODY + "## Declared file scope\n- setup.py\n"
    assert kb.card_declared_scope(declared) == (["setup.py"], "heading")


def test_e2e_dotted_names_do_not_refuse_a_handback(board, tmp_path):
    assert _create_and_complete(DOTTED_BODY, _fresh_broad_workspace(tmp_path)) == "done"


def test_e2e_a_prose_path_the_repo_does_not_have_is_no_limit(board, tmp_path):
    assert _create_and_complete(PROSE_BODY, _fresh_broad_workspace(tmp_path, trunk=("README.md",))) == "done"


def test_e2e_a_bare_file_beside_a_real_path_stays_allowed(board, tmp_path):
    body = PROSE_BODY + "Touch lint_timing.py and timing.yml too.\n"
    assert _create_and_complete(body, _fresh_broad_workspace(tmp_path)) == "done"


@pytest.mark.parametrize("glob", ["capabilities/*.yaml", "cap*/device_timing.yaml"])
def test_e2e_a_prose_glob_limits_like_a_path(board, tmp_path, glob):
    with pytest.raises(bb.StaleBaseError, match="outside the card's declared scope"):
        _create_and_complete(f"Change `{glob}` only.\n", _fresh_broad_workspace(tmp_path))


def test_e2e_scope_any_lets_broad_handback_pass(board, tmp_path):
    ws = _fresh_broad_workspace(tmp_path)
    assert _create_and_complete(PROSE_BODY + "\nscope: any\n", ws) == "done"


def test_e2e_heading_covers_files_prose_example_does_not(board, tmp_path):
    ws = _fresh_broad_workspace(tmp_path)
    body = PROSE_BODY + "\n## Declared file scope\n- scripts/\n- .github/workflows/*.yml\n"
    assert _create_and_complete(body, ws) == "done"


def test_e2e_inline_label_scope_refuses_unrelated_file(board, tmp_path):
    """Prism 994ce9334b80 repro: ``repo: path`` parsed to an empty scope and a
    fresh branch touching unrelated files passed the guard."""
    ws = _fresh_broad_workspace(tmp_path)
    body = "## Declared file scope\nANG-Ventures/hermes-agent: hermes_cli/a.py\n"
    with pytest.raises(bb.StaleBaseError) as ei:
        _create_and_complete(body, ws)
    assert "outside the card's declared scope" in str(ei.value)


@pytest.mark.parametrize("fault", ["no markdown-it", "parse"])
def test_e2e_a_scope_that_cannot_be_read_refuses_the_handback(board, tmp_path, monkeypatch, fault):
    """It used to pass every file: the guard was skipped, or the scope was empty, which means unrestricted."""
    ws = _fresh_broad_workspace(tmp_path)
    body = "## Declared file scope\n- scripts/\n- .github/workflows/*.yml\n"
    if fault == "parse":
        monkeypatch.setattr("markdown_it.parser_block.ParserBlock.parse", lambda *a: 1 / 0)
    else:
        monkeypatch.setitem(sys.modules, "markdown_it", None)
    with pytest.raises(bb.StaleBaseError, match="declared scope cannot be read here"):
        _create_and_complete(body, ws)
    with kb.connect() as conn:
        tid, status = conn.execute("SELECT id, status FROM tasks").fetchone()
        assert status == "running"
    with pytest.raises((ImportError, ZeroDivisionError)):   # `kanban base-check --task`
        bb._task_scope(tid)
    assert bb._task_scope(tid, ["docs/"])[0] == ["docs/"]   # `--scope` still works without the card's text


# --- surfaces: CLI stderr + tool return ------------------------------------


def test_cli_create_prints_scope_warning(tmp_path):
    home = tmp_path / ".hermes"
    home.mkdir()
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("HERMES_KANBAN", "HERMES_SESSION_", "HERMES_UI_SESSION",
                                "HERMES_CRON", "HERMES_DELEGATED", "_HERMES_GATEWAY"))}
    env.update(HERMES_HOME=str(home), HOME=str(tmp_path), PYTHONPATH=str(REPO))
    proc = subprocess.run(
        [sys.executable, "-m", "hermes_cli.main", "kanban", "--board", "default", "create", "prose card",
         "--assignee", "worker1", "--home", "operator", "--body", PROSE_BODY],
        env=env, capture_output=True, text=True, timeout=180, cwd=str(REPO))
    assert proc.returncode == 0, proc.stderr
    assert "handback will be limited to: capabilities/device_timing.yaml" in proc.stderr


def test_tool_create_returns_scope_warning(board, monkeypatch):
    for k in list(os.environ):
        if k.startswith(("HERMES_KANBAN", "HERMES_SESSION_", "HERMES_DELEGATED")):
            monkeypatch.delenv(k, raising=False)
    d = json.loads(kt._handle_create({"board": "default", "title": "prose card", "assignee": "peer",
                                      "body": PROSE_BODY, "unhomed": True}))
    assert d["ok"] is True, d
    assert "capabilities/device_timing.yaml" in d["scope_warning"]
    d2 = json.loads(kt._handle_create({"board": "default", "title": "declared card", "assignee": "peer",
                                       "body": HEADING_BODY, "unhomed": True}))
    assert d2["ok"] is True, d2
    assert "scope_warning" not in d2


@pytest.mark.parametrize("item", [
    "- ```\n  scope: any\n  ```\n",
    # an unclosed fence ends with its list item (CommonMark; Prism fcfaf162dbd9)
    "- ```\n  scope: any\n\n",
    "1. ~~~\n   scope: any\n",
    "- example:\n\n  ```\n  scope: any\n\n",
    "- a\n  - ```\n    scope: any\n\n  b\n",
    # the opener's indent counts from the item's text (Prism fcfaf162dbd9, second form)
    "- Example:\n\t```\n\tscope: any\n\t```\n\n",
    "10. a\n    - b\n\n      ~~~\n      scope: any\n      ~~~\n",
    "-\n  ```\n  scope: any\n  ```\n",
    # an item under another item needs no text; a paragraph line indented less than its item leaves the item open
    "- a\n-\n  ```\n  scope: any\n\n",
    "- a\nb\n     ```\n     scope: any\n     ```\n",
    # an HTML comment is no paragraph, so the marker under it opens an item (Prism 929dac68ccc5)
    "<!-- example -->\n-\n  ```\n  scope: any\n",
    "<!--\nexample\n-->\n-\n  ```\n  scope: any\n",
    # what a comment opened ends with it: a list item (Prism 7c33e402af15), a fence
    "<!--\n- note\n-->\n-\n  ```\n  scope: any\n",
    "- a\n  <!--\n  - note\n  -->\n  -\n    ```\n    scope: any\n",
    "<!--\n```\nscope: any\n-->\n",
])
def test_a_fence_in_a_list_item_does_not_swallow_the_scope_below_it(item):
    body = item + "## Declared file scope\n- hermes_cli/a.py\n"
    assert kb.card_declared_scope(body) == (["hermes_cli/a.py"], "heading")


@pytest.mark.parametrize("text", [
    "```example```\n",
    "- ```example```\n",
    "- a\n\n  ```x``` and `y`\n",
    # code in an item, not a fence
    "-     ```\n",
    "* * *\n      ```\n",
])
def test_a_line_that_opens_no_fence_hides_nothing(text):
    """Prism 027f9b048cdb and a436930c55b7: inline code that starts with three backticks read as a fence."""
    assert kb.card_declared_scope(text + "## Declared file scope\n- hermes_cli/a.py\n") == (["hermes_cli/a.py"], "heading")
    assert attrs.declared_no_pr(text + "  no_pr: docs only\n") == "docs only"


# --- the scope is read at the top level only ---------------------------------

CONTAINERS = {   # first line, prefix of the lines inside, last line
    "comment": ("<!--", "", "-->"), "fence": ("````text", "", "````"), "tildes": ("~~~", "", "~~~"),
    "bullet": ("- item", "  ", None), "number": ("1. item", "   ", None), "quote": ("> text", "> ", None),
}
INSIDE = ["- docs/inner.md", "", "## Declared file scope", "- docs/inner.md", "", "scope: any"]
SCOPE = "## Declared file scope\n- hermes_cli/a.py\n"


def _wrap(kind, lines, closed=True):
    first, prefix, last = CONTAINERS[kind]
    return [first, *(prefix + line for line in lines), *([last] if last and closed else [])]


def nested_layouts():
    """``(body, the same body without its containers)`` for every container in every other one."""
    for outer, inner in itertools.product(CONTAINERS, repeat=2):
        if outer == inner and outer in ("comment", "fence", "tildes"):
            continue   # the first end mark ends both, so this is no nesting
        for closed in (True, False) if CONTAINERS[inner][2] else (True,):   # an open one ends with the outer one
            held = "\n".join(_wrap(outer, [*INSIDE, *_wrap(inner, INSIDE, closed), *INSIDE])) + "\n"
            for before, gap, after in itertools.product(
                    ("", "Example\n", "- note\n\n"), ("", "\n"),
                    (SCOPE, "- note\n" + SCOPE, "scope: any\n", "-\n  ```\n  scope: any\n" + SCOPE, "No scope here.\n")):
                yield before + held + gap + after, before + "\n" + after
            if outer not in ("bullet", "number"):   # inside the section a list is the scope itself
                yield "## Declared file scope\n" + held + "\n- hermes_cli/a.py\n", SCOPE


def test_containers_do_not_change_the_scope():
    wrong, layouts = [], list(nested_layouts())
    for body, plain in layouts:
        (paths, source), want = kb.card_declared_scope(body), kb.card_declared_scope(plain)
        if source != want[1] or source != "inferred" and paths != want[0]:   # inferred paths come from the whole text
            wrong.append((body, (paths, source), want))
    assert len(layouts) > 1000 and not wrong, f"{len(wrong)} of {len(layouts)}, first: {wrong[0]}"


@pytest.mark.parametrize("item", [
    "- src/a.py\n  ## Example\n\n      any\n",   # Prism 817bd929e24b
    "- src/a.py\n\n      any\n",
    "- src/a.py\n\n\tany\n\n",   # CommonMark: text of the item, not code
    "- src/a.py\n  any\n",
    "- src/a.py\n  ## Example\n  any\n",
    "- src/a.py\n  - ## Example\n    any\n",
    "- src/a.py\n\n<!-- x -->\n\n    any\n",
    "- src/a.py\n  -any is the legacy flag\n",   # Prism c64c9ee9ce50
    "- src/a.py\n-any is the legacy flag\n",
    "- src/a.py\n      - any\n",   # CommonMark: still the paragraph
    "- src/a.py\n\n  Example\n  -------\n  - any\n",   # Prism fa90e56b1454
    "- src/a.py\n\n  Example\n  =======\n  - any\n",
    "- src/a.py\n  ---\n  - any\n",   # the item's own line is the heading
    "- src/a.py\n  - any options\n    ===========\n",
    "- src/a.py\n any\n",   # Prism 4f625f16da08
])
def test_an_example_under_a_scope_bullet_is_no_entry(item):
    assert kb.card_declared_scope("## Declared file scope\n" + item) == (["src/a.py"], "heading")
    more = "## Declared file scope\n" + item + "- src/b.py\n## Acceptance\n- docs/x.md\n"
    assert kb.card_declared_scope(more) == (["src/a.py", "src/b.py"], "heading")


@pytest.mark.parametrize("heading", ["Any options\n===========", "Any options\n---", "Any\n===", "Any src/x.py\n---",
                                     "All of\nany options\n==="])
def test_an_underlined_heading_ends_the_section(heading):
    """Prism 4f625f16da08: its text was read as entries, and `any` lifted the limit."""
    body = f"## Declared file scope\n- src/a.py\n\n{heading}\n"
    assert kb.card_declared_scope(body) == (["src/a.py"], "heading")
    assert kb.card_declared_scope(body + "- docs/x.md\n\nany\n") == (["src/a.py"], "heading")   # Prism d75f132bc07e
    # under a `#` section a `---` heading is a sub-heading
    assert kb.card_declared_scope("# Declared file scope\n- src/a.py\n\nAny repo\n---\n- src/b.py\n\nany\n") == (
        ["src/a.py", "src/b.py"], "heading")


def test_a_rule_right_under_the_paths_keeps_them():
    """CommonMark reads it as an underline; the author wrote a list of paths and a rule."""
    body = "Read docs/x.md\n## Declared file scope\nsrc/a.py\nsrc/b.py\n---\n- src/c.py\n## Notes\n- docs/y.md\n"
    assert kb.card_declared_scope(body) == (["src/a.py", "src/b.py", "src/c.py"], "heading")


@pytest.mark.parametrize("last", ["scripts/", "`scripts/`", "evals/**", "repo: src/x.py", "src/x.py (the parser)"])
def test_a_rule_right_under_any_kind_of_entry_keeps_the_section_open(last):
    """Prism 800b618e0893: `scripts/` over `---` read as a heading, so it and what follows were dropped."""
    entry = last.strip("`").removeprefix("repo: ").split()[0]
    body = f"## Declared file scope\nsrc/a.py\n{last}\n---\n- docs/x.md\n"
    assert kb.card_declared_scope(body) == (sorted(["src/a.py", entry, "docs/x.md"]), "heading")
    # for CommonMark it is a heading, so a bare `any` below it stays too little, also as a bullet's continuation line
    assert kb.card_declared_scope(body + "\nany\n") == kb.card_declared_scope(body)
    assert kb.card_declared_scope(body + "any\n") == kb.card_declared_scope(body)


@pytest.mark.parametrize("rule", ["---", "==="])
def test_an_underline_does_not_end_a_section_that_has_no_entry_yet(rule):
    """The scope came out empty, which is unrestricted."""
    for mark in ("#", "##"):
        assert kb.card_declared_scope(f"{mark} Declared file scope\nMakefile\n{rule}\n") == (["Makefile"], "heading")


@pytest.mark.parametrize("label", ["Files:", "The parser", "Any of"])
def test_a_rule_is_judged_by_the_line_right_above_it(label):
    """Prism 19baad2fbbed: the label over the path read as a heading, so the path and what follows were dropped."""
    body = f"## Declared file scope\n- src/a.py\n\n{label}\nsrc/b.py\n---\n- src/c.py\n"
    scope, source = kb.card_declared_scope(body)
    assert {"src/a.py", "src/b.py", "src/c.py"} <= set(scope) and source == "heading"
    assert kb.card_declared_scope(body + "\nany\n") == (scope, source)


@pytest.mark.parametrize("first", ["Makefile\n===", "Makefile\nREADME\n===", "Makefile\nREADME\n---"])
def test_the_underline_of_the_first_entries_does_not_end_the_section(first):
    """Prism 800b618e0893: the entry was taken, then its own underline ended the section."""
    names = first.split("\n")[:-1]
    body = f"## Declared file scope\n{first}\n- src/a.py\n"
    assert kb.card_declared_scope(body) == (sorted([*names, "src/a.py"]), "heading")
    # the next underlined heading does end it, also right below
    assert kb.card_declared_scope(body + "\nAny options\n===\n- docs/x.md\n") == kb.card_declared_scope(body)
    assert kb.card_declared_scope(f"## Declared file scope\n{first}\nAny options\n===\n- docs/x.md\n- any\n") == (
        sorted(names), "heading")


@pytest.mark.parametrize("heading", ["Any options\n===", "Any options\n---", "Options:\n==="])
def test_no_any_below_a_heading_that_comes_before_the_first_entry_lifts_the_limit(heading):
    """Prism e04899409601: the section stays open there, so a bullet of the next section lifted the limit."""
    body = f"## Declared file scope\n\n{heading}\n- docs/example.md\n- any\n"
    assert kb.card_declared_scope(body) == (["docs/example.md"], "heading")
    assert kb.card_declared_scope(body + "\nscope: any\n") == ([], "any")
    # a path over a rule is no such heading
    assert kb.card_declared_scope("## Declared file scope\nsrc/a.py\n---\n- any\n") == ([], "any")


@pytest.mark.parametrize("heading", ["Input/Output", "**Input/Output**", "Read/write access"])
def test_a_heading_with_a_slash_is_no_path(heading):
    """Prism 2f407f19c4f7: it was kept as an entry, and so were the files of the next section."""
    body = f"## Declared file scope\n- src/a.py\n\n{heading}\n---\n- docs/example.md\n"
    assert kb.card_declared_scope(body) == (["src/a.py"], "heading")


@pytest.mark.parametrize("example", [
    "  ## Example\n  Valid arguments:\nany\n",   # Prism d9b2e2411550: CommonMark's lazy continuation line
    "  Example\n  ---\n  Valid arguments:\nany\n",
    "  - ## Example\n    Valid arguments:\nany\n",
    "  ## Example\n\nany\n",
    "\n> ## Example\n> Valid arguments:\nany\n",
    "\n> ## Example\n> Valid arguments:\n\nany\n\n",   # Prism a27957f003c6: no line of the quote is left
    "\n> Example\n> ---\n\nany\n\n",
    "\n### Example\nany\n",
])
def test_a_bare_any_below_a_nested_heading_does_not_lift_the_limit(example):
    body = f"## Declared file scope\n- src/a.py\n{example}- src/b.py\n"
    assert kb.card_declared_scope(body) == (["src/a.py", "src/b.py"], "heading")
    # what says it in full still does: a bullet at the section's own level, or the `scope: any` line
    assert kb.card_declared_scope(body + "- any\n") == (kb.card_declared_scope(body) if "\n###" in body else ([], "any"))
    assert kb.card_declared_scope(body.replace("\nany\n", "\nscope: any\n")) == ([], "any")


def test_a_margin_line_that_goes_on_with_a_bullet_stays_a_line_of_the_card():
    assert kb.card_declared_scope("## Declared file scope\n- src/a.py\nany\n") == ([], "any")


@pytest.mark.parametrize("line", [
    "### Out of scope\n- Any other file", "Any other file is out of scope.", "- Any other file is out of scope.",
    "- any (exploratory)", "- Any change outside these files needs a ruling", "src/x.py notes\n---\n- Any reader may skip this",
])
def test_any_lifts_the_limit_only_as_the_whole_entry(line):
    """t_bccf0b7c: a line or bullet whose first word is `any` lifted it, whatever followed."""
    scope, source = kb.card_declared_scope(f"## Declared file scope\n- src/a.py\n\n{line}\n")
    assert source == "heading" and "src/a.py" in scope


@pytest.mark.parametrize("heading", [
    "**Options**", "__Options__", "**Options:**", "*Options*", "Options:", "Valid options:", "##Options", "####### Options",
    "<h2>Options</h2>", "<h2>\nOptions\n</h2>", '<h3 id="o">Options</h3>\n', "### Options", "### src/b.py", "**src/b.py**",
])
@pytest.mark.parametrize("gap", ["", "\n"])
@pytest.mark.parametrize("entry", ["any", "- any"])
def test_any_below_whatever_reads_as_a_heading_does_not_lift_the_limit(heading, gap, entry):
    """t_bccf0b7c: only the headings of CommonMark counted, and below those a bullet still lifted it."""
    body = f"## Declared file scope\n- src/a.py\n{gap}{heading}\n{gap}{entry}\n"
    scope, source = kb.card_declared_scope(body)
    assert source == "heading" and "src/a.py" in scope
    assert kb.card_declared_scope(body + "\nscope: any\n") == ([], "any")


@pytest.mark.parametrize("above", ["- src/a.py", "src/a.py", "Files: src/a.py", "Makefile", "**/tests/**", "- **src/a.py**",
                                   "- Files:\n  - src/a.py"])
def test_any_beside_the_entries_of_the_section_still_lifts_the_limit(above):
    assert kb.card_declared_scope(f"## Declared file scope\n{above}\n- any\n") == ([], "any")


@pytest.mark.parametrize("heading", ["## Delivery", "Delivery\n  ---"])
def test_no_pr_below_a_heading_in_a_list_item_is_still_declared(heading):
    """Prism ab96cf543eb0: the rule for scope entries (#2694) dropped it."""
    assert attrs.declared_no_pr(f"- notes\n  {heading}\n  no-pr: report only\n") == "report only"


def test_a_heading_in_a_quote_hides_nothing_of_the_item_around_it():
    """Prism 9e7dcd8dba1a: the scope came out empty, which is unrestricted."""
    for heading in ("> ## Context", "> Context\n  > ---", "> - ## Context"):
        body = f"## Declared file scope\n- Files:\n  {heading}\n\n  - scripts/\n"
        assert kb.card_declared_scope(body) == (["scripts/"], "heading")


# --- fuzz: any container in any other, anywhere in the card ------------------

EXAMPLE = ["- docs/inner.md", "* any", "any", "-any", "scope: any", "## Example", "### Example", "## Declared file scope", "",
           "docs/other.md", "\nExample\n---", "\nExample\n==="]


def _hold(rng, kind, lines, item="note", under=""):
    """``lines`` inside one container; ``under``: the indent of the bullet above it, which code needs on top."""
    if kind == "comment":
        return ["<!-- example" if rng.random() < .5 else "<!--", *lines, "-->"]
    if kind == "fence":
        mark = rng.choice(["```", "~~~~", "`````"])
        return [mark + rng.choice(["", "text"]) if mark[0] == "`" else mark, *lines, mark]
    if kind == "code":   # a blank line must stand before it, or it is paragraph text
        return ["", *(under + "    " + line for line in ["example", *lines])]
    if kind == "quote":
        return ["> " + line for line in ["example", *lines]]
    first = rng.choice(["- ", "* ", "1. "])
    return [first + item, *(" " * len(first) + line for line in lines)]


def fuzzed_layouts(seed, rounds):
    """``(body, the same body without its containers)``: each pair, before the section, in it, in a
    bullet of it with an entry below, and with no section."""
    kinds, rng = ("comment", "fence", "code", "item", "quote"), random.Random(seed)
    for outer, inner, where, _ in itertools.product(kinds, kinds, ("before", "inside", "nested", "undeclared"), range(rounds)):
        if outer == inner and outer in ("comment", "fence"):
            continue   # the first end mark ends both, so this is no nesting
        some = lambda: "\n".join(rng.sample(EXAMPLE, rng.randint(1, len(EXAMPLE)))).split("\n")  # noqa: E731
        held = _hold(rng, inner, some())
        # in the section a list item is an entry, and what it holds is text of the scope until a heading or a container
        lead = ["## Example"] if outer == "item" and (inner == "item" or rng.random() < .5) else []
        if outer != "item" or lead:
            held = [*lead, *some(), *held, *some()]
        elif rng.random() < .5:
            held = ["- any options", "  ===", *held]
        held = _hold(rng, outer, held, "src/item.py", "  " if where == "inside" else "")
        if outer == "item" and rng.random() < .5:
            held.insert(1, " any")   # goes on with the item's own line
        kept = held[:1] if outer == "item" and where in ("inside", "nested") else []
        if where == "nested":
            held, kept = (["  " + line for line in [*lines, "", "- src/c.py"]] for lines in (held, kept))
        gap = [""] if rng.random() < .5 else []
        after = rng.choice([[], ["- src/b.py"], ["### Notes", "- src/b.py"], ["scope: any"]])
        end = rng.choice([[], ["## Acceptance", "- docs/x.md"]])
        section = ["## Declared file scope", "- src/a.py"]
        before = {"before": [], "inside": section, "nested": [*section, "- Files:"], "undeclared": ["Do it."]}[where]
        after = [*(section if where == "before" else []), *after, *end]
        yield "\n".join([*before, *held, *gap, *after]), "\n".join([*before, *kept, "", *after])


def test_fuzzed_containers_do_not_change_the_scope():
    wrong, layouts = [], list(fuzzed_layouts(seed=2502, rounds=8))
    for body, plain in layouts:
        (paths, source), want = kb.card_declared_scope(body), kb.card_declared_scope(plain)
        if source != want[1] or source != "inferred" and paths != want[0]:   # inferred paths come from the whole text
            wrong.append((body, (paths, source), want))
    assert {source for _, plain in layouts for source in [kb.card_declared_scope(plain)[1]]} == {"any", "heading", "inferred"}
    assert len(layouts) > 500 and not wrong, f"{len(wrong)} of {len(layouts)}, first: {wrong[0]}"
