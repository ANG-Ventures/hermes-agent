"""Behavior contract for the provider-registry generation seam.

``hermes_cli.provider_seam`` binds the provider registry containers to
copy-on-write facades at their definition sites and swaps multi-container
publications in one generation reference. These tests pin the contract the
hot-registration plugin and the fleet reader gate rely on (registry-pins v0.2
spec §5.3 / §5.7 layer 1, t1–t7), plus the Phase-1 extras: idempotency,
sparse/high N, collision ownership, both boot orders, refresh-depth cleanup,
the lazy auto-extend through the facade, the per-generation providers-list
memo, event-loop latency under a parked publisher, and the cold reader.

No test reads source files; every assertion exercises the real modules.
"""

from __future__ import annotations

import asyncio
import collections
import contextvars
import copy
import json
import os
import pickle
import platform
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

import providers
import hermes_cli.auth  # noqa: F401  (registers PROVIDER_REGISTRY)
import hermes_cli.models as models
import hermes_cli.providers as cli_providers
from hermes_cli import provider_seam
from hermes_cli.auth import ProviderConfig
from hermes_cli.provider_seam import GuardedDict, GuardedList, GuardedSet
from providers import ProviderProfile

REPO_ROOT = Path(__file__).resolve().parents[1]
_OVERLAYS = next(n for n, o in provider_seam.FACADES.items() if provider_seam.owner_of(n) == "hermes_cli.providers")
_OVERLAY_TYPE = type(next(iter(getattr(cli_providers, _OVERLAYS).values())))

# The nine containers the seam must own (the spec's tenth, the provider-list
# cache, is the per-generation ``providers_list`` memo).
EXPECTED = {
    "_REGISTRY": "providers",
    "_ALIASES": "providers",
    "PROVIDER_REGISTRY": "hermes_cli.auth",
    "_PROVIDER_MODELS": "hermes_cli.models",
    "CANONICAL_PROVIDERS": "hermes_cli.models",
    "_PROVIDER_LABELS": "hermes_cli.models",
    "_PROVIDER_ALIASES": "hermes_cli.models",
    "_KNOWN_PROVIDER_NAMES": "hermes_cli.models",
    _OVERLAYS: "hermes_cli.providers",
}


@pytest.fixture(autouse=True)
def _seam_isolation():
    models.CANONICAL_PROVIDERS[0]  # latch the lazy auto-extend before saving
    generation = provider_seam.current()
    facades = dict(provider_seam.FACADES)
    callbacks = list(provider_seam._refresh_callbacks)
    yield
    provider_seam._late_answers.clear()
    provider_seam._park = None
    provider_seam._refresh_callbacks[:] = callbacks
    for name in set(provider_seam.FACADES) - set(facades):
        provider_seam.FACADES.pop(name)
    provider_seam._restore(generation)


def _delta(name: str) -> dict:
    """One pin's full seven-surface publication + parser membership."""
    return {
        "_REGISTRY": {name: ProviderProfile(name=name, aliases=(f"{name}-alias",))},
        "_ALIASES": {f"{name}-alias": name},
        "PROVIDER_REGISTRY": {name: ProviderConfig(id=name, name=name, auth_type="api_key")},
        "_PROVIDER_MODELS": {name: ["model-a"]},
        "CANONICAL_PROVIDERS": [models.ProviderEntry(name, name, f"{name} (direct API)")],
        "_PROVIDER_LABELS": {name: name},
        "_PROVIDER_ALIASES": {f"{name}-alias": name},
        "_KNOWN_PROVIDER_NAMES": {name, f"{name}-alias"},
        _OVERLAYS: {name: _OVERLAY_TYPE(transport="openai_chat")},
        "committed": {"test-lane": {name}},
    }


def _surfaces(g, name: str) -> dict:
    return {
        "_REGISTRY": name in g._REGISTRY,
        "_ALIASES": f"{name}-alias" in g._ALIASES,
        "PROVIDER_REGISTRY": name in g.PROVIDER_REGISTRY,
        "_PROVIDER_MODELS": name in g._PROVIDER_MODELS,
        "CANONICAL_PROVIDERS": any(e.slug == name for e in g.CANONICAL_PROVIDERS),
        "_PROVIDER_LABELS": name in g._PROVIDER_LABELS,
        "_PROVIDER_ALIASES": f"{name}-alias" in g._PROVIDER_ALIASES,
        "_KNOWN_PROVIDER_NAMES": name in g._KNOWN_PROVIDER_NAMES,
        _OVERLAYS: name in g[_OVERLAYS],
        "committed": name in g.committed.get("test-lane", ()),
    }


class _CountingLock:
    """Stand-in for the seam RLock that counts acquisitions per thread."""

    def __init__(self):
        self._lock = threading.RLock()
        self.acquired = collections.Counter()
        self.watch = None
        self.watched_attempt = threading.Event()

    def __enter__(self):
        ident = threading.get_ident()
        self.acquired[ident] += 1
        if ident == self.watch:
            self.watched_attempt.set()
        self._lock.acquire()
        return self

    def __exit__(self, *exc):
        self._lock.release()


def _park_thread(ident_holder: dict, stage: str, parked: threading.Event, release: threading.Event):
    def park(at: str) -> None:
        if at == stage and threading.get_ident() == ident_holder.get("ident"):
            parked.set()
            assert release.wait(30), "test never released the parked publisher"

    return park


def _run_child(code: str) -> str:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    proc = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return proc.stdout


# ---------------------------------------------------------------------------
# t1 — every container is its module's facade
# ---------------------------------------------------------------------------

