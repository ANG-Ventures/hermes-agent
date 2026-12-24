# fork-only: upstream AGENTS.md forbids source-reading tests; do not port.
"""Ratchet: no gateway ``async def`` may transitively REACH a blocking network call.

INCIDENT (2026-09-24, Apollo).  Discord ``/model claude-bpx-N/...`` answered
"The application did not respond" (5 ``interaction expired before defer`` in
one night), and the loop logged::

    PHASE=event_loop_blocked platform=discord seconds=10
        site=hermes_cli/urllib_security.py:217 open_credentialed_url

The chain was ten plain-``def`` frames below the coroutine, so neither the
lexical gate (``test_no_sync_syscalls_on_event_loop.py``) nor the atomic-write
reachability gate could see it::

    _handle_model_command                     (async def, gateway/slash_commands.py)
      _finish_switch                          (async def)
        _set_session_model_override           gateway/run.py  <- plain def
          _model_override_is_persistable
            _reresolve_model_override_credentials
              switch_model                    hermes_cli/model_switch.py
                validate_requested_model      hermes_cli/models.py
                  fetch_api_models -> probe_api_models
                    open_credentialed_url -> urllib ... socket.connect   <- 5 s timeout

The fix has two halves, and this module pins both:

  * ``_reresolve_model_override_credentials`` re-resolves a route that was
    ALREADY accepted, so it now calls ``switch_model(probe_catalog=False)`` --
    no live ``GET /v1/models`` probe and no models.dev fetch, ever;
  * the /model and /reset doors call ``_set_session_model_override`` via
    ``asyncio.to_thread`` (the ``/model reset`` door already did), because
    credential resolution itself can still refresh an OAuth token.

SCOPE.  Start nodes are coroutines under ``gateway/`` and ``plugins/platforms/``;
the walk crosses into ``hermes_cli/``, ``agent/``, ``tools/`` and ``run_agent.py``
because that is where every measured chain actually terminates.  Callee
resolution is the shared engine's (same-file, explicit ``from X import name``,
or tree-unique name) -- read ``_loop_atomic_write_reachability.py`` before
changing anything here.

RATCHET.  The graph over-approximates and the tree has pre-existing offenders
(most sit behind OAuth-refresh paths that only fire on an expired token), so
this is a frozen inventory, not a hard zero: a NEW (module, coroutine, sink)
triple fails, and a triple that disappears without the baseline being updated
also fails.  Fix one: offload it (``asyncio.to_thread``) or annotate the
coroutine ``# noqa: network-on-loop <reason>``, then delete its line.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.gateway._loop_atomic_write_reachability import (
    build_index,
    derive_scanned_modules,
    find_onloop_sink_sites,
    ratchet_key,
)

SCAN_ROOTS = (
    "gateway",
    "plugins/platforms",
    "utils",
    "hermes_cli",
    "agent",
    "tools",
    "run_agent.py",
)
START_ROOTS = ("gateway", "plugins/platforms")

# Anything that opens a socket and waits on it on the calling thread.
NETWORK_SINK_NAMES = frozenset({
    "urlopen",
    "open_credentialed_url",
    "create_connection",
})
NETWORK_SINK_DOTTED = frozenset({
    "requests.get",
    "requests.post",
    "requests.put",
    "requests.patch",
    "requests.delete",
    "requests.head",
    "requests.request",
    "httpx.get",
    "httpx.post",
    "httpx.put",
    "httpx.patch",
    "httpx.delete",
    "httpx.request",
    "socket.create_connection",
    "request.urlopen",
})
NOQA_TOKEN = "# noqa: network-on-loop"

MIN_DERIVED_MODULES = 300

# Frozen 2026-09-24 when the gate landed. Pre-existing, NOT endorsed; tracked
# for burn-down on the follow-up card. The two /model coroutines this change
# fixed (_finish_switch, _on_model_selected) and /reset are deliberately absent.
REACHABLE_BASELINE = frozenset({
    # Re-frozen 2026-10-02 (parity sync 2026-10-01, CI5-L3b): upstream split
    # gateway/run.py into run_*.py / slash_commands_*.py and run_agent.py into
    # agent/*_facade.py, so the (module, coroutine) keys moved and the walker --
    # which reports ONE sink per coroutine, first DFS hit -- now terminates the
    # same pre-existing chains at a different sink name (the old
    # `run.py X -> urlopen` rows are the `run_turn.py X -> requests.get`
    # rows below, via resolve_runtime_provider>_get_model_config>
    # _auto_detect_local_model, present on fork/main too). Measured against
    # fork/main c14e059f8f2: 17 sites before, 18 after; none newly reachable.
    # Parity slice 2 (v0.23.0): four rows follow their coroutine out of run_turn.py; two are gone.
    "gateway/run_inbound.py _inbound_model_context_length -> requests.get",
    "gateway/run_startup.py _start_log_startup_environment -> open_credentialed_url",
    "gateway/run_startup.py _start_recover_previous_run -> urlopen",
    "gateway/run_turn_prepare.py _hmwa_check_persisted_route -> requests.get",
    "gateway/run_background.py _run_background_task_inner -> requests.get",
    "gateway/slash_commands_goals.py _handle_refine_command -> requests.get",
    "gateway/slash_commands_login.py _run_login -> urlopen",
    "gateway/slash_commands_status.py _handle_status_command -> requests.get",
    # Parity slice 3 (t_7e1b7b4c): upstream's coroutines. Three are rows above under a new sink or name:
    "gateway/platforms/api_server.py _handle_toolsets -> open_credentialed_url",
    "gateway/slash_commands.py _handle_merge_command -> urlopen",
    "gateway/slash_commands_session.py _run_manual_compression_outcome -> requests.get",
    # Not blocking: the websockets client's own async create_connection, matched by name.
    "gateway/relay/ws_transport.py create_connection -> create_connection",
    # The local-endpoint model probe, only for a config.yaml with a local base_url and no model name.
    "gateway/run_turn_progress.py publish -> requests.get",
    "gateway/session_messaging_picks.py _pick_model -> requests.get",
    "gateway/session_messaging_picks.py apply_chat_pick -> requests.get",
    "gateway/slash_commands.py _handle_footer_command -> requests.get",
})

# Coroutines this change took off the network path. They must stay off it.
FIXED_COROUTINES = (
    "gateway/slash_commands.py _finish_switch ",
    "gateway/slash_commands.py _on_model_selected ",
    "gateway/slash_commands.py _handle_model_command ",
    "gateway/slash_commands.py _handle_reset_command ",
    "gateway/slash_commands.py _reset_session_command ",
)


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _sites(root: Path, modules) -> list[str]:
    return find_onloop_sink_sites(
        root,
        modules,
        sink_names=NETWORK_SINK_NAMES,
        sink_dotted=NETWORK_SINK_DOTTED,
        noqa_token=NOQA_TOKEN,
        start_roots=START_ROOTS,
    )


@pytest.fixture(scope="module", autouse=True)
def _live_index_built_in_setup():
    """Build the live tree's index once, in SETUP: the tests below read the memoized copy.
    20-60 s on a 4-CPU CI slice, outside the per-test wall clock (t_44dcc531)."""
    repo = _repo_root()
    build_index(repo, derive_scanned_modules(repo, SCAN_ROOTS), noqa_token=NOQA_TOKEN)


@pytest.fixture(scope="module")
def live_sites() -> list[str]:
    repo = _repo_root()
    return _sites(repo, derive_scanned_modules(repo, SCAN_ROOTS))


def test_scope_is_derived_and_reaches_the_incident_modules():
    repo = _repo_root()
    modules = derive_scanned_modules(repo, SCAN_ROOTS)
    assert len(modules) >= MIN_DERIVED_MODULES, (
        f"derived only {len(modules)} modules; the import walk is broken and "
        "this gate is vacuously green."
    )
    # Every frame of the 2026-09-24 chain must be in scope.
    for rel in (
        "gateway/slash_commands.py",
        "gateway/run.py",
        "hermes_cli/model_switch.py",
        "hermes_cli/models.py",
        "hermes_cli/urllib_security.py",
    ):
        assert rel in modules, f"{rel} fell out of the derived scan scope"


def test_reachable_network_calls_do_not_grow(live_sites):
    current = {ratchet_key(s) for s in live_sites}
    chains = {ratchet_key(s): s for s in live_sites}
    added = sorted(current - REACHABLE_BASELINE)
    removed = sorted(REACHABLE_BASELINE - current)
    assert not added, (
        "NEW gateway coroutine(s) can now reach a blocking network call. On "
        "2026-09-24 this class held the Discord loop for 10 s per /model and "
        "expired every slash interaction queued behind it.\n"
        "Offload the call (asyncio.to_thread) or, if it is genuinely "
        "loop-safe, annotate the coroutine `# noqa: network-on-loop <reason>`.\n"
        + "\n".join(f"  {chains[a]}" for a in added)
    )
    assert not removed, (
        "Baseline pair(s) no longer reachable -- good. Delete them from "
        "REACHABLE_BASELINE so the ratchet keeps them gone:\n"
        + "\n".join(f"  {r}" for r in removed)
    )


def test_the_model_switch_doors_never_reach_the_network(live_sites):
    live = [s for s in live_sites if s.startswith(FIXED_COROUTINES)]
    assert not live, (
        "a /model or /reset door reaches a blocking network call on the loop "
        "again (the 2026-09-24 'application did not respond' chain):\n"
        + "\n".join(f"  {s}" for s in live)
    )
    leaked = [k for k in REACHABLE_BASELINE if k.startswith(FIXED_COROUTINES)]
    assert not leaked, f"a fixed door was absorbed into the baseline: {leaked}"


def test_compression_never_runs_on_the_loop():
    """No gateway coroutine may call ``AIAgent._compress_context`` on the loop.

    ``_compress_context`` reaches ``requests.get`` through
    ``resolve_compression_fallback_route > _select_main_fallback_entry >
    _candidate_context_window > get_model_context_length >
    fetch_model_metadata`` (plus the summary LLM call itself). Both gateway
    call sites -- /compress and session hygiene -- hop to a worker thread;
    /compress does it through ``_run_in_executor_with_context``, which the
    walker must recognize as an offload or it reports the hop as on-loop.
    """
    repo = _repo_root()
    modules = derive_scanned_modules(repo, SCAN_ROOTS)
    sites = find_onloop_sink_sites(
        repo,
        modules,
        sink_names={"_compress_context"},
        sink_dotted=(),
        noqa_token=NOQA_TOKEN,
        start_roots=START_ROOTS,
    )
    assert not sites, (
        "a gateway coroutine calls _compress_context on the event loop; it "
        "reaches fetch_model_metadata -> requests.get. Offload it "
        "(asyncio.to_thread / self._run_in_executor_with_context):\n"
        + "\n".join(f"  {s}" for s in sites)
    )


def test_compress_context_still_reaches_the_metadata_fetch():
    """Non-vacuity for the test above: the sink chain it guards is real."""
    from collections import defaultdict

    from tests.gateway._loop_atomic_write_reachability import _search

    repo = _repo_root()
    index = build_index(repo, derive_scanned_modules(repo, SCAN_ROOTS), noqa_token=NOQA_TOKEN)
    by_name = defaultdict(list)
    for key in index:
        by_name[key[1]].append(key)
    # Two hops: since v0.23.0 the whole chain is longer than the walker's depth cap.
    assert _search(
        ("agent/compression_facade.py", "_compress_context"), index, by_name, ({"compress_context"}, set())
    ), "_compress_context no longer runs compress_context"
    assert _search(
        ("agent/conversation_compression.py", "compress_context"),
        index,
        by_name,
        (NETWORK_SINK_NAMES, NETWORK_SINK_DOTTED),
    ), "compress_context no longer reaches a network sink"


def _reresolve_switch_model_calls(src: str) -> list:
    import ast

    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "_reresolve_model_override_credentials":
            return [
                c for c in ast.walk(node)
                if isinstance(c, ast.Call)
                and isinstance(c.func, ast.Name)
                and c.func.id == "switch_model"
            ]
    raise AssertionError("_reresolve_model_override_credentials not found")


def _passes_probe_off(call) -> bool:
    import ast

    return any(
        kw.arg == "probe_catalog"
        and isinstance(kw.value, ast.Constant)
        and kw.value.value is False
        for kw in call.keywords
    )


def test_reresolve_calls_switch_model_with_the_probe_off():
    """The re-resolution helper must never run the live catalog probe.

    It is reached on the loop from paths no ``to_thread`` at the /model door
    covers -- the lazy rehydrate inside ``_resolve_session_agent_runtime``
    (every inbound message after a restart) and ``/reset``'s route restore.
    The reachability walk is name-based and cannot see a kwarg, so the
    contract is pinned at the call site.
    """
    src = (_repo_root() / "gateway" / "run.py").read_text(encoding="utf-8")
    calls = _reresolve_switch_model_calls(src)
    assert calls, "_reresolve_model_override_credentials no longer calls switch_model"
    bad = [c.lineno for c in calls if not _passes_probe_off(c)]
    assert not bad, (
        "_reresolve_model_override_credentials calls switch_model without "
        f"probe_catalog=False at gateway/run.py:{bad} -- that is the 2026-09-24 "
        "sync GET /v1/models on the event loop."
    )


def test_arm_reresolve_kwarg_pin_bites():
    src = "\n".join([
        "def _reresolve_model_override_credentials(self, identity):",
        "    return switch_model(raw_input='m', current_provider='p')",
    ])
    calls = _reresolve_switch_model_calls(src)
    assert calls and not _passes_probe_off(calls[0])


def test_switch_model_probe_off_opens_no_socket(monkeypatch):
    """Behavioral: ``switch_model(probe_catalog=False)`` does no network I/O.

    Every socket connect raises; with the probe on, the same call reaches the
    catalog probe (asserted, so this arm is not vacuous).
    """
    import socket

    from hermes_cli import model_switch
    from hermes_cli import models_validate as models

    attempts: list = []

    def _no_network(*args, **kwargs):
        attempts.append(args[:1])
        raise OSError("network disabled in test")

    # models.dev: production always has a (possibly stale) disk cache, and
    # fetch_models_dev serves it without a foreground fetch (stage 3). A temp
    # HERMES_HOME has none, which would make get_label() do the one-time
    # cold-start download -- not the defect under test. Pin the served state.
    import agent.models_dev as _mdev

    monkeypatch.setattr(_mdev, "fetch_models_dev", lambda *a, **k: {})
    monkeypatch.setattr(socket, "create_connection", _no_network)
    monkeypatch.setattr(socket.socket, "connect", lambda self, addr: _no_network(addr))

    probed: list = []
    real_validate = models.validate_requested_model

    def _spy_validate(*args, **kwargs):
        probed.append(args[:2])
        return real_validate(*args, **kwargs)

    monkeypatch.setattr(models, "validate_requested_model", _spy_validate)

    user_providers = {
        "local-test": {
            "name": "local-test",
            "base_url": "http://127.0.0.1:9/v1",
            "api_key": "sk-test",
            "models": {"m-1": {}},
        }
    }
    kwargs = dict(
        raw_input="m-1",
        current_provider="local-test",
        current_model="m-1",
        explicit_provider="local-test",
        user_providers=user_providers,
        custom_providers=[],
    )

    model_switch.switch_model(**kwargs, probe_catalog=False)
    assert probed == [], "probe_catalog=False still ran validate_requested_model"
    assert attempts == [], f"probe_catalog=False opened a socket: {attempts}"

    model_switch.switch_model(**kwargs)
    assert probed, "arm is vacuous: the default path never reached the probe"


# ---------------------------------------------------------------------------
# Mutation arms.
# ---------------------------------------------------------------------------


def _write_tree(tmp_path: Path, files: dict) -> Path:
    for rel, body in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
    return tmp_path


_INCIDENT_SHAPE = {
    "hermes_cli/__init__.py": "",
    "hermes_cli/sec.py": "\n".join([
        "import urllib.request",
        "",
        "def open_credentialed_url(req, timeout):",
        "    return urllib.request.urlopen(req, timeout=timeout)",
        "",
    ]),
    "hermes_cli/switch.py": "\n".join([
        "from hermes_cli.sec import open_credentialed_url",
        "",
        "def validate_requested_model(m):",
        "    return open_credentialed_url(m, 5)",
        "",
        "def switch_model(m):",
        "    return validate_requested_model(m)",
        "",
        # A same-named def elsewhere, so only the explicit import resolves it.
        "",
    ]),
    "agent/__init__.py": "",
    "agent/other.py": "def switch_model(m):\n    return m\n",
    "gateway/__init__.py": "",
    "gateway/run.py": "\n".join([
        "class Runner:",
        "    def _reresolve(self, ident):",
        "        from hermes_cli.switch import switch_model",
        "        return switch_model(ident)",
        "",
        "    def _set_override(self, key, ov):",
        "        self._reresolve(ov)",
        "",
        "    async def _handle_model_command(self, event):",
        "        self._set_override('k', {})",
        "",
    ]),
}


def test_arm_the_incident_shape_is_red(tmp_path):
    """RED: the real 2026-09-24 shape -- coroutine -> 3 plain defs -> cross-module
    import -> urllib.  ``switch_model`` is defined twice, so only the explicit
    ``from hermes_cli.switch import switch_model`` resolution can see it."""
    root = _write_tree(tmp_path, _INCIDENT_SHAPE)
    mods = [k for k in _INCIDENT_SHAPE if k.endswith(".py")]
    sites = _sites(root, mods)
    assert len(sites) == 1, sites
    assert sites[0].startswith("gateway/run.py _handle_model_command -> "), sites
    assert "switch_model" in sites[0] and "_reresolve" in sites[0], sites


def test_arm_to_thread_offload_is_green(tmp_path):
    files = dict(_INCIDENT_SHAPE)
    files["gateway/run.py"] = files["gateway/run.py"].replace(
        "        self._set_override('k', {})",
        "        import asyncio\n        await asyncio.to_thread(self._set_override, 'k', {})",
    )
    root = _write_tree(tmp_path, files)
    assert _sites(root, [k for k in files if k.endswith(".py")]) == []


def test_arm_context_executor_offload_is_green(tmp_path):
    """The gateway's contextvar-preserving executor hop is an offload."""
    files = dict(_INCIDENT_SHAPE)
    files["gateway/run.py"] = files["gateway/run.py"].replace(
        "        self._set_override('k', {})",
        "        await self._run_in_executor_with_context(\n"
        "            lambda: self._set_override('k', {})\n"
        "        )",
    )
    root = _write_tree(tmp_path, files)
    assert _sites(root, [k for k in files if k.endswith(".py")]) == []


