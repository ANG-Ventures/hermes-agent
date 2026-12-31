"""The fleet-wide kanban door latch is for config faults only (card t_b18b346e).

``kanban_priority_faults.latch()`` stops every kanban start on every host until ``fingerprint()`` moves, and the
fingerprint covers only door config: the pair/owner tokens, the host table, the priority registry and the root
generation/receipt. A refusal about ONE reservation (its owner record, a row already gone) is repaired by none of
those files, so if it reaches the latch the fleet stays latched until a human touches a file that was never broken.
That happened twice on 2026-11-17 (02:03:23, 02:13:33): a lost upgrade reply, then the door's cancel ``release``
was Refused on alloc_client's stale process-local owner, and the Refused became DoorFault('config') -> latch.

Two locks:

* a source contract over every ``faults.latch(`` site in hermes_cli. For each site it finds the region whose
  exceptions reach the latch (the ``try`` body of the handler that latches, or the ``try`` bodies around every call
  of a helper that latches), follows same-module and door-module calls from there, and requires every
  per-reservation verb (``.release(`` / ``.renew(``) it reaches to sit in a ``try`` whose ``Refused`` handler
  neither re-raises (``raise`` or ``raise exc``), nor raises DoorFault, nor calls a followed helper that does either,
  nor is itself the handler that latches. Only a credential error (``TokenUnreadable``: its repair rewrites a token
  file that ``fingerprint()`` covers) may reach the latch from such a call, through its own ``except`` clause or
  through an ``if isinstance(exc, client.TokenUnreadable):`` branch of the handler.
* the lost-reply path end to end with the REAL vendored alloc_client against a loopback allocd: the pool lease is
  booked as ``kanban`` in this process, the upgrade reply is lost, lookup answers ``authorized``, and the door's
  cancel release now reaches allocd as ``kanban@<host>`` and succeeds. Nothing is left to expire at its TTL and the
  door is not latched.

DOES NOT COVER: publish-path refusals of a unit verb (enqueue / withdraw / publish_demand typed auth or invalid)
still latch through ``kanban_priority._classify``; that is taxonomy class 2 as ruled (t_0c5ef02e), not a
reservation refusal. A reservation verb reached through a callee outside hermes_cli's door modules (another module's
function, a callable passed in) is not followed.
Not followed, so MISSED: a refusal re-raised through another name (``saved = exc; raise saved``), as
``exc.with_traceback(...)`` or as another class the latching handler catches, and a helper's DoorFault that is caught
and then raised again by name or inside a helper.
Not recognised, so REPORTED although safe: any other spelling of the credential test (``if not isinstance(...):
return``, ``isinstance(...) and ...``, a test inside the latch helper), a refusal that leaves through a latching
handler too narrow to catch it, and a caught name rebound before its ``raise`` in any way but
``exc = DoorCancelled(...)`` on the statement right before it.

This fork already lands source contracts on kanban code (see test_kanban_placement_block.py); the invariant here is
"no future edit may route a reservation refusal into the latch", which no single behaviour test can enumerate.
"""
from __future__ import annotations

import ast
import contextlib
import functools
import textwrap
import time
import types
import unicodedata
import warnings
from pathlib import Path

import pytest

import hermes_cli
from hermes_cli.fleet_placement import alloc_client
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_priority_door as door
from hermes_cli import kanban_priority_faults as faults
from tests.hermes_cli.test_kanban_door_dispatch import Allocd, fleet, ok_door  # noqa: F401  (fleet is a fixture)

PKG = Path(hermes_cli.__file__).resolve().parent
RESERVATION_VERBS = {"release", "renew"}
#: ``except`` names that catch a refusal passed on as itself, or turned into a DoorFault (a DoorHeld, a RuntimeError)
CATCHES = {"Refused": {"Refused", "<bare>", "Exception", "BaseException"},
           "DoorFault": {"DoorFault", "DoorHeld", "RuntimeError", "<bare>", "Exception", "BaseException"}}
#: exceptions a reservation verb may let reach the latch: each one's repair changes a file fingerprint() covers
FINGERPRINTED_ERRORS = {"TokenUnreadable"}
#: ``except`` names that catch a DoorCancelled
CATCHES_CANCEL = {"DoorCancelled", "DoorHeld", "RuntimeError", "<bare>", "<unknown>", "Exception", "BaseException"}