def test_t1_every_container_is_bound_to_its_facade():
    missing = sorted(set(EXPECTED) - set(provider_seam.FACADES))
    assert not missing, f"containers not bound to a seam facade: {missing}"
    for name, owner in EXPECTED.items():
        assert provider_seam.owner_of(name) == owner, name
    for name, facade in provider_seam.FACADES.items():
        module = sys.modules[provider_seam.owner_of(name)]
        assert getattr(module, name) is facade, f"{provider_seam.owner_of(name)}.{name} is not its facade"


# ---------------------------------------------------------------------------
# t2 — copy-on-write
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_t2_facade_write_leaves_bound_snapshot_unchanged(name):
    facade = provider_seam.FACADES[name]
    before = provider_seam.snapshot()
    marker = "__seam_t2__"
    if isinstance(facade, dict):
        facade[marker] = object()
    elif isinstance(facade, list):
        facade.append(models.ProviderEntry(marker, marker, marker))
    else:
        facade.add(marker)
    after = provider_seam.current()
    assert after is not before
    held = before[name]
    now = after[name]
    has = (lambda c: any(getattr(e, "slug", None) == marker for e in c)) if isinstance(facade, list) else (lambda c: marker in c)
    assert not has(held)
    assert has(now)


# ---------------------------------------------------------------------------
# t3 / t4 — whole-or-absent publication; re-entrant owner-thread read
# ---------------------------------------------------------------------------

def test_t3_parked_publication_is_whole_before_then_whole_after():
    name = "seam-t3"
    parked, release = threading.Event(), threading.Event()
    holder: dict = {}
    provider_seam._park = _park_thread(holder, "swap", parked, release)

    def publisher():
        holder["ident"] = threading.get_ident()
        provider_seam.publish(_delta(name))

    errors: list = []
    seen: list = []

    def read(iterations: int):
        for _ in range(iterations):
            try:
                for facade in provider_seam.FACADES.values():
                    for _item in facade:
                        pass
                g = provider_seam.snapshot()
                seen.append(frozenset(v for v in _surfaces(g, name).values()))
            except Exception as exc:  # pragma: no cover - failure path
                errors.append(exc)

    pub = threading.Thread(target=publisher)
    pub.start()
    assert parked.wait(30)
    reader = threading.Thread(target=read, args=(5000,))
    reader.start()
    reader.join(60)
    # FleetReview #90: a reader still running (or one that saw nothing) made
    # the all() below vacuous.
    assert not reader.is_alive(), "reader did not finish within 60 s"
    assert len(seen) == 5000, len(seen)
    assert all(s == {False} for s in seen), "a surface of the parked pin leaked before the swap"
    release.set()
    pub.join(30)
    seen.clear()
    read(5000)
    assert not errors, errors
    assert all(s == {True} for s in seen), "a surface of the pin is missing after the swap"


def test_t4_reentrant_owner_thread_read_sees_committed_generation():
    name = "seam-t4"
    observed: dict = {}

    def park(stage: str) -> None:
        if stage == "swap":
            observed["surfaces"] = _surfaces(provider_seam.snapshot(), name)
            observed["facade"] = name in models._PROVIDER_LABELS

    provider_seam._park = park
    g = provider_seam.publish(_delta(name))
    assert set(observed["surfaces"].values()) == {False}
    assert observed["facade"] is False
    assert set(_surfaces(g, name).values()) == {True}


# ---------------------------------------------------------------------------
# t5 — the base-class bypass reads the same content, never empty
# ---------------------------------------------------------------------------

def test_t5_bypass_returns_same_content_and_held_base_iterator_is_loud():
    registry = hermes_cli.auth.PROVIDER_REGISTRY
    len(registry)  # the first facade read of a process fills the storage the bypass reads
    assert list(dict.items(registry)) == list(registry.items())
    assert dict.__len__(registry) == len(registry) > 0
    canonical = models.CANONICAL_PROVIDERS
    assert list(list.__iter__(canonical)) == list(canonical)

    held = dict.__iter__(registry)
    next(held)
    provider_seam.publish({"PROVIDER_REGISTRY": {"seam-t5": ProviderConfig(id="seam-t5", name="t5", auth_type="api_key")}})
    with pytest.raises(RuntimeError):
        list(held)


def _describe(value) -> str:
    try:
        return repr(value)
    except Exception as exc:  # a half-built facade copy cannot even repr itself
        return f"<{type(value).__name__}: repr raised {type(exc).__name__}>"


# ---------------------------------------------------------------------------
# t6 — C-consumer matrix, AFTER a publish and an overwriting facade write
# ---------------------------------------------------------------------------

_seam_t6_dict = None
_seam_t6_list = None


