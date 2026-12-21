"""R10 capability-gap spike (t_e5861888): five cards placed on MS-A2 hosts that lack the browser or screen
their first tool calls needed.

Runs 122780 (t_06b9f448), 122918 (t_ffa09f07), 122922 (t_9b77131e) and 123015 (t_ecc2e6ad) ended with
BROWSER_PUBLIC_ABSENT at their first browser_* call; run 123029 (t_46017d7d) ended with SCREEN_RAIL_ABSENT
at ``skill_view fleet-cameras`` (the index maps that skill to ``screen``). Four of the five bodies carried
``requires: none``, which dropped every prose requirement, and t_46017d7d named its skills in the plural
list form ("READ FIRST: skills fleet-cameras (...), house-floor-plan"), which the named-skill matcher missed.

The fixtures are the five bodies as each worker read them at dispatch (scrubbed: origin lines and Discord
ids removed). The map mirrors hermes-home ``fleet/host-capabilities.json`` for the rows involved,
including the browser-public sniff terms that ship with this fix.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hermes_cli import kanban_host_capabilities as khc

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "kanban_placement" / "r10_capability_gap"
POOL = ("ci-box", "ace-ai", "ace-media", "nas-fleet", "mbp-2026", "msa2-1", "msa2-2", "msa2-3", "msa2-4")
MSA2 = {"msa2-1", "msa2-2", "msa2-3", "msa2-4"}

BROWSER_PUBLIC_SNIFF = [
    r"\bbrowser_(?:navigate|snapshot|click|type|vision|scroll|press|console|get_images)\b",
    r"(?<![\w-])headless-screenshot-cdp(?![\w-])",
    r"(?<!\bno )(?<!\bnot )(?<!\bwithout )(?<!\bwithout a )"
    r"\b(?:signed[- ]in|headless|fleet|plain|real|public|agent's own) browser\b",
    r"\bscreenshots? (?:of|showing)\b",
]

SKILLS = {   # rows copied from hermes-home fleet/skill-host-requires.json (2026-12-21)
    "headless-screenshot-cdp": ["browser-identity", "lan-reach"],
    "fleet-cameras": ["screen"],
    "findmy": ["apple-apps", "screen"],
    "fleet-browser-identity-ops": ["browser-identity", "screen"],
    "google-login": ["browser-identity", "imessage", "screen"],
    "third-party-tool-adopt-vs-mine": ["browser-identity", "control-plane", "lan-reach"],
    "media-homelab-servarr": ["lan-reach"],
    "skill-hygiene": ["control-plane"],
    "github-login": ["browser-identity", "imessage"],
}


def _map_bytes():
    caps = {
        "browser-identity": {"sniff": [r"\bsigned-in (?:Brave|browser|Chrome|session)\b"]},
        "browser-session": {"alias_of": "browser-identity"},
        "browser-public": {"act": ["act:browser"], "soft": False, "sniff": BROWSER_PUBLIC_SNIFF},
        "lan-reach": {"soft": False},
        "screen": {"act": ["act:computer-use"], "sniff": [r"\bpeekaboo\b", r"\bcomputer[_-]use\b"]},
        "imessage": {}, "apple-apps": {}, "control-plane": {},
        "docker": {"act": [], "soft": False, "sniff": [r"\bdocker compose\b"]},
    }
    full = ["browser-public", "lan-reach", "screen", "docker"]
    hosts = {"studio": {"capabilities": [c for c in caps if c != "browser-session"]},
             "ci-box": {"capabilities": full}, "ace-ai": {"capabilities": full},
             "ace-media": {"capabilities": full}, "nas-fleet": {"capabilities": ["browser-public"]},
             "mbp-2026": {"capabilities": ["lan-reach"]},
             **{h: {"capabilities": ["lan-reach"]} for h in sorted(MSA2)}}
    for h in POOL:   # every pool host reaches an identity lease (the live placement_affinity rows list all)
        hosts[h]["browser_remote"] = {"front_door": True, "ssh": True}
    index = {"schema": 1, "generated_by": khc.INDEX_GENERATOR, "skills": SKILLS,
             "source_hash": khc.index_hash(SKILLS)}
    return json.dumps({"schema": 1, "capabilities": caps, "hosts": hosts}).encode(), json.dumps(index).encode()


@pytest.fixture
def ctx():
    cmap = khc.map_from_bytes(*_map_bytes())
    assert cmap.valid and cmap.index_error is None and cmap.index_unverified is None
    return khc.CapabilityTick(cmap=cmap, mode=khc.ENFORCE, enforce=khc.DEFAULT_ENFORCE,
                              pool_hosts=POOL, prose_advisory=True)


def _body(name: str) -> str:
    return (FIXTURES / f"{name}.md").read_text(encoding="utf-8")


# card -> the capability its first failing tool call needed
CASES = {
    "t_06b9f448": "browser-public",   # browser_navigate https://usage.ace/ (msa2-2)
    "t_ffa09f07": "browser-public",   # browser_navigate the Firecrawl dashboard logs (msa2-1)
    "t_9b77131e": "browser-public",   # browser_navigate the Traccar API for the screenshots (msa2-1)
    "t_ecc2e6ad": "browser-public",   # browser_navigate an IP echo page: "the plain fleet browser" (msa2-4)
    "t_46017d7d": "screen",           # skill_view fleet-cameras -> SCREEN_RAIL_ABSENT (msa2-1)
}


@pytest.mark.parametrize("card,cap", sorted(CASES.items()))
def test_r10_body_places_only_where_the_first_tool_call_works(ctx, card, cap):
    v = khc.evaluate(_body(card), (), ctx)
    assert v.hard_rule is None and v.soft_rule is None and v.wait is None, v   # never a Studio hold
    assert v.only, f"{card}: no placement narrowing; it may land on an MS-A2 host"
    assert not set(v.only) & MSA2, v.only
    assert all(cap in khc.mapped_caps(ctx.cmap, h) for h in v.only), v.only


def test_plural_skill_list_names_every_skill():
    got = khc.listed_skill_names(_body("t_46017d7d"))
    assert {"fleet-cameras", "house-floor-plan", "frigate-nvr-host-ops", "blender-headless-render",
            "camera-footage-purge"} <= got
    assert "the" not in khc.listed_skill_names("skills fleet-cameras (the 28 cameras). The rest is prose.")
    assert khc.listed_skill_names("load skills-shared/x") == frozenset()
    assert "google-login" in khc.listed_skill_names("(skills fleet-browser-identity-ops and google-login; lease)")
    assert "lease" not in khc.listed_skill_names("(skills fleet-browser-identity-ops and google-login; lease)")


def test_delimiter_inside_a_note_does_not_end_the_list(ctx):
    """Prism cd848e4b333c: a ``;`` or ``. `` inside a parenthesised note is not the list's end."""
    got = khc.listed_skill_names("READ FIRST: skills house-floor-plan (read the plan; no edits), fleet-cameras.")
    assert "fleet-cameras" in got and "edits" not in got, got
    got = khc.listed_skill_names("skills a-one (see it. then go), fleet-cameras; tail")
    assert "fleet-cameras" in got and "tail" not in got and "go" not in got, got
    v = khc.evaluate("requires: none\nREAD FIRST: skills house-floor-plan (read the plan; no edits), fleet-cameras.",
                     (), ctx)
    assert v.only and not set(v.only) & MSA2, v