# -- the source contract ---------------------------------------------------------------------------------------------

def _exc_names(node):
    """Bare class names an ``except`` clause or an ``isinstance`` test names (``client.Refused`` -> ``Refused``), nested
    tuples included; anything else is ``<unknown>``, so a set of known names is the whole set."""
    if node is None:
        return {"<bare>"}
    if isinstance(node, ast.Tuple):
        return {name for e in node.elts for name in _exc_names(e)}
    return {node.attr if isinstance(node, ast.Attribute) else node.id if isinstance(node, ast.Name) else "<unknown>"}


def _parse(src):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)          # other modules' escape sequences are not this test's
        return ast.parse(src)


@functools.lru_cache(maxsize=None)
def _check_syntax(src):
    """Raise SyntaxError for a source that does not parse; each distinct text is parsed once for this test module."""
    _parse(src)


@pytest.fixture(scope="module", autouse=True)
def _forget_checked_sources():
    """A pooled worker runs other files after this one: do not keep the package's text alive for them."""
    yield
    _check_syntax.cache_clear()


class _Module:
    def __init__(self, name, src):
        self.name = name
        self.tree = _parse(src)
        self.parent = {}
        for p in ast.walk(self.tree):
            for c in ast.iter_child_nodes(p):
                self.parent[c] = p
        self.defs = {n.name: n for n in self.tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        self.aliases = {}                       # local name -> hermes_cli module name
        for n in ast.walk(self.tree):
            if isinstance(n, ast.ImportFrom) and n.module == "hermes_cli":
                for a in n.names:
                    self.aliases[a.asname or a.name] = a.name

    def enclosing_def(self, node):
        while node in self.parent:
            node = self.parent[node]
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return node
        return None

    def ancestors(self, node):
        while node in self.parent:
            child, node = node, self.parent[node]
            yield child, node


def _is_latch(call):
    return (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr == "latch"
            and isinstance(call.func.value, ast.Name))


class _Modules:
    """The modules of ``sources``: all must parse, but only the few that can matter to a latch get indexed."""

    def __init__(self, sources):
        for src in sources.values():
            _check_syntax(src)
        self._sources = sources
        self._indexed = {}

    def get(self, name):
        if name not in self._indexed and name in self._sources:
            self._indexed[name] = _Module(name, self._sources[name])
        return self._indexed.get(name)

    def with_latch_sites(self):
        """Every module that can hold a ``.latch(`` call: its text has the word (identifiers are NFKC-normalised)."""
        return [self.get(name) for name, src in self._sources.items() if "latch" in unicodedata.normalize("NFKC", src)]


def _real_sources():
    return {p.stem: p.read_text(encoding="utf-8") for p in sorted(PKG.glob("*.py"))}


def _latch_regions(mods):
    """[(site label, module, [(handler whose try body's exceptions reach the latch, the call in it that latches)])]
    for every latch call in hermes_cli."""
    out = []
    for m in mods.with_latch_sites():
        for call in (n for n in ast.walk(m.tree) if _is_latch(n)):
            if m.aliases.get(call.func.value.id, call.func.value.id) not in ("kanban_priority_faults", "faults"):
                continue
            fn = m.enclosing_def(call)
            label = f"{m.name}.{fn.name if fn else '<module>'}:{call.lineno}"
            out.append((label, m, _latching_handlers(m, call, set())))
    return out


def _latching_handlers(m, node, seen):
    """The (handler, ``node``) that run ``node`` (a latch call): the nearest enclosing handler in the same function;
    when there is none, the function is a latch helper and the pairs are those around each of its call sites."""
    fn = m.enclosing_def(node)
    for child, anc in m.ancestors(node):
        if anc is fn:
            break
        if isinstance(anc, ast.ExceptHandler):
            return [(anc, node)]
    if fn is None or fn.name in seen:
        return []
    seen.add(fn.name)
    handlers = []
    for call in ast.walk(m.tree):
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == fn.name:
            handlers.extend(_latching_handlers(m, call, seen))
    return handlers


def _resolve(m, mods, call):
    f = call.func
    if isinstance(f, ast.Name) and f.id in m.defs:
        return m, m.defs[f.id]
    if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name):
        target = mods.get(m.aliases.get(f.value.id, ""))
        if target is not None and f.attr in target.defs:
            return target, target.defs[f.attr]
    return None