def test_t6_c_consumer_matrix_after_publish_and_overwrite():
    global _seam_t6_dict, _seam_t6_list
    _seam_t6_dict = d = GuardedDict(__name__, "_seam_t6_dict", {"a": 1, "b": 2})
    _seam_t6_list = l = GuardedList(__name__, "_seam_t6_list", ["x", "y"])
    provider_seam.publish({"_seam_t6_dict": {"c": 3}, "_seam_t6_list": ["z"]})
    d["a"] = 10  # overwrite an existing key through the facade
    DATA = {"a": 10, "b": 2, "c": 3}
    LDATA = ["x", "y", "z"]
    PLAIN = {dict, list}

    checks = {
        "json.dumps(dict) [C encoder]": (lambda: json.loads(json.dumps(d)), DATA),
        "json.dumps(dict, indent)": (lambda: json.loads(json.dumps(d, indent=1)), DATA),
        "json.dumps(dict, sort_keys)": (lambda: json.loads(json.dumps(d, sort_keys=True)), DATA),
        "dict(x)": (lambda: dict(d), DATA),
        "{**x}": (lambda: {**d}, DATA),
        "f(**x)": (lambda: (lambda **kw: kw)(**d), DATA),
        "len": (lambda: len(d), 3),
        "bool": (lambda: bool(d), True),
        "in": (lambda: "c" in d, True),
        "x == DATA": (lambda: d == DATA, True),
        "DATA == x": (lambda: DATA == d, True),
        "list(x)": (lambda: list(d), list(DATA)),
        "sorted(x)": (lambda: sorted(d), sorted(DATA)),
        "for k in x": (lambda: [k for k in d], list(DATA)),
        "copy.copy": (lambda: (type(copy.copy(d)) in PLAIN, copy.copy(d)), (True, DATA)),
        "copy.deepcopy": (lambda: (type(copy.deepcopy(d)) in PLAIN, copy.deepcopy(d)), (True, DATA)),
        "pickle rt": (lambda: (type(pickle.loads(pickle.dumps(d))) in PLAIN, pickle.loads(pickle.dumps(d))), (True, DATA)),
        "x.items() list": (lambda: list(d.items()), list(DATA.items())),
        "dict.items(x) [bypass]": (lambda: list(dict.items(d)), list(DATA.items())),
        "dict.__len__(x) [bypass]": (lambda: dict.__len__(d), 3),
        "str(x)": (lambda: str(d), str(DATA)),
        "json.dumps(list) [C]": (lambda: json.loads(json.dumps(l)), LDATA),
        "json.dumps(list, indent)": (lambda: json.loads(json.dumps(l, indent=1)), LDATA),
        "''.join(list)": (lambda: "".join(l), "xyz"),
        "list + []": (lambda: l + [], LDATA),
        "[] + list": (lambda: [] + l, LDATA),
        "list * 1": (lambda: l * 1, LDATA),
        "list(x)[list]": (lambda: list(l), LDATA),
        "tuple(x)": (lambda: tuple(l), tuple(LDATA)),
        "x[0]": (lambda: l[0], "x"),
        "x[0:1]": (lambda: (type(l[0:1]), l[0:1]), (list, ["x"])),
        "sorted(list)": (lambda: sorted(l), sorted(LDATA)),
        "list == LDATA": (lambda: l == LDATA, True),
        "LDATA == list": (lambda: LDATA == l, True),
        "copy.copy(list)": (lambda: (type(copy.copy(l)) in PLAIN, copy.copy(l)), (True, LDATA)),
        "copy.deepcopy(list)": (lambda: (type(copy.deepcopy(l)) in PLAIN, copy.deepcopy(l)), (True, LDATA)),
        "pickle rt list": (lambda: (type(pickle.loads(pickle.dumps(l))) in PLAIN, pickle.loads(pickle.dumps(l))), (True, LDATA)),
        "enumerate": (lambda: [i for i, _ in enumerate(l)], [0, 1, 2]),
        "any/all": (lambda: (any(l), all(l)), (True, True)),
        "list.__iter__(x) [bypass]": (lambda: list(list.__iter__(l)), LDATA),
        "x in list": (lambda: "z" in l, True),
        "*x unpack": (lambda: [*l], LDATA),
        "f(*x)": (lambda: (lambda *a: list(a))(*l), LDATA),
        "min/max": (lambda: (min(l), max(l)), ("x", "z")),
    }
    failures = {}
    for label, (fn, expect) in checks.items():
        try:
            got = fn()
        except Exception as exc:
            got = f"{type(exc).__name__}: {exc}"
        if got != expect:
            failures[label] = _describe(got)
    print(f"t6 matrix: {len(checks)} checks on python {platform.python_version()}")
    assert not failures, f"C-consumer checks that did not see the data: {failures}"


# ---------------------------------------------------------------------------
# t7 — lost update: the compare-and-swap re-derives
# ---------------------------------------------------------------------------

_seam_t7 = None


def test_t7_second_writer_rederives_and_both_additions_survive():
    global _seam_t7
    _seam_t7 = facade = GuardedDict(__name__, "_seam_t7", {"base": 0})
    parked, release = threading.Event(), threading.Event()
    holder: dict = {}
    provider_seam._park = _park_thread(holder, "build", parked, release)

    def writer_a():
        holder["ident"] = threading.get_ident()
        facade["from_a"] = 1

    a = threading.Thread(target=writer_a)
    a.start()
    assert parked.wait(30)  # A built its plan from the shared base and is parked
    facade["from_b"] = 2  # B commits in between
    release.set()
    a.join(30)
    committed = dict(provider_seam.current()["_seam_t7"])
    assert committed == {"base": 0, "from_a": 1, "from_b": 2}
    assert dict(dict.items(facade)) == committed  # the mirror agrees


# ---------------------------------------------------------------------------
# Publication semantics
# ---------------------------------------------------------------------------

def test_publish_is_idempotent_per_committed_name():
    first = provider_seam.publish(_delta("seam-idem"))
    again = provider_seam.publish(_delta("seam-idem"))
    assert again is first
    assert provider_seam.current() is first


@pytest.mark.parametrize("names", [
    ["seam-pin-1", "seam-pin-7", "seam-pin-200"],
    [f"seam-high-{i}" for i in range(300)],
])
def test_sparse_and_high_n_each_publish_their_own_generation(names):
    generations = [provider_seam.publish(_delta(n)) for n in names]
    assert len({id(g) for g in generations}) == len(names)
    g = provider_seam.snapshot()
    assert set(names) <= g.committed["test-lane"]
    for n in names:
        assert set(_surfaces(g, n).values()) == {True}, n


