"""Skill index: a category header that only repeats its one skill's name is not printed (t_d85e2557)."""
from agent.prompt_builder import _render_skills_index

TREE = {
    "1password": [("1password", "Fetch a fleet secret.")],
    "apple-notes": [("apple-notes", "Manage Apple Notes.")],
    "bare": [("bare", "")],
    "github": [("github", "GitHub via gh."), ("github-auth", "GitHub auth setup.")],
    "ocr": [("ocr", "Extract text from PDFs.")],
    "kanban": [("kanban-worker", "Worker pitfalls.")],
}

def _index_lines(rendered: str) -> list[str]:
    return rendered.split("<available_skills>\n", 1)[1].split("\n</available_skills>", 1)[0].splitlines()


def test_one_skill_categories_are_one_top_level_row():
    # Upstream 3a3bf5648e gives every one-skill category a single row (the fork only did so when the names
    # matched) and 0ace5c0e19 stops inlining category descriptions.
    after = _index_lines(_render_skills_index(TREE, None, None))
    assert after == [
        "  - 1password: Fetch a fleet secret.",
        "  - apple-notes: Manage Apple Notes.",
        "  - bare",
        "  github:",
        "    - github: GitHub via gh.",
        "    - github-auth: GitHub auth setup.",
        "  - kanban-worker: Worker pitfalls.",
        "  - ocr: Extract text from PDFs.",
    ]


def test_duplicate_entries_of_one_name_still_collapse_first_wins():
    tree = {"solo": [("solo", "first"), ("solo", "second")]}
    assert _index_lines(_render_skills_index(tree, None, None)) == ["  - solo: first"]


def test_demoted_rendering():
    # Own-named single-skill categories print the name once (t_e9767767); everything else is unchanged.
    after = _index_lines(_render_skills_index(TREE, frozenset({"1password", "github"}), None))
    assert "  - 1password" in after
    assert "  github [names only]: github, github-auth" in after
    star = _index_lines(_render_skills_index(TREE, frozenset({"*"}), None))
    solo = {c for c, e in TREE.items() if {n for n, _ in e} == {c}}
    assert star == [
        f"  - {c}" if c in solo else f"  {c} [names only]: {', '.join(sorted(n for n, _ in TREE[c]))}"
        for c in sorted(TREE)
    ]


def test_promoted_skill_in_demoted_category_unchanged():
    after = _index_lines(
        _render_skills_index(TREE, frozenset({"apple-notes"}), None, promoted_skills=frozenset({"apple-notes"}))
    )
    assert after[after.index("  apple-notes:") + 1] == "    - apple-notes: Manage Apple Notes."