def _refusal_nodes(root, held):
    """The nodes of ``root`` (a handler or a helper) that a refusal held in the local names ``held`` can run: all but
    the body of ``if isinstance(<held name>, TokenUnreadable):``. A name bound again in ``root`` proves nothing."""
    held = held - {n.id for n in ast.walk(root) if isinstance(n, ast.Name) and not isinstance(n.ctx, ast.Load)} - {
        n.name for n in ast.walk(root) if isinstance(n, ast.ExceptHandler) and n is not root}
    stack = [root]
    while stack:
        node = stack.pop()
        yield node
        t = node.test if isinstance(node, ast.If) else None
        credential_only = (isinstance(t, ast.Call) and isinstance(t.func, ast.Name) and t.func.id == "isinstance"
                           and len(t.args) == 2 and isinstance(t.args[0], ast.Name) and t.args[0].id in held
                           and bool(_exc_names(t.args[1])) and _exc_names(t.args[1]) <= FINGERPRINTED_ERRORS)
        stack.extend(c for c in ast.iter_child_nodes(node) if not (credential_only and c in node.body))


def _latches_refusal(handler, node):
    """False when ``handler`` runs ``node`` (what latches) for a credential error only."""
    return node in _refusal_nodes(handler, {handler.name})


def _leaving(m, node, root, kinds):
    """The ``kinds`` of exception that, raised at ``node``, no ``try`` inside ``root`` catches."""
    for child, anc in m.ancestors(node):
        if isinstance(anc, ast.Try) and child in anc.body:
            caught = {name for h in anc.handlers for name in _exc_names(h.type)}
            kinds = frozenset(k for k in kinds if not caught & CATCHES[k])
        if anc is root:
            break
    return kinds


def _rebound_to_cancel(m, node):
    """True when the statement right before ``node`` (``raise <name>``) is ``<name> = DoorCancelled(...)``."""
    block = next(b for _, b in ast.iter_fields(m.parent[node]) if isinstance(b, list) and node in b)
    prev = block[block.index(node) - 1] if block[0] is not node else None
    return (isinstance(prev, ast.Assign) and isinstance(prev.value, ast.Call)
            and _exc_names(prev.value.func) == {"DoorCancelled"}
            and any(isinstance(t, ast.Name) and t.id == node.exc.id for t in prev.targets))


def _passes_on(m, mods, handler, cancel_latches):
    """True when ``handler`` hands the refusal it caught to its caller: as itself or as a DoorFault, raised here or in
    a helper it calls (followed like the calls of a region). A name rebound to a DoorCancelled no longer holds the
    refusal, unless a DoorCancelled latches too."""
    stack, visited = [(m, handler, frozenset({handler.name}), frozenset(CATCHES))], set()
    while stack:
        mod, root, held, kinds = stack.pop()
        for n in _refusal_nodes(root, held):
            if isinstance(n, ast.Raise):
                cls = n.exc.func if isinstance(n.exc, ast.Call) else n.exc
                if root is handler and (cls is None or cls is not n.exc and _exc_names(cls) == {"DoorFault"}):
                    return True
                if cls is None:                     # in a helper: the refusal, unless the helper caught something else
                    kind = None if any(isinstance(a, ast.ExceptHandler) for _, a in mod.ancestors(n)) else "Refused"
                elif isinstance(n.exc, ast.Name) and n.exc.id in held:
                    kind = None if not cancel_latches and _rebound_to_cancel(mod, n) else "Refused"
                else:
                    kind = "DoorFault" if _exc_names(cls) == {"DoorFault"} else None
                if kind in kinds and _leaving(mod, n, root, {kind}):
                    return True
            hit = _resolve(mod, mods, n) if isinstance(n, ast.Call) else None
            if hit:
                params = [a.arg for a in hit[1].args.posonlyargs + hit[1].args.args]
                bound = [*zip(params, n.args), *((k.arg, k.value) for k in n.keywords)]
                item = (*hit, frozenset(p for p, v in bound if isinstance(v, ast.Name) and v.id in held),
                        _leaving(mod, n, root, kinds))
                if item not in visited:
                    visited.add(item)
                    stack.append(item)
    return False