def test_collision_with_a_foreign_owner_is_rejected_whole():
    existing = next(iter(hermes_cli.auth.PROVIDER_REGISTRY))
    before = provider_seam.current()
    delta = _delta("seam-collide")
    delta["PROVIDER_REGISTRY"][existing] = ProviderConfig(id=existing, name="impostor", auth_type="api_key")
    with pytest.raises(provider_seam.SeamCollision):
        provider_seam.publish(delta)
    assert provider_seam.current() is before
    assert set(_surfaces(before, "seam-collide").values()) == {False}


def test_removal_methods_raise_and_copies_are_plain():
    registry = hermes_cli.auth.PROVIDER_REGISTRY
    key = next(iter(registry))
    for op in (lambda: registry.pop(key), lambda: registry.clear(), lambda: registry.__delitem__(key)):
        with pytest.raises(TypeError):
            op()
    with pytest.raises(TypeError):
        models.CANONICAL_PROVIDERS.remove(models.CANONICAL_PROVIDERS[0])
    assert key in registry
    assert type(copy.copy(registry)) is dict
    assert type(copy.deepcopy(models._KNOWN_PROVIDER_NAMES)) is set
    known = models._KNOWN_PROVIDER_NAMES
    assert set() | known == set(known) == known | set()
    assert type(known | set()) is set


# ---------------------------------------------------------------------------
# Refresh callbacks
# ---------------------------------------------------------------------------

def test_refresh_same_thread_reentry_is_noop_and_depth_resets_after_failure():
    calls: list = []

    def cb(reason, name):
        calls.append((reason, name))
        provider_seam.refresh("typed", "nested")  # re-entry: skipped
        if name == "boom":
            raise RuntimeError("callback failure")

    provider_seam.register_refresh(cb)
    provider_seam.register_refresh(cb)  # idempotent
    provider_seam.refresh("request", "boom")
    provider_seam.refresh("picker")
    assert calls == [("request", "boom"), ("picker", None)]
    with pytest.raises(ValueError):
        provider_seam.refresh("sideways")


def test_refresh_triggers_run_before_recognition():
    seen: list = []
    provider_seam.register_refresh(lambda reason, name: seen.append((reason, name)))
    models.parse_model_input("seam-typed:some-model", "openrouter")
    assert ("typed", "seam-typed") in seen

    from hermes_cli.model_switch import resolve_startup_model_arg
    from hermes_cli.provider_catalog import provider_catalog

    resolve_startup_model_arg("seam-startup:some-model", "openrouter")
    assert ("typed", "seam-startup") in seen
    provider_catalog()
    assert ("picker", None) in seen


def test_bare_typed_token_is_the_refresh_candidate():
    # t_4a40af74: `/model claude-apx-N` / `-m claude-apx-N` (no separator) must hand the
    # bare token to the callback, or a newly configured provider is never hot-registered.
    seen: list = []
    provider_seam.register_refresh(lambda reason, name: seen.append((reason, name)))

    from hermes_cli.model_switch import resolve_startup_model_arg, switch_model

    resolve_startup_model_arg("  seam-bare-startup  ", "openrouter")
    assert ("typed", "seam-bare-startup") in seen
    try:
        switch_model("seam-bare-switch", "openrouter", "x", probe_catalog=False)
    except Exception:  # noqa: BLE001 — only the refresh ordering is under test
        pass
    assert ("typed", "seam-bare-switch") in seen
    # explicit --provider still wins over the bare model token
    seen.clear()
    try:
        switch_model("some-model", "openrouter", "x", explicit_provider="seam-explicit",
                     probe_catalog=False)
    except Exception:  # noqa: BLE001
        pass
    assert ("typed", "seam-explicit") in seen
    assert ("typed", "some-model") not in seen


def test_refresh_returns_the_first_refusal_and_skips_a_failing_callback():
    # t_f1cd7951: a callback may name a typed provider it will not serve.
    provider_seam.register_refresh(lambda reason, name: None)
    assert provider_seam.refresh("typed", "seam-nobody") is None

    def boom(reason, name):
        raise RuntimeError("callback failure")

    provider_seam.register_refresh(boom)
    provider_seam.register_refresh(lambda reason, name: "  " if name == "seam-refused" else None)
    provider_seam.register_refresh(lambda reason, name: "no row declares it" if name == "seam-refused" else None)
    provider_seam.register_refresh(lambda reason, name: "second" if name == "seam-refused" else None)
    assert provider_seam.refresh("typed", "seam-refused") == "no row declares it"
    assert provider_seam.refresh("typed", "seam-other") is None


def test_refresh_on_a_loop_thread_serves_the_cached_table_while_a_stat_stalls(monkeypatch):
    # t_105248c9: a callback's file stat took 30 s under disk load and froze the gateway's event loop.
    stat_s, release, calls, gaps = 5.0, threading.Event(), [], []

    def slow_stat(reason, name):
        calls.append((name, threading.current_thread()))
        release.wait(stat_s)
        release.set()

    provider_seam.register_refresh(slow_stat)

    async def scenario():
        loop = asyncio.get_running_loop()
        # One dispatcher tick resolves many routes: only the first may wait at all.
        for i in range(40):
            began = loop.time()
            answered = loop.create_future()
            loop.call_soon(answered.set_result, None)
            assert provider_seam.refresh("typed", f"seam-stalled-{i}") is provider_seam.UNANSWERED
            await answered
            gaps.append(loop.time() - began)

    try:
        asyncio.run(scenario())
    finally:
        release.set()
        for _name, thread in calls:
            if thread is not threading.main_thread():
                thread.join(10)
    assert sum(gaps) < stat_s / 2
    assert [name for name, _thread in calls] == ["seam-stalled-0"]
    # The stalled pass is over: the next lookup refreshes again.
    monkeypatch.setattr(provider_seam, "_LOOP_WAIT_S", 30.0)
    asyncio.run(_refresh_in_loop("seam-after"))
    assert calls[-1][0] == "seam-after"


