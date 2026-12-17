"""Skill index: a category header that only repeats its one skill's name is not printed (t_d85e2557)."""
import re

from agent.prompt_builder import _render_skills_index

TREE = {
    "1password": [("1password", "Fetch a fleet secret.")],
    "apple-notes": [("apple-notes", "Manage Apple Notes.")],
    "bare": [("bare", "")],
    "github": [("github", "GitHub via gh."), ("github-auth", "GitHub auth setup.")],
    "ocr": [("ocr", "Extract text from PDFs.")],
    "kanban": [("kanban-worker", "Worker pitfalls.")],
}
DESCS = {"ocr": "Skills for OCR and document parsing."}


def _index_lines(rendered: str) -> list[str]:
    return rendered.split("<available_skills>\n", 1)[1].split("\n</available_skills>", 1)[0].splitlines()


def _old_lines(tree, descs) -> list[str]:
    """The pre-change rendering of a non-demoted tree: every category gets a header."""
    out = []
    for cat in sorted(tree):
        out.append(f"  {cat}: {descs[cat]}" if descs.get(cat) else f"  {cat}:")
        out += [f"    - {n}: {d}" if d else f"    - {n}" for n, d in sorted(tree[cat])]
    return out


def test_only_name_repeating_headers_are_removed():
    before = _old_lines(TREE, DESCS)
    after = _index_lines(_render_skills_index(TREE, DESCS, None, None))
    dup = {"1password", "apple-notes", "bare"}
    after_stripped = {ln.strip() for ln in after}
    # Removed outright (not just dedented): exactly the headers that only repeat their one skill's name.
    assert [ln for ln in before if ln.strip() not in after_stripped] == ["  1password:", "  apple-notes:", "  bare:"]
    # The removed rows reappear dedented to the header's indent; nothing else changes.
    expected = []
    for ln in before:
        if ln in {f"  {c}:" for c in dup}:
            continue
        name = ln[6:].split(":")[0] if ln.startswith("    - ") else None
        expected.append(ln[2:] if name in dup else ln)
    assert after == expected
    # Every skill name appears exactly once, with its description.
    rows = [ln for ln in after if re.match(r"\s*- ", ln)]
    for cat, entries in TREE.items():
        for name, desc in entries:
            matching = [ln for ln in rows if ln.strip()[2:].split(":")[0] == name]
            assert len(matching) == 1, name
            assert desc in matching[0]


def test_negative_cases_keep_headers():
    after = _index_lines(_render_skills_index(TREE, DESCS, None, None))
    assert "  github:" in after  # two skills, one of them named like the category
    assert "    - github: GitHub via gh." in after
    assert "  ocr: Skills for OCR and document parsing." in after  # has a description
    assert "    - ocr: Extract text from PDFs." in after
    assert "  kanban:" in after  # single skill whose name differs from the category
    assert "    - kanban-worker: Worker pitfalls." in after


def test_duplicate_entries_of_one_name_still_collapse_first_wins():
    tree = {"solo": [("solo", "first"), ("solo", "second")]}
    assert _index_lines(_render_skills_index(tree, {}, None, None)) == ["  - solo: first"]


def test_demoted_rendering():
    # Own-named single-skill categories print the name once (t_e9767767); everything else is unchanged.
    after = _index_lines(_render_skills_index(TREE, DESCS, frozenset({"1password", "github"}), None))
    assert "  - 1password" in after
    assert "  github [names only]: github, github-auth" in after
    star = _index_lines(_render_skills_index(TREE, DESCS, frozenset({"*"}), None))
    solo = {c for c, e in TREE.items() if {n for n, _ in e} == {c}}
    assert star == [
        f"  - {c}" if c in solo else f"  {c} [names only]: {', '.join(sorted(n for n, _ in TREE[c]))}"
        for c in sorted(TREE)
    ]


def test_promoted_skill_in_demoted_category_unchanged():
    after = _index_lines(
        _render_skills_index(TREE, DESCS, frozenset({"apple-notes"}), None, promoted_skills=frozenset({"apple-notes"}))
    )
    assert after[after.index("  apple-notes:") + 1] == "    - apple-notes: Manage Apple Notes."
