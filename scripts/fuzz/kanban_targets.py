"""Fuzz target for the kanban card-body parsers: file scope, placement, PR intent, overlap (t_560b678d).

Run by hermes-home's harness, weekly and by hand:
    python3 <hermes-home>/scripts/fuzz/core.py --targets-file scripts/fuzz/kanban_targets.py --seed 1 --budget 60
tests/scripts/test_fuzz_kanban_targets.py runs a short pass of it here.

A card body is free text from people, agents and other systems. Every parser below takes any text, returns within the
bound, and keeps what a plain declaration line in it says.
"""
from __future__ import annotations

import sys
from pathlib import Path

from hypothesis import strategies as st

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from hermes_cli import kanban_db as kb  # noqa: E402
from hermes_cli import kanban_host_capabilities as khc  # noqa: E402
from hermes_cli import kanban_overlap  # noqa: E402
from hermes_cli import kanban_pr_intent  # noqa: E402
from hermes_cli import kanban_studio_browser_pin as pin  # noqa: E402
from hermes_cli import kanban_worker_pool as pool  # noqa: E402

HOSTS = ("ci-box", "gpu-box", "nas-fleet")
CMAP = khc.CapabilityMap(capabilities=("browser-session", "gpu"), hosts={"gpu-box": frozenset({"gpu"})},
                         index={"browser-access": ("browser-session",)}, ssh_root={"nas-fleet": "gpu"})
BITS = ["## Declared file scope\n", "scope: any\n", "requires: ", "host: ", "reach: ", "Repo: ", "```\n", "~~~\n", "````",
        "## Acceptance\n", "### ", "- ", "* ", "`", "a/b.py", "scripts/x.sh:12", "~/x", "../", "//", "#L1-L2", ",", "(", ")",
        ";", "\n", "\n\n", "\r\n", "\t", "\u2028", "\x0c", "ssh ", "ci-box ", "sudo ", "gpu", "none", "any", "skills ",
        "browser-access", "https://github.com/a/b/pull/1", "t_00000001", "<!--", "ruling: ", "origin: ", "HTTP 502 ",
        "must run on the Studio", "not ", "**", "a" * 40]
text = st.one_of(st.lists(st.one_of(st.sampled_from(BITS), st.sampled_from(BITS), st.text(max_size=6)), max_size=30).map("".join),
                 st.text(max_size=120))
# long runs of one fragment: a quadratic or exponential scan shows here
runs = st.builds(lambda a, b, n, tail: (a + b) * n + tail, st.sampled_from(BITS), st.sampled_from(BITS), st.integers(50, 2000),
                 st.text(max_size=4))
DECLARED = {"": "", "scope": "## Declared file scope\n- src/declared.py\n", "requires": "requires: gpu\n",
            "host": "host: gpu-box\n", "reach": "reach: nas-fleet\n"}
card = st.fixed_dictionaries({"declares": st.sampled_from(sorted(DECLARED)), "rest": st.one_of(text, runs)})


def check(v):
    kind, rest = v["declares"], v["rest"]
    body = DECLARED[kind] + rest   # first in the body, so nothing before it can fence it off or outrank it
    scope, source = kb.card_declared_scope(body)
    kb.inferred_scope_warning(body)
    words = khc.declared_words(body)
    reqs, _none = khc.derive(body, ("browser-access",), CMAP)
    host, _ignored = pool.resolve_pin(body, HOSTS)
    reach = pool.declared_reach(body, HOSTS)
    pool.card_pin(body)
    pool.card_needs(body)
    pool.card_need_evidence(body)
    pool.host_bound_targets(body, (), HOSTS)
    pool.access_bound_cap(body, HOSTS)
    pin.studio_step(body)
    kanban_overlap.features("title", body)
    kanban_pr_intent.build_section("t_00000001", "title", body)

    if source not in ("any", "heading", "inferred") or (source == "heading" and not scope):
        raise ValueError(f"scope {scope!r} from {source!r}: an empty declared scope reads as unrestricted")
    # "inferred" finds the path too, as prose: then the heading itself was ignored
    if kind == "scope" and source != "any" and (source != "heading" or "src/declared.py" not in scope):
        raise ValueError(f"the declared path is not in the scope: {scope!r} from {source!r}")
    # a soft or sniffed gpu requirement does not bind placement
    if kind == "requires" and ("gpu" not in words or not any(
            r.cap == "gpu" and r.strength == khc.HARD and r.matched_by == khc.DECLARED for r in reqs)):
        raise ValueError(f"`requires: gpu` was lost: {words!r}")
    if kind == "host" and host != "gpu-box":
        raise ValueError(f"`host: gpu-box` was lost: {host!r}")
    if kind == "reach" and "nas-fleet" not in reach:
        raise ValueError(f"`reach: nas-fleet` was lost: {reach!r}")


TARGETS = {"kanban-body": {"strategy": card, "check": check, "bound_s": 2.0, "guard": False}}