async def _refresh_in_loop(name):
    return provider_seam.refresh("typed", name)


def test_refresh_on_a_loop_thread_keeps_the_refusal_and_the_callers_context(monkeypatch):
    monkeypatch.setattr(provider_seam, "_LOOP_WAIT_S", 30.0)  # a loaded runner must not decide this test
    home = contextvars.ContextVar("seam-home", default="launch")
    seen: list = []

    def cb(reason, name):
        seen.append(home.get())
        return "no row declares it"

    provider_seam.register_refresh(cb)
    token = home.set("bound-profile")
    try:
        assert asyncio.run(_refresh_in_loop("seam-refused")) == "no row declares it"
    finally:
        home.reset(token)
    assert seen == ["bound-profile"]


def test_switch_model_refuses_a_typed_name_a_plugin_refuses():
    # t_f1cd7951: `/model claude-alx-0` (grammar-legal, undeclared) used to "succeed" as a model
    # id on the current provider. A refusal from the refresh callback must stop the switch,
    # bare or provider-qualified, before any routing.
    from hermes_cli.model_switch import switch_model

    provider_seam.register_refresh(
        lambda reason, name: "no row declares this face" if name == "seam-undeclared-0" else None)
    for raw in ("seam-undeclared-0", "seam-undeclared-0/some-model"):
        res = switch_model(raw, "openrouter", "x", probe_catalog=False)
        assert res.success is False, raw
        assert "seam-undeclared-0" in res.error_message and "no row declares this face" in res.error_message
        assert "No model switch was made" in res.error_message
    res = switch_model("some-model", "openrouter", "x", explicit_provider="seam-undeclared-0",
                       probe_catalog=False)
    assert res.success is False and "no row declares this face" in res.error_message


def _late_refusal(monkeypatch, read_s, wait_s):
    """A plugin that refuses ``seam-undeclared-0`` after a ``read_s`` file read; returns the event that ends a read."""
    release = threading.Event()

    def cb(reason, name):
        release.wait(read_s)
        return "no row declares this face" if name == "seam-undeclared-0" else None

    provider_seam.register_refresh(cb)
    monkeypatch.setattr(provider_seam, "_LOOP_WAIT_S", wait_s)
    return release


def _drain_refresh():
    for thread in threading.enumerate():
        if thread.name == "provider-refresh":
            thread.join(30)


async def _switch_in_loop(raw, provider="openrouter", explicit=""):
    from hermes_cli.model_switch import switch_model

    return switch_model(raw, provider, "x", explicit_provider=explicit, probe_catalog=False)


def test_switch_model_on_a_loop_never_reads_an_unanswered_name_as_a_model_id(monkeypatch):
    # t_ad106364 fault 1: the CLI runs /model on its UI loop. While the plugin's read stalls its refusal is
    # missing, and the name became a model id on the current provider.
    release = _late_refusal(monkeypatch, read_s=60.0, wait_s=0.05)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api-test")
    listed = models.static_catalog("anthropic")[0]
    try:
        for raw in ("seam-undeclared-0", "seam-undeclared-0:some-model", "seam-undeclared-0/some-model"):
            for provider in ("anthropic", "openrouter"):
                res = asyncio.run(_switch_in_loop(raw, provider))
                assert res.success is False, (raw, provider, res.new_model)
                assert "No model switch was made" in res.error_message
        # What the committed table can vouch for still switches: a listed id, and any id on a named provider.
        for raw, explicit in ((listed, ""), ("seam-new-model", "anthropic")):
            res = asyncio.run(_switch_in_loop(raw, "anthropic", explicit))
            assert res.success and res.target_provider == "anthropic", (raw, res.error_message)
        assert not release.is_set() and any(t.name == "provider-refresh" for t in threading.enumerate())
    finally:
        release.set()
        _drain_refresh()


def test_switch_model_on_a_loop_refuses_an_unanswered_prefix_opencode_drops(monkeypatch):
    # t_ad106364: OpenCode ids lose any ``prefix/``, so the catalog vouched for the model behind a name
    # the plugin refuses.
    release = _late_refusal(monkeypatch, read_s=60.0, wait_s=0.05)
    monkeypatch.setenv("OPENCODE_GO_API_KEY", "***")
    listed = models.static_catalog("opencode-go")[0]
    try:
        for raw in (f"seam-undeclared-0/{listed}", f"seam-undeclared-0:{listed}"):
            res = asyncio.run(_switch_in_loop(raw, "opencode-go"))
            assert res.success is False and "No model switch was made" in res.error_message, (raw, res.new_model)
        # A prefix the committed table knows, as a vendor or as the provider itself, still switches.
        for raw in (listed, f"anthropic/{listed}", f"opencode-go/{listed}"):
            res = asyncio.run(_switch_in_loop(raw, "opencode-go"))
            assert res.success and res.new_model == listed, (raw, res.error_message)
    finally:
        release.set()
        _drain_refresh()