def _guarded(m, mods, call, latching):
    """True when the reservation verb sits in a try whose Refused handler keeps the refusal away from the latch.
    A handler in ``latching`` is where the refusal latches, so it never guards."""
    for child, anc in m.ancestors(call):
        if isinstance(anc, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return False
        if not (isinstance(anc, ast.Try) and child in anc.body):
            continue
        for h in anc.handlers:
            names = _exc_names(h.type)
            if names <= FINGERPRINTED_ERRORS:
                continue                            # e.g. TokenUnreadable: may propagate, its repair moves the fingerprint
            if names & CATCHES["Refused"]:
                cancel_latches = any(_exc_names(outer.type) & CATCHES_CANCEL for outer in latching)
                return h not in latching and not _passes_on(m, mods, h, cancel_latches)
    return False


def offenders(sources):
    """Every reservation verb reachable from a latch region without a Refused guard, as ``site -> module.fn:line``."""
    mods = _Modules(sources)
    regions = _latch_regions(mods)
    found = []
    for label, m, pairs in regions:
        latching = [h for h, node in pairs if _latches_refusal(h, node)]
        stack = [(m, s) for h in latching for s in m.parent[h].body]
        visited = set()
        while stack:
            mod, node = stack.pop()
            for call in (n for n in ast.walk(node) if isinstance(n, ast.Call)):
                if isinstance(call.func, ast.Attribute) and call.func.attr in RESERVATION_VERBS:
                    if not _guarded(mod, mods, call, latching):
                        fn = mod.enclosing_def(call)
                        found.append(f"{label} <- {mod.name}.{fn.name if fn else '<module>'}:{call.lineno} "
                                     f".{call.func.attr}()")
                    continue
                hit = _resolve(mod, mods, call)
                if hit and (hit[0].name, hit[1].name) not in visited:
                    visited.add((hit[0].name, hit[1].name))
                    stack.append(hit)
    return regions, sorted(set(found))


def test_every_latch_site_is_found_and_no_reservation_refusal_reaches_it():
    regions, bad = offenders(_real_sources())
    sites = {label.split(":")[0] for label, _, _ in regions}
    # positive discovery: the door start path and both publish-pass sites (a vacuous walk finds none)
    assert {"kanban_priority_door.start", "kanban_priority._classify", "kanban_priority._publish_waiting"} <= sites, sites
    assert all(handlers for _, _, handlers in regions), [label for label, _, handlers in regions if not handlers]
    assert bad == []


def _replant(src, current, fault):
    """``src`` with the statement or call ``current`` replaced by ``fault``, however ``src`` wraps or quotes it."""
    src, current = ast.unparse(_parse(src)), ast.unparse(_parse(current))
    assert src.count(current) == 1, current
    return src.replace(current, fault)


def test_the_contract_names_a_reservation_release_that_would_latch():
    """The pre-#400 door: the lost-reply path called client.release directly, so its Refused reached
    start()'s `except client.Refused -> DoorFault('config')` and latched the fleet."""
    src = _real_sources()
    src["kanban_priority_door"] = _replant(
        src["kanban_priority_door"],
        '_cancel_unreceipted(client, seen["reservation_id"], hid, "lost authorization reply")',
        'client.release(seen["reservation_id"], consumer=f"kanban@{hid}")')
    _, bad = offenders(src)
    assert any("kanban_priority_door.start" in b and "kanban_priority_door._authorize" in b and ".release()" in b
               for b in bad), bad


def test_a_refused_handler_that_reraises_is_not_a_guard():
    src = _real_sources()
    src["kanban_priority_door"] = _replant(
        src["kanban_priority_door"],
        'raise DoorCancelled(f"{why}: release of {rid} refused ({exc}); lease ends at its TTL, "\n'
        '                    "retry with new ID") from None', "raise")
    _, bad = offenders(src)
    assert any("kanban_priority_door._cancel_unreceipted" in b for b in bad), bad


#: the publisher's shape: a door call whose `except (Refused, Unreachable)` classifies, and classifying latches
PUBLISHER = """
from hermes_cli import kanban_priority_door as door
from hermes_cli import kanban_priority_faults as faults

def _classify(client, exc):
    if isinstance(exc, client.Refused):
        faults.latch(f"door publish refused: {exc}")

def _fault(exc):
    raise door.DoorFault("config", str(exc))

def _fault_later(exc):
    _fault(exc)

def _again(exc):
    raise exc

def _again_bare():
    raise

def _note(exc):
    try:
        _fault(exc)
    except door.DoorFault:
        return str(exc)

def publish(client, hid):
    try:
        BODY
    except (client.Refused, client.Unreachable, door.DoorFault) as exc:
        LATCH
"""
CLASSIFY = "_classify(client, exc)"
CREDENTIAL_ONLY = "if isinstance(exc, client.TokenUnreadable):\n    _classify(client, exc)"
CANCEL = "exc = door.DoorCancelled(str(exc))"


def _credential_test(classes):
    return CREDENTIAL_ONLY.replace("client.TokenUnreadable", classes)


def _nested(handler):
    return f"try:\n    client.VERB(hid)\nexcept client.Refused as exc:\n{textwrap.indent(handler, '    ')}"


@pytest.mark.parametrize("verb", sorted(RESERVATION_VERBS))
@pytest.mark.parametrize("latches, body, latch", [
    pytest.param(True, "client.VERB(hid)", CLASSIFY, id="direct"),
    pytest.param(True, "client.VERB(hid)", CREDENTIAL_ONLY + "\nelse:\n    _classify(client, exc)", id="both-branches"),
    pytest.param(True, "client.VERB(hid)", CREDENTIAL_ONLY.replace("TokenUnreadable", "Refused"), id="refusal-branch"),
    pytest.param(True, "client.VERB(hid)", _credential_test("(client.TokenUnreadable, (client.Refused,))"),
                 id="nested-tuple-hides-refusal"),
    pytest.param(True, "client.VERB(hid)", _credential_test("(client.TokenUnreadable, *(client.Refused,))"),
                 id="unknown-tuple-member"),
    pytest.param(True, _nested("raise"), CLASSIFY, id="reraise"),
    pytest.param(True, _nested("raise exc"), CLASSIFY, id="named-reraise"),
    pytest.param(True, _nested("raise exc from None"), CLASSIFY, id="named-reraise-from"),
    pytest.param(True, _nested("_fault(exc)"), "faults.latch(str(exc))", id="helper-raises-doorfault"),
    pytest.param(True, _nested("_fault_later(exc)"), "faults.latch(str(exc))", id="helper-of-helper"),
    pytest.param(True, _nested("_again(exc)"), CLASSIFY, id="helper-raises-its-argument"),
    pytest.param(True, _nested("_again_bare()"), CLASSIFY, id="helper-reraises"),
    pytest.param(True, _nested(f"if hid is None:\n    {CANCEL}\nraise exc"), CLASSIFY, id="conditional-rebinding"),
    pytest.param(True, _nested(f"{CANCEL}\nraise"), CLASSIFY, id="rebinding-then-reraise"),
    pytest.param(True, _nested(f"saved = exc\n{CANCEL}\nexc = saved\nraise exc"), CLASSIFY, id="rebinding-undone"),
    pytest.param(True, _nested("exc = door.DoorFault('config', str(exc))\nraise exc"), "faults.latch(str(exc))",
                 id="rebound-to-doorfault"),
    pytest.param(True, f"try:\n{textwrap.indent(_nested(CANCEL + chr(10) + 'raise exc'), '    ')}\n"
                 "except Exception as exc:\n    faults.latch(str(exc))", CLASSIFY, id="rebound-cancel-latches"),
    pytest.param(False, "client.VERB(hid)", CREDENTIAL_ONLY, id="latches-credential-errors-only"),
    pytest.param(False, "client.VERB(hid)", _credential_test("(client.TokenUnreadable, (client.TokenUnreadable,))"),
                 id="nested-tuple-credentials-only"),
    pytest.param(False, _nested(f"{CANCEL}\nraise exc"), CLASSIFY, id="rebound-cancels"),
    pytest.param(False, _nested("pass"), CLASSIFY, id="nested-swallows"),
    pytest.param(False, _nested("raise door.DoorCancelled(str(exc))"), CLASSIFY, id="nested-cancels"),
    pytest.param(False, _nested("if isinstance(exc, client.TokenUnreadable):\n    raise"), CLASSIFY,
                 id="nested-reraises-credential-errors-only"),
    pytest.param(False, _nested("_note(exc)"), "faults.latch(str(exc))", id="helper-keeps-its-doorfault"),
    pytest.param(False, _nested("try:\n    _fault(exc)\nexcept door.DoorFault:\n    pass"), "faults.latch(str(exc))",
                 id="handler-keeps-its-helpers-doorfault"),
])
def test_the_contract_agrees_with_a_publisher_that_runs(monkeypatch, latches, body, latch, verb):
    """Each publisher-shaped source is run with a client that refuses ONE reservation, then read by the contract: it
    must be named exactly when the refusal latched."""
    src = PUBLISHER.replace("        BODY", textwrap.indent(body, " " * 8)).replace(
        "        LATCH", textwrap.indent(latch, " " * 8)).replace("VERB", verb)
    latched = []
    monkeypatch.setattr(faults, "latch", latched.append)

    def refuse(_rid):
        raise alloc_client.Refused("owner mismatch")

    client = types.SimpleNamespace(Refused=alloc_client.Refused, Unreachable=alloc_client.Unreachable,
                                   TokenUnreadable=alloc_client.TokenUnreadable, release=refuse, renew=refuse)
    namespace = {}
    exec(compile(src, "publisher", "exec"), namespace)
    with contextlib.suppress(door.DoorCancelled):
        namespace["publish"](client, "row-1")
    assert bool(latched) is latches
    _, bad = offenders({"publisher": src})
    assert bool(bad) is latches, bad
    assert all("<- publisher.publish:" in b and b.endswith(f".{verb}()") for b in bad), bad


# -- the lost-reply path, real vendored client ----------------------------------------------------------------------

HOST = "mac-studio"
RID = "pool-row-1"


def _claim():
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="lost-reply", assignee=None)
        return tid, kb.claim_task(conn, tid)


