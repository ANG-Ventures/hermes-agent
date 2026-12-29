"""Typed placement declarations replace prose, not live skill constraints."""

from dataclasses import replace
from types import SimpleNamespace

from hermes_cli import kanban_host_capabilities as caps
from hermes_cli import kanban_worker_pool as pool
from hermes_cli.kanban_db_attrs import Requirements

EMPTY = Requirements((), (), None, (), False)
POOL = SimpleNamespace(
    profiles=("coder",),
    hosts=("box-a", "box-b"),
    studio_bound_skills=("desktop",),
    pin_aliases={"alpha": "box-a"},
    reach={"box-a": {"target": 0}, "box-b": {"target": 255}},
    reach_aliases=("target",),
)


def route(body, **kwargs):
    return pool.portable(
        workspace_kind="scratch",
        workspace_has_content=False,
        assignee="coder",
        pool=POOL,
        body=body,
        **kwargs,
    )


def test_typed_pin_and_quoted_example():
    assert route("", requirements=replace(EMPTY, host="alpha")) == (True, None, "pin")
    example = "Example:\n```\nhost: studio\n```"
    assert not route(example)[0]
    assert route(example, requirements=EMPTY) == (True, None, "policy")
    assert not route("", requirements=replace(EMPTY, host="typo"))[0]


def test_studio_reason_and_access_are_declarations():
    studio = replace(EMPTY, host="studio")
    assert pool.effective_pin(
        "requires: screen", (), studio_reasons={"screen"}, requirements=studio
    ) == (None, None, True)
    assert pool.effective_pin(
        "",
        (),
        studio_reasons={"screen"},
        requirements=replace(studio, hard=("screen",)),
    ) == ("studio", None, False)
    assert not route(
        "", requirements=replace(EMPTY, host="any", hard=("control-plane-read",))
    )[0]
    assert not route("ssh box-a sudo id")[0]
    assert route("ssh box-a sudo id", requirements=EMPTY)[0]


def test_reach_and_skills_without_prose():
    req = replace(EMPTY, reach=("target",))
    assert pool.reach_allowed_hosts(
        body="reach: box-b", skills=(), pool=POOL, requirements=req
    ) == ("box-a",)
    assert not route("", requirements=replace(req, host="box-b"))[0]
    assert not route("", requirements=EMPTY, targets={"deploy": "unprobed"})[0]
    assert not route("", requirements=EMPTY, skills=("desktop",))[0]
    assert pool.needs_allowed_hosts("vault", POOL, requirements=EMPTY) is None
    assert pool.studio_affinity("vault", (), POOL, requirements=EMPTY) is None


def test_capability_sources_none_and_live_index():
    cmap = caps.CapabilityMap(
        capabilities=("screen", "build"), index={"tool": ("build",)}
    )
    ctx = caps.CapabilityTick(cmap, caps.ENFORCE, cmap.capabilities, POOL.hosts)
    soft = replace(EMPTY, soft=("screen",))
    assert (
        caps.evaluate("requires: none", (), ctx, requirements=soft).soft_rule
        == "requires:screen"
    )
    none = replace(soft, none_declared=True)
    assert not caps.evaluate("requires: missing", (), ctx, requirements=none).enforced
    assert (
        caps.evaluate("", ("tool",), ctx, requirements=none).hard_rule
        == "requires:build"
    )
    changed = replace(cmap, index={"tool": ("screen",)})
    assert caps.derive("", ("tool",), changed, requirements=EMPTY) == (
        [caps.Requirement("screen", caps.HARD, caps.SKILL, "tool")],
        False,
    )
    verdict = caps.evaluate(
        "", ("tool",), ctx, requirements=replace(none, hard=("screen",))
    )
    assert verdict.pin == caps.Requirement("screen", caps.HARD, caps.DECLARED, "screen")