def test_switch_model_on_a_loop_refuses_when_every_pass_is_slower_than_the_wait(monkeypatch):
    # t_ad106364 fault 2: healthy disk, but a CPU-busy thread makes each pass outlast the wait, every time.
    _late_refusal(monkeypatch, read_s=0.2, wait_s=0.01)
    try:
        for _ in range(5):
            res = asyncio.run(_switch_in_loop("seam-undeclared-0", "anthropic"))
            assert res.success is False, res.new_model
            _drain_refresh()
        monkeypatch.setattr(provider_seam, "_LOOP_WAIT_S", 30.0)
        res = asyncio.run(_switch_in_loop("seam-undeclared-0", "anthropic"))
        assert "no row declares this face" in res.error_message  # the plugin's own reason, once it is in time
    finally:
        _drain_refresh()


def test_trying_again_on_a_loop_gets_the_answer_a_slow_pass_finished_with(monkeypatch):
    # t_ad106364: every pass outlasts the wait, so a retry has to be served by the pass before it.
    _late_refusal(monkeypatch, read_s=0.2, wait_s=0.01)
    try:
        for raw in ("seam-undeclared-0", "seam-private-model"):
            first = asyncio.run(_switch_in_loop(raw, "anthropic"))
            assert first.success is False and "Try again" in first.error_message
            _drain_refresh()
        refused = asyncio.run(_switch_in_loop("seam-undeclared-0", "anthropic"))
        assert refused.success is False and "no row declares this face" in refused.error_message
        _drain_refresh()
        model = asyncio.run(_switch_in_loop("seam-private-model", "anthropic"))
        assert model.success and model.new_model == "seam-private-model", model.error_message
        # An answer serves one lookup, and only a recent one: a row added since must be seen.
        _drain_refresh()
        assert asyncio.run(_switch_in_loop("seam-undeclared-0", "anthropic")).error_message.startswith("Could not check")
        _drain_refresh()
        monkeypatch.setattr(provider_seam, "_LATE_ANSWER_S", 0.0)
        assert asyncio.run(_switch_in_loop("seam-undeclared-0", "anthropic")).error_message.startswith("Could not check")
    finally:
        _drain_refresh()


def test_switch_model_on_a_loop_takes_a_listed_id_in_any_spelling_when_the_answer_is_late(monkeypatch, tmp_path):
    # t_f0ee0219: a lane's catalog lists ``<lane>/<id>``, and a slot name stands for a listed id. Both switched
    # when the refresh answered in time and were refused when it was late.
    name = "seam-lane"
    provider_seam.publish({**_delta(name), "_PROVIDER_MODELS": {name: [f"{name}/seam-big-1"]}})
    slots = tmp_path / "config" / "model-slots.json"
    slots.parent.mkdir()
    slots.write_text(json.dumps({"slots": {"seambig": "seam-big-1", "seamgone": "seam-big-0"}}))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(models, "cached_provider_model_ids", lambda provider, **kw: [])  # no live listing to read
    release = _late_refusal(monkeypatch, read_s=60.0, wait_s=0.05)
    try:
        for raw in ("seam-big-1", "seambig"):
            res = asyncio.run(_switch_in_loop(raw, name))
            assert res.success and (res.target_provider, res.new_model) == (name, raw), (raw, res.error_message)
        for raw in ("seam-undeclared-0", "seam-undeclared-0/seam-big-1", "seamgone"):
            res = asyncio.run(_switch_in_loop(raw, name))
            assert res.success is False and "No model switch was made" in res.error_message, (raw, res.new_model)
    finally:
        release.set()
        _drain_refresh()


def test_a_listed_opencode_id_does_not_vouch_for_a_prefix_it_starts_with(monkeypatch):
    # t_f0ee0219: ``deepseek-v4/deepseek-v4-pro`` loses its unknown prefix, and what is left starts with it.
    release = _late_refusal(monkeypatch, read_s=60.0, wait_s=0.05)
    monkeypatch.setenv("OPENCODE_GO_API_KEY", "***")
    listed = next(m for m in models.static_catalog("opencode-go") if m.count("-") >= 2)
    try:
        res = asyncio.run(_switch_in_loop(f"{listed.rpartition('-')[0]}/{listed}", "opencode-go"))
        assert res.success is False and "No model switch was made" in res.error_message, res.new_model
        assert asyncio.run(_switch_in_loop(listed, "opencode-go")).success
    finally:
        release.set()
        _drain_refresh()


def test_a_hung_pass_gets_its_own_answer_that_advises_no_retry(monkeypatch):
    # t_f0ee0219: a read that never returns left every later lookup at "Try again" until restart.
    from hermes_cli import runtime_provider

    release = _late_refusal(monkeypatch, read_s=60.0, wait_s=0.05)

    async def resolve():
        return runtime_provider.resolve_runtime_provider(requested="seam-undeclared-0")

    try:
        assert "Try again" in asyncio.run(_switch_in_loop("seam-undeclared-0", "anthropic")).error_message
        monkeypatch.setattr(provider_seam, "_PASS_MAX_AGE_S", 0.0)
        res = asyncio.run(_switch_in_loop("seam-private-model", "anthropic"))
        assert res.success is False and "Try again" not in res.error_message
        assert "Trying again cannot help" in res.error_message and "--provider anthropic" in res.error_message
        with pytest.raises(ValueError, match="No fallback was tried. Trying again cannot help"):
            asyncio.run(resolve())
    finally:
        release.set()
        _drain_refresh()
    # The read came back after all: lookups are answered again.
    monkeypatch.setattr(provider_seam, "_LOOP_WAIT_S", 30.0)
    assert asyncio.run(_refresh_in_loop("seam-undeclared-0")) == "no row declares this face"