def test_offload_helpers_really_hop_to_an_executor():
    """Each gateway helper the walker treats as an offload must end in
    ``run_in_executor`` (directly or via another listed helper), so the
    offload list cannot silently exempt an on-loop call."""
    import ast

    from tests.gateway._loop_atomic_write_reachability import _OFFLOAD_ATTRS

    helpers = sorted(_OFFLOAD_ATTRS - {"to_thread", "run_in_executor"})
    assert helpers, "no gateway offload helpers registered"
    tree = ast.parse((_repo_root() / "gateway" / "run.py").read_text(encoding="utf-8"))
    defs = {
        n.name: n
        for n in ast.walk(tree)
        if isinstance(n, ast.AsyncFunctionDef) and n.name in helpers
    }
    for name in helpers:
        assert name in defs, f"offload helper {name} is not an async def in gateway/run.py"
        awaited = {
            getattr(c.value.func, "attr", None) or getattr(c.value.func, "id", None)
            for c in ast.walk(defs[name])
            if isinstance(c, ast.Await) and isinstance(c.value, ast.Call)
        }
        assert awaited & ((_OFFLOAD_ATTRS | {"run_pool_io"}) - {name}), (
            f"{name} no longer awaits an executor hop; remove it from _OFFLOAD_ATTRS"
        )
    pool_io = ast.parse((_repo_root() / "gateway" / "turn_setup_io.py").read_text(encoding="utf-8"))
    hop = next(n for n in pool_io.body if isinstance(n, ast.FunctionDef) and n.name == "run_pool_io")
    assert "run_in_executor(" in ast.unparse(hop)