def test_skills_marker_inside_a_note_does_not_start_a_list():
    """Prism 501dbdcaeadb: a ``skills`` marker inside a list's note is note text, not a second list."""
    got = khc.listed_skill_names("skills house-floor-plan (see also skills fleet-cameras), blender-headless-render.")
    assert got == {"house-floor-plan", "blender-headless-render"}, got
    got = khc.listed_skill_names("skills a-one (x; skills fleet-cameras. y), b-two; then skills c-three.")
    assert got == {"a-one", "b-two", "c-three"}, got


def test_control_body_still_spills_to_the_whole_pool(ctx):
    v = khc.evaluate(_body("control_spills"), (), ctx)
    assert v == khc.Verdict(), v


def test_requires_none_still_drops_a_non_tool_gated_prose_need(ctx):
    """t_6d9e7d90 stands for everything that is not tool-gated: ``requires: none`` drops docker prose."""
    assert khc.evaluate("requires: none\nrun docker compose up in the stack", (), ctx) == khc.Verdict()
    assert khc.evaluate("run docker compose up in the stack", (), ctx).only == ("ci-box", "ace-ai", "ace-media")


def test_tool_gated_prose_never_holds_when_no_pool_host_serves_it(ctx):
    """The narrowing is dropped, not turned into a hold, when no pool host serves the whole need."""
    cmap = ctx.cmap
    hosts = {h: (c - {"screen"}) for h, c in cmap.hosts.items()}
    bare = khc.CapabilityTick(cmap=khc.CapabilityMap(**{**cmap.__dict__, "hosts": hosts}), mode=khc.ENFORCE,
                              enforce=khc.DEFAULT_ENFORCE, pool_hosts=POOL, prose_advisory=True)
    v = khc.evaluate("requires: none\nuse computer_use to click the dialog", (), bare)
    assert v.hard_rule is None and v.soft_rule is None and v.wait is None and not v.only, v


def test_a_pool_pin_or_host_any_is_not_narrowed(ctx):
    body = "requires: none\nopen the page in the headless browser"
    assert khc.evaluate(body, (), ctx).only == ("ci-box", "ace-ai", "ace-media", "nas-fleet")
    assert khc.evaluate(body, (), ctx, pin_host="msa2-1") == khc.Verdict()
    assert khc.evaluate(body, (), ctx, any_pin=True).only == ()