def test_a_late_pass_whose_callback_failed_is_not_replayed_as_no_refusal(monkeypatch):
    # t_f0ee0219: the callback that would refuse the name raised, and the retry was told "no refusal".
    release, failures = threading.Event(), [OSError("read failed")]

    def cb(reason, name):
        release.wait(60)
        if failures:
            raise failures.pop()
        return "no row declares this face"

    provider_seam.register_refresh(cb)
    monkeypatch.setattr(provider_seam, "_LOOP_WAIT_S", 0.05)
    try:
        assert asyncio.run(_switch_in_loop("seam-undeclared-0", "anthropic")).success is False
    finally:
        release.set()
        _drain_refresh()
    monkeypatch.setattr(provider_seam, "_LOOP_WAIT_S", 30.0)
    res = asyncio.run(_switch_in_loop("seam-undeclared-0", "anthropic"))
    assert res.success is False and "no row declares this face" in res.error_message, res.new_model


def test_resolve_runtime_provider_on_a_loop_walks_no_fallback_for_an_unanswered_name(monkeypatch):
    # t_ad106364: the same lost refusal, on the request path (t_5d8a357f).
    from hermes_cli import fallback_config, runtime_provider

    release = _late_refusal(monkeypatch, read_s=60.0, wait_s=0.05)
    walked = []
    monkeypatch.setattr(fallback_config, "get_fallback_chain", lambda cfg: walked.append(cfg) or [])

    async def resolve():
        return runtime_provider.resolve_runtime_with_fallback({}, requested="seam-undeclared-0")

    try:
        with pytest.raises(ValueError, match="No fallback was tried"):
            asyncio.run(resolve())
    finally:
        release.set()
        _drain_refresh()
    assert walked == []


def test_resolve_runtime_provider_refuses_a_requested_name_a_plugin_refuses(monkeypatch):
    # t_5d8a357f: `--provider claude-dtlx-99` (an unserved seat) fell to AuthError "Unknown provider"
    # and the CLI walked fallback_providers onto another provider. A plugin refusal on the request
    # refresh is a ValueError: no fallback chain (CLI, gateway, oneshot) walks it.
    from hermes_cli import fallback_config, runtime_provider

    provider_seam.register_refresh(
        lambda reason, name: "no seat serves it" if name == "seam-unserved-99" else None)
    with pytest.raises(ValueError, match=r"Unknown provider 'seam-unserved-99': no seat serves it\. No fallback"):
        runtime_provider.resolve_runtime_provider(requested="seam-unserved-99")
    walked = []
    monkeypatch.setattr(fallback_config, "get_fallback_chain",
                        lambda cfg: walked.append(cfg) or [{"provider": "openrouter", "model": "x"}])
    with pytest.raises(ValueError, match="no seat serves it"):
        runtime_provider.resolve_runtime_with_fallback({}, requested="seam-unserved-99")
    assert walked == []


# ---------------------------------------------------------------------------
# providers.list_providers per-generation memo (RC-E2)
# ---------------------------------------------------------------------------