def test_lost_upgrade_reply_cancel_release_succeeds_as_the_pair_and_nothing_waits_for_ttl(fleet, monkeypatch):
    fleet.registry("fcfs")
    fleet.table()
    fleet.token()
    allocd = Allocd()
    ok = ok_door()
    owner = {RID: "kanban"}                                   # allocd's row owner

    def answer(path, body):
        if path == "/admit":
            return 200, {"host": HOST, "reservation_id": RID, "rule": "test"}
        if path == "/demand/authorize":
            assert body.get("existing_reservation_id") == RID
            owner[RID] = f"kanban@{HOST}"                     # allocd retags the row, then the reply is lost
            return 200, {"schema": 1, "workload": "kanban", "host": HOST, "id": body["id"],
                         "reservation_id": RID, "until": time.time() + 90, "reused": False}
        if path == "/demand/lookup":
            return 200, {"schema": 1, "workload": "kanban", "host": HOST, "id": body["id"],
                         "state": "authorized", "reservation_id": RID, "until": time.time() + 90}
        if path == "/release":
            if owner.get(body["reservation_id"]) != body["consumer"]:
                return 403, {"error": "owner mismatch"}
            owner.pop(body["reservation_id"])
            return 200, {"released": True}
        return ok(path, body)

    allocd.answer = answer
    monkeypatch.setenv("ALLOCD_URL", allocd.url)
    monkeypatch.setattr(alloc_client, "_OWNER", {})
    # the gateway's kanban_headroom books the pool lease as the base owner in this same process
    booked = alloc_client.admit("kanban", job_id="pool", ttl_s=90, fallback=False)
    assert booked.reservation_id == RID
    real_call = alloc_client._call

    def lose_authorize_reply(path, *a, **kw):
        result = real_call(path, *a, **kw)
        if path == "/demand/authorize":
            raise alloc_client.TimedOut("TimeoutError: POST /demand/authorize")
        return result

    monkeypatch.setattr(alloc_client, "_call", lose_authorize_reply)
    tid, task = _claim()
    with kbc.connect_closing() as conn:
        with pytest.raises(door.DoorCancelled) as cancelled:
            with door.start(conn, task, HOST, reservation_id=RID, client=alloc_client):
                pytest.fail("an unreceipted lease must never spawn")
    assert not isinstance(cancelled.value, door.DoorFault)
    assert "TTL" not in str(cancelled.value), cancelled.value          # the lease was released, not stranded
    releases = [b for p, b in allocd.calls if p == "/release"]
    assert releases == [{"reservation_id": RID, "consumer": f"kanban@{HOST}"}]
    assert RID not in owner                                             # allocd holds nothing for this start
    assert faults.latched() is None
    assert fleet.pages == []