def test_arm_bare_noqa_is_not_an_exemption(tmp_path):
    files = dict(_INCIDENT_SHAPE)
    files["gateway/run.py"] = files["gateway/run.py"].replace(
        "    async def _handle_model_command(self, event):",
        "    async def _handle_model_command(self, event):  # noqa: network-on-loop",
    )
    root = _write_tree(tmp_path, files)
    assert len(_sites(root, [k for k in files if k.endswith(".py")])) == 1
    files["gateway/run.py"] = files["gateway/run.py"].replace(
        "# noqa: network-on-loop", "# noqa: network-on-loop cached, never cold"
    )
    root = _write_tree(tmp_path, files)
    assert _sites(root, [k for k in files if k.endswith(".py")]) == []


def test_index_is_populated():
    repo = _repo_root()
    index = build_index(repo, derive_scanned_modules(repo, SCAN_ROOTS), noqa_token=NOQA_TOKEN)
    assert len(index) >= 5000, f"indexed only {len(index)} functions"


def test_nested_def_is_charged_only_where_it_runs(tmp_path):
    """t_e9ca7d13 (#82 burn-down): a nested def's body was charged to the
    enclosing coroutine even when the def only ran via asyncio.to_thread /
    run_in_executor (stop -> requests.delete, relay download -> urlopen).
    A nested def called directly, or scheduled onto the loop by reference,
    still counts."""
    pkg = tmp_path / "gateway"
    pkg.mkdir()
    (pkg / "x.py").write_text(
        "import asyncio\n"
        "import urllib.request\n"
        "async def offloaded():\n"
        "    def _inner():\n"
        "        urllib.request.urlopen('u')\n"
        "    await asyncio.to_thread(_inner)\n"
        "async def direct():\n"
        "    def _inner2():\n"
        "        urllib.request.urlopen('u')\n"
        "    _inner2()\n"
        "async def scheduled():\n"
        "    def _cb():\n"
        "        urllib.request.urlopen('u')\n"
        "    asyncio.get_running_loop().call_soon(_cb)\n",
        encoding="utf-8",
    )
    sites = find_onloop_sink_sites(
        tmp_path, ["gateway/x.py"], sink_names=NETWORK_SINK_NAMES,
        sink_dotted=NETWORK_SINK_DOTTED, noqa_token=NOQA_TOKEN, start_roots=("gateway",),
    )
    starts = {s.split(" ")[1] for s in sites}
    assert starts == {"direct", "scheduled"}, sites