def test_providers_list_memo_is_per_generation_and_lock_free(monkeypatch):
    profile = ProviderProfile(name="seam-memo")
    provider_seam.publish({"_REGISTRY": {"seam-memo": profile}})
    fresh = provider_seam.current()
    assert fresh.providers_list is None
    counting = _CountingLock()
    monkeypatch.setattr(provider_seam, "_lock", counting)

    results: list = []
    start = threading.Barrier(2)

    def lister():
        start.wait()
        results.append(providers.list_providers())

    threads = [threading.Thread(target=lister) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert results[0] == results[1]
    assert sum(counting.acquired.values()) == 0
    assert any(p is profile for p in results[0])
    assert fresh.providers_list is not None

    results[0].clear()  # a caller mutating its copy cannot corrupt the memo
    assert any(p is profile for p in providers.list_providers())

    later = ProviderProfile(name="seam-memo-2")
    providers.register_provider(later)
    assert any(p is later for p in providers.list_providers())


# ---------------------------------------------------------------------------
# Event-loop latency with a publisher parked inside the critical section
# ---------------------------------------------------------------------------

def test_event_loop_reads_complete_while_publisher_holds_the_lock(monkeypatch):
    models.CANONICAL_PROVIDERS[0]
    assert models._canonical_extended is True, "precondition: auto-extend latched"
    counting = _CountingLock()
    monkeypatch.setattr(provider_seam, "_lock", counting)
    parked, release = threading.Event(), threading.Event()
    holder: dict = {}
    provider_seam._park = _park_thread(holder, "swap", parked, release)

    def publisher():
        holder["ident"] = threading.get_ident()
        provider_seam.publish(_delta("seam-latency"))

    pub = threading.Thread(target=publisher)
    pub.start()
    assert parked.wait(30)

    timings: list = []
    reader_ident: dict = {}

    async def loop_body():
        reader_ident["ident"] = threading.get_ident()
        for _ in range(1000):
            t0 = time.perf_counter()
            models.parse_model_input("openrouter:anthropic/claude", "nous")
            hermes_cli.auth.PROVIDER_REGISTRY.get("nous")
            provider_seam.snapshot()
            timings.append(time.perf_counter() - t0)
            await asyncio.sleep(0)

    reader = threading.Thread(target=lambda: asyncio.run(loop_body()))
    reader.start()
    reader.join(60)
    assert not reader.is_alive()
    assert pub.is_alive(), "all reads completed while the publisher still held the lock"
    release.set()
    pub.join(30)
    timings.sort()
    p99 = timings[int(len(timings) * 0.99) - 1]
    print(f"event-loop read p99={p99 * 1000:.3f}ms over {len(timings)} iterations")
    assert len(timings) == 1000
    assert counting.acquired[reader_ident["ident"]] == 0
    # Spec target is < 1 ms (measured ~0.03 ms); the bound is loose so a
    # loaded CI runner cannot flake it. The lock counter above is the gate.
    assert p99 < 0.05


def test_cold_reader_takes_the_lock_exactly_once_and_sees_one_generation():
    out = _run_child("""
        import threading, collections
        import providers
        from providers import ProviderProfile
        providers._discovered = True
        providers.register_provider(ProviderProfile(name="seamcold", display_name="Seam Cold"))
        from hermes_cli import provider_seam
        import hermes_cli.models as models
        assert models._canonical_extended is False

        class Counting:
            def __init__(self):
                self.l = threading.RLock(); self.n = collections.Counter()
                self.skip = None; self.attempt = threading.Event()
            def __enter__(self):
                i = threading.get_ident(); self.n[i] += 1
                if i != self.skip: self.attempt.set()
                self.l.acquire(); return self
            def __exit__(self, *a): self.l.release()

        lock = Counting(); provider_seam._lock = lock
        parked, release = threading.Event(), threading.Event(); pub = {}
        def park(stage):
            if stage == "swap" and threading.get_ident() == pub.get("ident"):
                parked.set(); release.wait(30)
        provider_seam._park = park
        def publisher():
            pub["ident"] = threading.get_ident()
            provider_seam.publish({"_PROVIDER_MODELS": {"seamcold-unrelated": ["m"]}})
        p = threading.Thread(target=publisher); p.start(); assert parked.wait(30)
        lock.skip = pub["ident"]
        out = {}
        def reader():
            out["slugs"] = [e.slug for e in models.CANONICAL_PROVIDERS]
        r = threading.Thread(target=reader)
        r.start()
        assert lock.attempt.wait(30), "cold reader never reached the seam lock"
        assert "slugs" not in out, "cold read finished while the lock was held"
        release.set(); p.join(30); r.join(30)
        g = provider_seam.snapshot()
        surfaces = ("seamcold" in [e.slug for e in g.CANONICAL_PROVIDERS],
                    "seamcold" in g._PROVIDER_LABELS, "seamcold" in g._KNOWN_PROVIDER_NAMES)
        print("ACQ", lock.n[r.ident], "IN_READ", "seamcold" in out["slugs"], "SURFACES", surfaces)
    """)
    assert "ACQ 1 IN_READ True SURFACES (True, True, True)" in out, out


# ---------------------------------------------------------------------------
# Boot orders and the lazy auto-extend through the facade
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("first", ["providers", "hermes_cli.models"])
def test_both_boot_orders_bind_every_facade(first):
    out = _run_child(f"""
        import importlib, sys
        importlib.import_module({first!r})
        import providers, hermes_cli.models, hermes_cli.auth, hermes_cli.providers
        from hermes_cli import provider_seam as s
        bad = [n for n, f in s.FACADES.items() if getattr(sys.modules[s.owner_of(n)], n) is not f]
        print("FACADES", len(s.FACADES), "BAD", bad, "CANON", len(hermes_cli.models.CANONICAL_PROVIDERS) > 0)
    """)
    assert "FACADES 9 BAD [] CANON True" in out, out


def test_lazy_auto_extend_fires_through_facade_and_snapshot():
    out = _run_child("""
        import providers
        from providers import ProviderProfile
        providers._discovered = True
        providers.register_provider(ProviderProfile(name="seamlazy", display_name="Seam Lazy"))
        from hermes_cli import provider_seam
        import hermes_cli.models as models
        g = provider_seam.snapshot()  # a snapshot latches the same trigger a facade read does
        print("SNAP", "seamlazy" in [e.slug for e in g.CANONICAL_PROVIDERS],
              g._PROVIDER_LABELS.get("seamlazy"), "seamlazy" in g._KNOWN_PROVIDER_NAMES,
              "FACADE", "seamlazy" in [e.slug for e in models.CANONICAL_PROVIDERS],
              "seamlazy" in models._KNOWN_PROVIDER_NAMES)
    """)
    assert "SNAP True Seam Lazy True FACADE True True" in out, out


def test_one_shot_iterables_are_materialized_before_build():
    """C5: ``build`` reads ``committed`` twice and may re-run after a swap, so a
    generator must be materialized once or its names are silently dropped."""
    name = "seam-oneshot"
    delta = _delta(name)
    delta["_KNOWN_PROVIDER_NAMES"] = (n for n in (name, f"{name}-alias"))
    delta["committed"] = {"test-lane": (n for n in (name,))}
    g = provider_seam.publish(delta)
    assert all(_surfaces(g, name).values()), _surfaces(g, name)


def test_seam_collision_does_not_latch_canonical_discovery(monkeypatch):
    """C5: a concurrent-registration collision must leave discovery retryable."""
    import types as _types
    import providers as _providers

    fake = _types.SimpleNamespace(
        name="seam-latch-probe", auth_type="api_key",
        display_name="Seam Latch Probe", description="probe",
    )
    monkeypatch.setattr(_providers, "list_providers", lambda: [fake])
    monkeypatch.setattr(_providers, "discovery_in_progress", lambda: False, raising=False)

    def _collide(delta):
        raise provider_seam.SeamCollision("concurrent label")

    monkeypatch.setattr(provider_seam, "publish", _collide)
    monkeypatch.setattr(models, "_canonical_extended", False)
    models._extend_canonical_from_plugins()
    assert models._canonical_extended is False
