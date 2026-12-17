"""Compact (names-only) skill index: an own-named single-skill category prints its name once (t_e9767767).

With one external dir per skills-shared category, each skill's category is its own name, so the subagent
index printed "  x [names only]: x" for ~1,070 skills.
"""
from agent.prompt_builder import _render_skills_index

TREE = {
    "solo": [("solo", "Solo skill.")],
    "dup": [("dup", "first"), ("dup", "second")],
    "pair": [("pair", "Pair one."), ("pair-two", "Pair two.")],
    "other": [("not-other", "Differently named.")],
}


def _index_lines(rendered: str) -> list[str]:
    return rendered.split("<available_skills>\n", 1)[1].split("\n</available_skills>", 1)[0].splitlines()


def test_star_index_names_each_solo_skill_once():
    lines = _index_lines(_render_skills_index(TREE, {}, frozenset({"*"}), None))
    assert lines == [
        "  - dup",
        "  other [names only]: not-other",
        "  pair [names only]: pair, pair-two",
        "  - solo",
    ]
    text = "\n".join(lines)
    for name in ("solo", "dup", "not-other"):
        assert text.count(name) == 1, name


def test_promoted_solo_skill_keeps_description():
    lines = _index_lines(_render_skills_index(TREE, {}, frozenset({"*"}), None, promoted_skills=frozenset({"solo"})))
    assert lines[lines.index("  solo:") + 1] == "    - solo: Solo skill."
    assert "  - solo" not in lines


def test_named_posture_demotion_also_collapses():
    lines = _index_lines(_render_skills_index(TREE, {}, frozenset({"solo"}), None))
    assert "  - solo" in lines
    assert "    - pair: Pair one." in lines  # non-demoted categories untouched


def test_note_does_not_name_marker_when_every_demoted_category_collapsed():
    # Named-posture demotion where the only demoted category collapses to "  - solo": no "[names only]" line is
    # printed, so the note must not tell the model to look for that marker.
    tree = {"solo": [("solo", "Solo skill.")], "pair": [("pair", "Pair one."), ("pair-two", "Pair two.")]}
    rendered = _render_skills_index(tree, {}, frozenset({"solo"}), None)
    assert "  - solo" in _index_lines(rendered)
    assert "[names only]" not in rendered
    assert "descriptions are omitted" in rendered
