#!/usr/bin/env python3
"""Vault-backed model-blind browser autofill tools.

Five model-facing tools (the fork keeps them under these names; upstream folds them into one
``browser_vault``, which is not registered here), available wherever a browser is:

- ``browser_vault_list``  → handles + metadata (for logins this includes the
  identifier — it is NOT a secret; ``browser_vault_fill`` types it with the password). Passwords are
  never returned.
- ``browser_vault_fill``  → server-side fill of the CURRENT page from a vault
  handle: the password field for logins, card fields for payment items (after
  the user confirms), address fields for address items. The secret is
  resolved locally, the page origin must EXACTLY match the item's bound
  origin (pre-checked AND re-asserted synchronously inside the fill script),
  the field is chosen by the ported login-control classifier, injection runs
  exclusively over the supervisor CDP WebSocket (never argv) — or, for a plugin browser with no CDP
  endpoint, through its registered ``BrowserBackend`` (Camofox's REST evaluate) — and the tool
  result reports only ``{filled_fields, kind, origin, success}`` (a login also says whether its
  identifier was filled, ``identifier_filled``) — the
  password never appears in tool results, logs, or the session DB, and its
  exact bytes are registered with the browser-result redaction boundary so
  no later browser tool call can echo them back to the model.
- ``browser_vault_save_login`` / ``browser_vault_unlock`` → the user types a new login, or a password
  manager's master password, into their surface's masked prompt.
- ``browser_vault_enter_code`` → a one-time code for the current page: minted from a saved
  login's authenticator key (same origin binding as a fill, checked before
  the code is generated) or typed by the user into their surface's prompt.

Every page operation is bound to ONE document: the page the navigation driver shows when the operation
starts, marked with an operation witness (``_bound_page``). There is no origin-based tab search.

Ported design from Merit-Systems/OpenInstinct (MIT): opaque-handle vault
autofill (kernel-login-autofill.ts / fill_from_vault.ts).
"""

from __future__ import annotations

import json
import re
import secrets
import logging
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from inspect import signature
from typing import TYPE_CHECKING, Any, Generator, NamedTuple, Optional

from agent.browser_page_backend import BrowserBackend, PageValue, is_page_value
from browser import named
from tools.browser_vault_context import plugin_errors_as_refusal, saved_origins, snapshot_refusal, write_backend_code

if TYPE_CHECKING:
    from browser.supervisor import CDPSupervisor

logger = logging.getLogger(__name__)


# An operation-local document witness, never an origin-based tab selector.
_PAGE_BINDING: ContextVar[Any] = ContextVar("vault_page_binding", default=None)


class _Binding(NamedTuple):
    task_id: str
    key: Any        # agent-browser session key, Browser Use route dict, leased VaultTransaction or plugin page backend
    session: Any    # agent-browser session record (None on Browser Use)
    witness: str
    driver: str = "agent-browser"
    target: Optional[tuple] = None  # Browser Use: (target_id, cdp session_id, daemon pid) at pin time


def _pin_page(task_id):
    from tools.browser_tool import (
        _active_sessions, _last_session_key, _session_info_owned_by_task,
        _is_camofox_mode, _is_browser_use_cli_mode,
    )
    from tools.browser_tool_session import _run_browser_command

    page = _page_backend(task_id)
    if page is not None:
        witness = secrets.token_hex(24)
        seen = _page_eval(page, task_id, f"(window[{json.dumps(witness)}] = true, window.location.href)", secret=False)
        return _Binding(task_id, page, None, witness, "page-backend") if seen.get("success") else None
    # Camofox has no CDP target API: fail closed. Never reuse a stale built-in session
    # while another backend owns navigation.
    if _is_camofox_mode():
        return None
    from tools.browser_use_target import _pin, browser_use_owns
    # The tool handlers (_fenced_page_op) always hold a daemon selection lease here; a direct
    # call without one binds through navigation's driver route instead.
    if browser_use_owns(task_id) and _pin.get() is not None:
        return _pin_selected_target_page(task_id)
    if _is_browser_use_cli_mode():
        return _pin_browser_use_page(task_id)
    key = _last_session_key(task_id)
    session = _active_sessions.get(key)
    if session is None or not _session_info_owned_by_task(session, task_id, key):
        return None
    witness = secrets.token_hex(24)
    result = _run_browser_command(key, "eval", [
        f"window[{json.dumps(witness)}] = true; window.location.href"
    ])
    if not result.get("success"):
        return None
    return _Binding(task_id, key, session, witness)


def _pin_browser_use_page(task_id):
    """Pin the page browser_exec's harness daemon is attached to right now (its current target),
    on the route navigation last drove. Requires that route's vault supervisor."""
    from tools import browser_use_cli as bu
    from browser.supervisor import SUPERVISOR_REGISTRY

    route = bu.last_route(task_id)
    if not route or route.get("supervisor") is None or SUPERVISOR_REGISTRY.get(task_id) is not route["supervisor"]:
        return None
    witness = secrets.token_hex(24)
    seen = bu.driver_eval(task_id, route, f"(window[{json.dumps(witness)}] = true, window.location.href)")
    if not seen:
        return None
    return _Binding(task_id, route, None, witness, "browser-use",
                    (seen["target_id"], seen["session_id"], seen.get("pid")))


def _selected_target_eval(task_id, expression: str) -> dict[str, Any]:
    """Evaluate on the Browser Use target the daemon selection lease pins (validated per call)."""
    try:
        sup = _ensure_supervisor(task_id).evaluate_runtime(expression)
        return {"success": bool(sup.get("ok")), "result": sup.get("result"),
                "error": sup.get("error", "")}
    except Exception as exc:
        return {"success": False, "error": str(exc)}


def _pin_selected_target_page(task_id):
    """Browser Use with a daemon selection lease (_fenced_page_op began it): mark the document on
    the leased target with the operation witness. No lease for this task: refuse."""
    from tools import browser_use_target as target

    tx = target._pin.get()
    if tx is None or tx.task_id != task_id:
        return None
    witness = secrets.token_hex(24)
    seen = _selected_target_eval(task_id, f"(window[{json.dumps(witness)}] = true, window.location.href)")
    if not seen.get("success"):
        return None
    return _Binding(task_id, tx, None, witness, "browser-use-lease", (tx.target,))


def _bound_page(fn):
    call_signature = signature(fn)

    @wraps(fn)
    def bound(*args, **kwargs):
        task_id = call_signature.bind(*args, **kwargs).arguments.get("task_id") or "default"
        # Nested save-login -> fill keeps the document the user approved.
        existing = _PAGE_BINDING.get()
        if existing is not None:
            if existing[0] != task_id or not _binding_is_current(existing):
                return json.dumps({"success": False, "error_type": "page_changed",
                                   "error": "Browser session changed"})
            return fn(*args, **kwargs)
        binding = _pin_page(task_id)
        if binding is None:
            return json.dumps({"success": False, "error_type": "page_binding_required",
                               "error": "No current browser page owned by this task. Navigate first."})
        token = _PAGE_BINDING.set(binding)
        try:
            return fn(*args, **kwargs)
        finally:
            _PAGE_BINDING.reset(token)
    return bound


def _binding_is_current(binding):
    from tools.browser_tool import (
        _active_sessions, _last_session_key, _is_camofox_mode, _is_browser_use_cli_mode,
    )
    if binding.driver == "page-backend":
        return _page_backend(binding.task_id) is binding.key
    if _is_camofox_mode() or _page_backend(binding.task_id) is not None:
        return False
    if binding.driver == "browser-use-lease":
        from tools import browser_use_target as target
        return (target.browser_use_owns(binding.task_id) and target._pin.get() is binding.key
                and target.route_for_task(binding.task_id) is binding.key.route)
    if binding.driver == "browser-use":
        from tools import browser_use_cli as bu
        from browser.supervisor import SUPERVISOR_REGISTRY
        return (_is_browser_use_cli_mode() and bu.last_route(binding.task_id) == binding.key
                and SUPERVISOR_REGISTRY.get(binding.task_id) is binding.key["supervisor"])
    return (not _is_browser_use_cli_mode()
            and _last_session_key(binding.task_id) == binding.key
            and _active_sessions.get(binding.key) is binding.session)


def _driver_eval_bound(binding, expression: str) -> dict[str, Any]:
    """Evaluate in the navigation driver's CURRENT page, only while it is still the pinned document."""
    witness = json.dumps(binding.witness)
    guarded = f"window[{witness}] === true ? ({expression}) : null"
    if binding.driver == "page-backend":
        return _page_eval(binding.key, binding.task_id, guarded, secret=False)
    if binding.driver == "browser-use-lease":
        return _selected_target_eval(binding.task_id, guarded)
    if binding.driver == "browser-use":
        from tools import browser_use_cli as bu
        seen = bu.driver_eval(binding.task_id, binding.key, guarded)
        if not seen or (seen["target_id"], seen["session_id"], seen.get("pid")) != binding.target:
            return {"success": False, "error": "Current browser page changed"}
        return {"success": True, "result": seen.get("value")}
    from tools.browser_tool_session import _run_browser_command
    result = _run_browser_command(binding.key, "eval", [guarded])
    return {"success": bool(result.get("success")),
            "result": (result.get("data") or {}).get("result")}


def _select_bound_document(binding, supervisor) -> tuple[Optional[str], Optional[dict[str, Any]]]:
    """``(page session, refusal)``: put the supervisor on the document that carries the operation
    witness and name the CDP session every later script and keystroke of the operation is pinned to.
    Under a daemon selection lease there is nothing to select: each call is pinned to the leased target."""
    if binding.driver == "browser-use-lease":
        return None, None
    focused = supervisor.focus_page("", accept=f"window[{json.dumps(binding.witness)}] === true")
    if not focused.get("ok") or not focused.get("session_id"):
        return None, _page_changed("Bound document no longer exists")
    # Browser Use names its current target: the supervisor must have selected exactly that one.
    if binding.target is not None and focused.get("target_id") != binding.target[0]:
        return None, _page_changed("Supervisor selected another tab")
    return focused["session_id"], None


def _page_changed(error: str) -> dict[str, Any]:
    return {"success": False, "error_type": "page_changed", "error": error}


# ---------------------------------------------------------------------------
# Availability check
# ---------------------------------------------------------------------------

def _check_vault_available() -> bool:
    """Schema-gate: the vault tools ride with the browser. An empty vault still needs
    browser_vault_save_login so the agent can offer to remember a login the first time it meets a
    form; hiding the tools until an item exists meant nobody ever discovered the feature."""
    from agent.browser_page_registry import list_providers
    from tools.browser_tool_install import check_browser_requirements
    from tools.browser_use_cli import is_browser_use_cli_mode
    # check_browser_requirements() is False by design in Browser Use mode (browser_exec replaces the
    # built-in surface); the vault serves both stacks.
    return bool(is_browser_use_cli_mode() or _check_fn_cached(check_browser_requirements) or list_providers())


# ---------------------------------------------------------------------------
# JS evaluation plumbing (server-side; results never carry secret values)
# ---------------------------------------------------------------------------

# A secret-bearing script runs inside this wrapper on a page backend, so a page exception is answered
# in-page and its message (which may quote the script) never reaches the backend's error path or logs.
_PAGE_FILL_FAILED = {"hermes_vault_eval_failed": True}
# Null-prototype like every vault verdict (see ``agent.vault_login_classifier._ORIGIN_GUARD_JS``).
_PAGE_FILL_FAILED_JS = "{ __proto__: null, hermes_vault_eval_failed: true }"

# Read-back pacing. A framework commits on its own schedule, so one read is a guess: 500 ms (~30
# frames) is where a real commit has happened or is not coming. Polling beats a single sleep because a
# mask or a late revert can write the value twice.
# The read-back is a sample, so a revert shorter than the gap between two samples is not seen. 10 ms
# is under one frame; on a remote browser the CDP round trip is the real gap. A watcher inside the page
# would not close it: an input listener never fires on a programmatic revert, MutationObserver does not
# see the value property, a value-setter hook fights React's own tracker on that property, and a script
# that waits needs a backend that awaits promises (a plugin page backend's evaluate does not promise
# to) and a page whose timers run (a background tab's run about once a second). So every vault script
# answers synchronously, and the supervisor runs them without ``awaitPromise``: an awaited result is
# resolved through the page's own ``then``, which a page can define on ``Object.prototype``.
_FILL_VERIFY_INTERVAL_S = 0.01
_FILL_VERIFY_CEILING_S = 0.5
# A value counts as kept only once every field has read back right for this long without a miss:
# a framework can show the value for a frame and revert it on its next commit.
_FILL_VERIFY_STABLE_S = 0.2

@dataclass(frozen=True)
class _Pin:
    """The page channel a running vault operation checked its origin on: the plugin page backend
    (``page``), or the CDP supervisor (``page`` None) on page session ``session``."""

    page: Optional[BrowserBackend]
    session: Optional[str]


# The channel the running fill or enter_code validated. Every script of it goes there: the
# inspection, the write, each focus check, the read-back that carries the expected values, and the
# cleanup. The supervisor refuses a session it has moved off (focus_page, a reconnect), and
# ``_eval_channel`` refuses once ``_page_backend`` names another channel, so no script runs on a page
# the operation never inspected. None = no operation is running.
_fill_pin: ContextVar[Optional[_Pin]] = ContextVar("vault_fill_pin", default=None)

_MOVED = {"success": False, "error_type": "supervisor_required",
          "error": "The browser moved to another tab or is reconnecting since the page origin was checked. "
                   "Nothing was written; retry in a moment."}
_NO_SUPERVISOR = {"success": False, "error_type": "supervisor_required",
                  "error": "Vault fill requires the supervised browser session (direct CDP WebSocket), and this "
                           "task has none. Any other path would place the credential in subprocess argv, so it is "
                           "never used for secrets. Open the page in the Hermes-managed browser and retry."}
# The same move refused at a keystroke: by then the JS write (the password) and any earlier keys are on
# the page the origin check passed, so only what is left is withheld.
_MOVED_WHILE_TYPING = ("The browser moved to another tab or is reconnecting since the page origin was checked. "
                       "Nothing further was typed; retry in a moment.")

# Per-key pacing for a masked field. A mask processes keystrokes as they arrive, so a value typed
# one character at a time (60 ms apart, roughly a fast human) survives where a bulk insert loses
# characters. Only used after a bulk insert read back as a mismatch.
_TYPE_PER_KEY_DELAY_S = 0.06


def _page_backend(task_id: str) -> Optional[BrowserBackend]:
    """The page this operation runs on when it is not the task's CDP session: the Desktop in-app browser
    page pinned for a ``target='preview'`` operation, else the plugin browser holding this task's live page
    (e.g. Camofox), else None."""
    from agent.browser_page_registry import backend_for_task
    from tools.browser_vault_preview import active_page
    return active_page() or backend_for_task(task_id)


def _page_eval(backend: BrowserBackend, task_id: str, expression: str, *, secret: bool) -> dict[str, PageValue]:
    """Evaluate on a plugin page backend. On the secret path every failure gets fixed text."""
    if secret:
        expression = ("(() => { try { return (" + expression + "); } catch (_) { return "
                      + _PAGE_FILL_FAILED_JS + "; } })()")
    try:
        result = backend.evaluate(task_id, expression, secret=secret)
        if not is_page_value(result):
            raise ValueError("Expected JSON data from the browser")
    except Exception as exc:  # health: allow BLE001 -- plugin failure becomes a typed refusal
        detail = "" if secret else f": {str(exc)[:200]}"
        return {"success": False, "error_type": "eval_failed",
                "error": f"The {backend.name} browser could not run the vault script{detail}"}
    if secret and _parse_json_result(result) == _PAGE_FILL_FAILED:
        return {"success": False, "error_type": "eval_failed",
                "error": f"The {backend.name} browser could not run the vault script"}
    return {"success": True, "result": result}


@dataclass(frozen=True)
class _CheckedPage:
    """A page origin and the channel it was checked on: the plugin page backend (``page``), or the
    CDP page session (``session``). ``session`` is None when there is no session to check: a plugin
    page backend owns its page, and without a supervisor there is no CDP."""

    origin: str
    session: Optional[str] = None
    page: Optional[BrowserBackend] = None


def _holds_checked_session(task_id: str, checked: Optional[str]) -> bool:
    """True when the CDP side still holds ``checked``: the supervisor is on that session, or there is
    neither a supervisor nor a checked session (nothing to move)."""
    try:
        supervisor = _ensure_supervisor(task_id)
    except Exception as exc:  # health: allow BLE001 -- a lost selection lease is a moved channel
        logger.debug("vault fill: supervisor unavailable (%s)", exc)
        return False
    if supervisor is None:
        return checked is None
    return checked is not None and supervisor.current_page_session() == checked


@contextmanager
def _stamps_removed(task_id: str, nonce: str) -> Generator[None, None, None]:
    """Remove the stamps of the inspection ``nonce`` on every exit of the operation that made them.

    Each operation stamps under its own attribute name, so nothing else ever removes them, and a
    stamp left behind lets a later read address the control the vault targeted. Runs inside the
    pinned block, on the channel the operation checked; a failed or refused removal leaves the
    result as is. After a channel move the removal is refused by design (sending it to the new
    channel would act on a page the operation never inspected), so the old page keeps its stamps.
    It still runs while a human holds the Bot Desktop screen (see ``_fenced_page_op``).
    """
    from agent.vault_login_classifier import build_unstamp_js
    try:
        yield
    finally:
        _unstamp(task_id, build_unstamp_js(nonce))


def _unstamp(task_id: str, expression: str) -> None:
    """Send the stamp cleanup to the document that was stamped. A bound operation sends it on its pinned
    CDP session: the navigation driver refuses while a human holds the screen, or shows another tab."""
    binding, pin = _PAGE_BINDING.get(), _fill_pin.get()
    if binding is None or pin is None or pin.session is None:
        _eval_js(task_id, expression)
        return
    try:
        _ensure_supervisor(task_id).evaluate_runtime(_witnessed(binding, expression), session_id=pin.session,
                                                     await_promise=False)
    except Exception as exc:  # health: allow BLE001 -- a failed cleanup leaves the operation's result as is
        logger.debug("vault fill: stamp cleanup failed (%s)", type(exc).__name__)


def _witnessed(binding, expression: str) -> str:
    """``expression``, run only in the bound document; any other answers as a page that navigated."""
    return (f"window[{json.dumps(binding.witness)}] === true ? ({expression}) : "
            "({ __proto__: null, refused: 'origin_changed' })")


@contextmanager
def _pinned_page_session(task_id: str, checked: _CheckedPage) -> Generator[Optional[dict[str, Any]], None, None]:
    """Pin every eval inside this block to the channel the origin check ran on.

    The pin is that plugin page or CDP session, not the one current when the block is entered: a
    reconnect or a ``focus_page`` in between (a payment prompt can last minutes) moves the
    supervisor to a tab the origin check never looked at, and a plugin page that closed or opened
    moves the operation between the plugin and CDP. ``_eval_channel`` holds every script inside the
    block to the same channel, because ``enter_code`` waits for the user while inside it.
    Yields the refusal to return when the channel is no longer the checked one (the supervisor moved,
    is reconnecting or is gone, a plugin page came or went), or when there was a supervisor but no
    session to check. A bound operation (``_bound_page``) selects its own document here instead.
    """
    page = _page_backend(task_id)
    binding = _PAGE_BINDING.get()
    session, refusal = checked.session, None
    if page is not checked.page:
        refusal = dict(_MOVED)
    elif page is None and binding is not None:
        # The bound document is the page, whatever tab the supervisor was on: select it now.
        session, refusal = _bound_session(task_id, binding)
    elif page is None and not _holds_checked_session(task_id, session):
        refusal = dict(_MOVED)
    token = _fill_pin.set(_Pin(checked.page, session))
    try:
        yield refusal
    finally:
        _fill_pin.reset(token)


def _bound_session(task_id: str, binding) -> tuple[Optional[str], Optional[dict[str, Any]]]:
    """``_select_bound_document`` on the task's supervisor, or the refusal when there is none."""
    try:
        supervisor = _ensure_supervisor(task_id)
    except Exception as exc:  # health: allow BLE001 -- reported as supervisor_required
        logger.debug("vault fill: supervisor unavailable (%s)", exc)
        supervisor = None
    if supervisor is None:
        return None, dict(_NO_SUPERVISOR)
    return _select_bound_document(binding, supervisor)


def _eval_channel(task_id: str) -> tuple[BrowserBackend | None, str | None, dict[str, PageValue] | None]:
    """``(page backend or None for CDP, CDP session to pin, refusal)`` for the next script. Inside a
    pinned block the channel is the checked one; a channel that changed since is refused, so a
    script is never re-routed between the plugin page and the supervisor mid-operation. A bound
    operation is refused once its navigation driver, session or route is not the one it started on."""
    binding = _PAGE_BINDING.get()
    if binding is not None and (binding.task_id != task_id or not _binding_is_current(binding)):
        return None, None, _page_changed("Browser session changed")
    page = _page_backend(task_id)
    pin = _fill_pin.get()
    if pin is None:
        return page, None, None
    if page is not pin.page:
        return None, None, dict(_MOVED)
    if binding is None and page is None and pin.session is None and _ensure_supervisor(task_id) is not None:
        # Checked with no CDP session (no supervisor then, or one mid-reconnect): a script sent with no
        # session would run on whatever tab a supervisor attached since holds.
        return None, None, dict(_MOVED)
    return page, pin.session, None


def _eval_js(task_id: str, expression: str) -> dict[str, Any]:
    """Evaluate NON-SECRET JS on the current page (inspection, origin reads).

    During a bound operation it runs in the navigation driver's current document, guarded by the
    operation witness. Otherwise on the plugin browser holding the task's page, else over the task's CDP
    supervisor; without either the call reports it. Never use this for an expression that embeds a
    secret: a driver places it in subprocess argv. Those go by :func:`_eval_js_secret`.
    """
    page, session, refusal = _eval_channel(task_id)
    if refusal is not None:
        return refusal
    binding = _PAGE_BINDING.get()
    if binding is not None:
        return _driver_eval_bound(binding, expression)
    if page is not None:
        return _page_eval(page, task_id, expression, secret=False)
    try:
        supervisor = _ensure_supervisor(task_id)
    except Exception as exc:  # health: allow BLE001 -- no selection lease: reported, never another browser
        return {"success": False, "error": str(exc)}
    if supervisor is None:
        return {"success": False, "error": "no supervised browser session for this task; open the page first"}
    sup = _supervisor_eval(supervisor, task_id, expression, session)
    if sup.get("ok"):
        return {"success": True, "result": sup.get("result")}
    return {"success": False, "error": str(sup.get("error") or "evaluate failed")}


def _supervisor_eval(supervisor, task_id: str, expression: str, session: Optional[str]) -> dict[str, Any]:
    """Run a script on the supervisor. A daemon selection lease pins every call to its own target and
    takes no page session."""
    from tools.browser_use_target import _pin

    tx = _pin.get()
    if tx is not None and tx.task_id == task_id:
        return supervisor.evaluate_runtime(expression)
    return supervisor.evaluate_runtime(expression, session_id=session, await_promise=False)


def _ensure_supervisor(task_id: str):
    """The supervisor for ``task_id``, attaching one on demand for a LOCAL built-in browser session.

    Cloud/CDP-override sessions and browser_exec attach their supervisor when the session is created;
    a local agent-browser ``--session`` has no ``cdp_url`` of its own, so nothing did. Ask the daemon
    for the packaged Chromium's endpoint (``get cdp-url``: same daemon, same reaper) and attach.
    Returns None when no endpoint is reachable; the fill then refuses rather than touching argv."""
    from browser.supervisor import SUPERVISOR_REGISTRY
    from tools.browser_use_target import browser_use_owns, supervisor_for_task

    binding = _PAGE_BINDING.get()
    if binding is not None and binding.driver == "browser-use":
        # Only the supervisor browser_exec attached for this route; never start a browser to find one.
        return binding.key["supervisor"]
    if browser_use_owns(task_id):
        return supervisor_for_task(task_id)
    from tools.browser_tool import _active_sessions, _last_session_key
    task_id = _last_session_key(task_id)
    supervisor = SUPERVISOR_REGISTRY.get(task_id)
    if supervisor is not None:
        return supervisor
    if task_id not in _active_sessions:
        return None  # asking the daemon for an endpoint would open a browser this task never opened
    from tools.browser_tool_cdp import _get_dialog_policy_config, _resolve_cdp_override
    from tools.browser_tool_session import _run_browser_command

    res = _run_browser_command(task_id, "get", ["cdp-url"])
    cdp_url = str(((res or {}).get("data") or {}).get("cdpUrl") or "") if (res or {}).get("success") else ""
    if not cdp_url:
        return None
    policy, timeout_s = _get_dialog_policy_config()
    try:
        return SUPERVISOR_REGISTRY.get_or_start(task_id=task_id, cdp_url=_resolve_cdp_override(cdp_url),
                                                dialog_policy=policy, dialog_timeout_s=timeout_s)
    except Exception as exc:
        logger.debug("vault fill: supervisor attach to local session failed (%s)", exc)
        return None


def _eval_js_secret(task_id: str, expression: str) -> dict[str, Any]:
    """Evaluate a SECRET-BEARING JS expression. Supervisor CDP-WS only.

    Fails closed: there is deliberately NO subprocess path, because that would
    place the expression — and therefore the credential bytes — in argv,
    visible to any process listing. When no supervisor session is available
    the caller gets a typed refusal (``error_type='supervisor_required'``) and
    nothing is written. A plugin browser holding the task's page (no CDP endpoint) carries the
    expression over its own transport instead; see ``agent.browser_page_backend``.
    Inside a pinned block the script goes only to the checked channel (``_eval_channel``).
    In a bound operation the driver must still show the bound document right before every such script,
    and the script itself runs only where the operation witness is.
    """
    binding = _PAGE_BINDING.get()
    page, session, refusal = _eval_channel(task_id)
    if refusal is not None:
        return refusal
    supervisor = None
    if page is None:
        try:
            supervisor = _ensure_supervisor(task_id)
        except Exception as exc:
            logger.debug("vault fill: supervisor unavailable (%s)", exc)

    if page is None and supervisor is None:
        return dict(_NO_SUPERVISOR)

    taken = _human_lease_refusal(task_id)
    if taken is not None:
        return taken

    if binding is not None:
        # The driver's document again, after any human prompt or backend resolution. The secret-bearing
        # script itself never goes through the driver.
        if not _eval_js(task_id, "true").get("result"):
            return _page_changed("Current browser page changed")
        if page is None and session is None:
            session, refusal = _select_bound_document(binding, supervisor)
            if refusal is not None:
                return refusal
        expression = _witnessed(binding, expression)
    if page is not None:
        return _page_eval(page, task_id, expression, secret=True)
    assert supervisor is not None
    try:
        sup = _supervisor_eval(supervisor, task_id, expression, session)
    except Exception as exc:  # health: allow BLE001 -- its text can quote the expression, i.e. the secret
        logger.debug("vault fill: secret-bearing evaluate raised %s", type(exc).__name__)
        return {"success": False, "error_type": "eval_failed", "outcome": "unknown",
                "error": "The browser could not run the vault script."}
    if sup.get("ok"):
        return {"success": True, "result": sup.get("result"), "document": sup.get("document")}
    return {
        "success": False,
        "outcome": sup.get("outcome", "unknown"),
        "error_type": "supervisor_required"
        if "supervisor" in str(sup.get("error") or "").lower() or sup.get("code") == "session_changed"
        else "eval_failed",
        "error": str(sup.get("error") or "eval failed"),
    }


def _human_lease_refusal(task_id: str) -> Optional[dict[str, Any]]:
    """The refusal for a write while a human holds the Bot Desktop screen, else None.

    Re-admit at every WRITE: the handler-level fence (_fenced_page_op) admitted before a possibly
    human-length prompt (enter_code waits for the user's code) or a run of focus checks; a takeover
    since must refuse before the credential lands in a page the human is now typing into. The outer
    epoch check only discards the result, and a fill is a side effect, not a result.
    """
    from tools.browser_vault_preview import active_page
    if active_page() is not None or not _bot_desktop_browser_session(task_id):
        return None
    from bots.desktop import lease as _bd_lease
    try:
        _bd_lease.assert_agent_may_act()
    except _bd_lease.HumanHasControl as exc:
        return {"success": False, "error_type": "human_has_control", "error": str(exc)}
    return None


def _parse_json_result(raw: Any) -> Any:
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            return raw
    return raw


def _current_page_origin(task_id: str) -> Optional[str]:
    res = _eval_js(task_id, "window.location.href")
    if not res.get("success"):
        return None
    href = str(res.get("result") or "").strip().strip('"').strip("'")
    if not href or href == "about:blank":
        return None
    try:
        from agent.vault_store import normalize_origin

        return normalize_origin(href)
    except Exception:
        return None


def _deep_probe(selector: str) -> str:
    """A JS expression truthy when ``selector`` matches in the document or any open shadow root."""
    return ("((s) => { const w = (r) => r.querySelectorAll(s).length !== 0 || "
            "Array.from(r.querySelectorAll('*')).some((e) => e.shadowRoot && w(e.shadowRoot)); return w(document); })("
            + json.dumps(selector) + ")")


# Input.insertText types into whatever holds focus, and a frame on the page (another origin, its own
# process) can take focus between the focus check and the keystroke. Such a page gets the JS write,
# which addresses the stamped control itself; the focus check refuses a frame that appears later. A
# hidden frame counts too: refusing the keystroke there costs nothing.
_FRAME_PROBE = _deep_probe("iframe, frame, object, embed")


def _current_page_check(task_id: str) -> Optional[_CheckedPage]:
    """The current page's origin, read on the channel current now (the plugin page, or the session the
    supervisor holds) and returned with it. The read is pinned to that channel, so a reconnect or a
    plugin page coming or going during the read cannot answer for another tab. A bound operation reads
    its bound document and has no session yet: ``_pinned_page_session`` selects it."""
    page = _page_backend(task_id)
    if _PAGE_BINDING.get() is not None:
        origin = _current_page_origin(task_id)
        return _CheckedPage(origin, None, page) if origin else None
    supervisor = None if page is not None else _ensure_supervisor(task_id)
    session = supervisor.current_page_session() if supervisor is not None else None
    token = _fill_pin.set(_Pin(page, session))
    try:
        origin = _current_page_origin(task_id)
    finally:
        _fill_pin.reset(token)
    return _CheckedPage(origin, session, page) if origin else None


def _unreadable_page_refusal(task_id: str, no_page_error: str) -> dict[str, Any]:
    """The refusal when no page origin could be read: why, when the browser itself is the cause.

    A browser the vault cannot reach (no CDP endpoint, e.g. a direct Browser Use Cloud session) or
    cannot read (Lightpanda, whose single page the supervisor never binds) would otherwise be told to
    open a login page that is already open. ``no_page_error`` is the text when the browser is fine, and
    when no browser is open yet (no session record): then no page is open either."""
    if _page_backend(task_id) is None:
        # health: allow PLC0415 -- browser.session loads the config module; tool registration imports this file
        from browser.session import session_for_task
        session = session_for_task(task_id)
        if (session.get("features") or {}).get("lightpanda"):
            return {"success": False, "error_type": "engine_unsupported",
                    "error": ("browser_vault cannot read or fill pages on the Lightpanda engine. Set "
                              "browser.engine to auto (Chromium) to use saved logins.")}
        if session and _ensure_supervisor(task_id) is None:
            return {"success": False, "error_type": "supervisor_required",
                    "error": ("browser_vault needs a browser it reaches over CDP, and this session's browser "
                              "exposes none (a direct Browser Use Cloud session, for example). Use the local "
                              "browser, `/browser connect`, or a browser provider with a CDP endpoint.")}
    return {"success": False, "error": no_page_error}


def _bound_page_origin(task_id: str, meta: Any, path: str = "bound") -> _CheckedPage | dict[str, Any]:
    """The origin guard every fill of a stored secret (password, one-time code, card, address) passes
    BEFORE the backend resolves any value: the checked page (origin + the session it was checked on)
    when its origin is one of the item's saved origins, else the refusal to return. Manager items may
    bind several websites; matching is exact and nothing wildcard or parent-domain is inferred. The
    caller pins the checked session and hands the origin to ``build_fill_js``, which re-asserts it
    inside the page immediately before the write (navigation between check and fill).
    ``approved_page`` (a payment card with no saved website) accepts the current https page: the user
    approves that page for the one fill."""
    allowed = saved_origins(meta)
    if path != "approved_page" and not allowed:
        return {"success": False, "error_type": "no_origin",
                "error": f"Vault item {meta.id!r} has no bound origin; {meta.kind} items are filled only on "
                         "the site they were saved for."}
    page = _current_page_check(task_id)
    if page is None:
        return _unreadable_page_refusal(task_id, "Could not determine the current page origin. Navigate to the login page first.")
    if path == "approved_page":
        if not page.origin.startswith("https://"):
            return {"success": False, "error_type": "origin_mismatch",
                    "error": f"Refused: {page.origin} is not an https page. A card is filled only on https checkouts."}
        return page
    if page.origin not in allowed:
        return {"success": False, "error_type": "origin_mismatch",
                "error": (f"Refused: current page origin ({page.origin}) does not match the vault item's bound "
                          f"origin(s) ({', '.join(allowed)}). Vault fills only run on the exact origin(s) the "
                          "credential was saved for.")}
    return page


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------

def browser_vault_list() -> str:
    """List login handles + metadata across every enabled backend. Passwords are never included.

    A locked external manager contributes no items; instead it is reported under ``locked`` so the
    agent knows to call browser_vault_fill (which prompts the user to unlock) or tell the user.
    """
    from agent.vault_backends import enabled_backends
    from agent.vault_backends.unlock import can_prompt_here

    items, locked, errors = [], [], []
    for backend in enabled_backends():
        if backend.needs_unlock and not backend.is_unlocked():
            locked.append({"backend": backend.name, "display_name": backend.display_name,
                           "unlock": "browser_vault_unlock" if can_prompt_here() else "unavailable_in_this_session"})
            continue
        try:
            metas = backend.list_items()
        except Exception as exc:
            errors.append({"backend": backend.name, "error": str(exc)[:200]})
            continue
        for meta in metas:
            entry = {"handle": meta.id, "backend": backend.name, "label": meta.label, "kind": meta.kind,
                     "origin": meta.origin, "available": _fill_path(meta) is not None}
            if len(meta.allowed_origins) > 1:
                entry["allowed_origins"] = list(meta.allowed_origins)
            for key in ("category", "vault", "last4"):
                if getattr(meta, key, None):
                    entry[key] = getattr(meta, key)
            if not meta.fill_supported:
                entry["fill_supported"] = False
            elif meta.kind == "payment" and not meta.origin:
                entry["origin_binding"] = "the user approves the exact https page for each fill"
            if meta.has_otp or backend.needs_unlock:
                entry["two_factor"] = "automatic" if meta.has_otp else "automatic if the manager stores a TOTP seed, else the user is asked"
            if meta.identifier:
                entry["identifier"] = meta.identifier
                entry["identifier_type"] = meta.identifier_type
            items.append(entry)
    out: dict[str, Any] = {"success": True, "items": items}
    if not items:
        out["hint"] = ("No saved logins. On a login page, call browser_vault_save_login to ask the user to save one. "
                       "Never type a password yourself or ask for one in chat, even if it is shown on the page.")
    if locked:
        out["locked"] = locked
    if errors:
        out["errors"] = errors
    return json.dumps(out, ensure_ascii=False)


def _prompt_unavailable(kind: str, fallback: str) -> str:
    """No surface answered a vault prompt (no client attached, a client without the card, a timeout).
    That is not a user decline, so the agent must not be told the user declined or not to ask again."""
    return json.dumps({"success": False, "error_type": "prompt_unavailable",
                       "error": (f"No client answered the {kind} prompt (none is attached, it cannot show the card, "
                                 f"or nobody responded in time). Tell the user to {fallback}.")})


def browser_vault_unlock(backend_name: str) -> str:
    """Ask the user (via the surface's masked prompt) to unlock an external manager for this session."""
    from agent.vault_backends import enabled_backends
    # health: allow PLC0415 -- the vault store costs ~30 ms at tool discovery; only a vault call needs it
    from agent.vault_backends.unlock import VaultPromptUnavailable, can_prompt_here, get_unlock_prompt_callback

    backend = next((b for b in enabled_backends() if b.name == backend_name and b.needs_unlock), None)
    if backend is None:
        return json.dumps({"success": False, "error": f"No unlockable vault backend named {backend_name!r}."})
    if backend.is_unlocked():
        return json.dumps({"success": True, "backend": backend.name, "already_unlocked": True})
    if not can_prompt_here():
        return json.dumps({"success": False, "error_type": "unlock_unavailable",
                           "error": (f"{backend.display_name} is locked and this session cannot prompt for the "
                                     "master password (headless/cron/API). Unlock it from an interactive Hermes "
                                     "session or the Desktop app first.")})
    prompt = get_unlock_prompt_callback()
    try:
        master = prompt(backend.name, backend.display_name) if prompt else ""
    except VaultPromptUnavailable:
        return _prompt_unavailable("unlock", f"unlock {backend.display_name} from an interactive Hermes session "
                                             "or the Desktop app first")
    if not master:
        return json.dumps({"success": False, "error_type": "unlock_cancelled",
                           "error": f"The user declined to unlock {backend.display_name}."})
    try:
        unlock_fn = getattr(backend, "unlock", None)
        if not callable(unlock_fn):
            raise RuntimeError(f"{backend.display_name} does not support interactive unlock.")
        unlock_fn(master)
    except Exception as exc:
        return json.dumps({"success": False, "error_type": "unlock_failed", "error": str(exc)[:300]})
    finally:
        del master
    return json.dumps({"success": True, "backend": backend.name})


@_bound_page
def browser_vault_save_login(label: str = "", task_id: Optional[str] = None) -> str:
    """Ask the user (masked prompt on their surface) for the login of the CURRENT page, store it in the local
    vault bound to that origin, and fill the login at once. The values never enter the conversation."""
    # health: allow PLC0415 -- surfaces swap these callbacks per turn; the names are read at call time
    from agent.vault_backends.unlock import (VaultPromptUnavailable, can_prompt_here,
                                              get_save_login_prompt_callback)
    from agent.vault_store import get_vault_store

    effective_task_id = task_id or "default"
    origin = _current_page_origin(effective_task_id)
    if not origin:
        return json.dumps(_unreadable_page_refusal(
            effective_task_id, "Open the site's login page first; the login is saved for that page's origin."))
    prompt = get_save_login_prompt_callback()
    if prompt is None or not can_prompt_here():
        return json.dumps({"success": False, "error_type": "prompt_unavailable",
                           "error": (f"This session cannot ask the user for a login (headless/cron/API). Tell them to run "
                                     f"`hermes vault add` or use Desktop → Settings → Passwords & Logins for {origin}.")})
    host = origin.split("://", 1)[-1]
    site = label.strip() or host
    try:
        answer = prompt(origin, host)  # the prompt names the site by host: the user recognises URLs, not agent labels
    except VaultPromptUnavailable:
        return _prompt_unavailable("save-login", "run `hermes vault add` or use Desktop → Settings → "
                                                 f"Passwords & Logins for {origin}")
    if not answer or not answer.get("password") or not answer.get("identifier"):
        return json.dumps({"success": False, "error_type": "save_declined",
                           "error": "The user chose not to save a login for this site. Do not ask again this turn."})
    identifier = str(answer["identifier"]).strip()
    id_type = "email" if "@" in identifier else ("phone" if _looks_like_phone(identifier) else "username")
    try:
        meta = get_vault_store().add_item("login", site, {"identifier_type": id_type, "identifier": identifier,
                                                        "password": str(answer["password"])}, origin=origin)
    except Exception as exc:
        return json.dumps({"success": False, "error_type": "save_failed", "error": str(exc)[:200]})
    finally:
        answer.clear()
    filled = json.loads(browser_vault_fill(meta.id, task_id=effective_task_id))
    return json.dumps({"success": True, "handle": meta.id, "origin": origin, "identifier": identifier,
                       "identifier_type": id_type, "fill": filled,
                       "next": filled.get("next") or "The login is saved but the fill did not land (see fill); call "
                                                     "browser_vault_fill with this handle once the form is ready."},
                      ensure_ascii=False)


# Digits with the separators people type a number with ("+48 600 100 200", "(600) 100-200").
# The + may lead, or follow one "(" ("(+48) 600 ..."), as the tel read-back allows; nowhere else.
_RE_PHONE = re.compile(r"(?:\(\s*)?\+?[\d\s().-]+")


def _looks_like_phone(identifier: str) -> bool:
    """A typed phone number, however it is grouped: the fill reads a phone back as ``tel``, which
    lets a site's mask regroup the digits. Seven digits at least, so a short numeric handle stays a
    username. The identifier itself is stored as typed."""
    return bool(_RE_PHONE.fullmatch(identifier)) and sum(ch.isdigit() for ch in identifier) >= 7


def _saved_login(handle: str) -> tuple[Any, Any]:
    """(backend, meta) for a vault handle, or (None, None) when nothing is saved under it (or its manager is
    locked): enter_code then asks the user instead of minting a code."""
    from agent.vault_backends import UnlockRequired, backend_for_handle

    backend = backend_for_handle(handle) if handle else None
    if backend is None:
        return None, None
    try:
        return backend, backend.get_meta(handle)
    except UnlockRequired:
        return backend, None


@_bound_page
@plugin_errors_as_refusal
def browser_vault_enter_code(handle: str = "", task_id: Optional[str] = None) -> str:
    """Second factor: fill the one-time code the CURRENT page asks for. If the saved login (``handle``) has an
    authenticator seed, the code is minted server-side and nobody is asked; otherwise the user is prompted on
    their surface for the code their phone/email/app shows. The code goes into the page over the supervisor
    socket and never enters the conversation. A saved login's code is only minted on its saved origin(s)."""
    effective_task_id = task_id or "default"
    backend, meta = _saved_login(handle)
    if meta is not None and _fill_path(meta) != "bound":
        backend = meta = None  # a card or reference item holds no login code: ask the user
    if meta is not None:
        page = _bound_page_origin(effective_task_id, meta)
        if isinstance(page, dict):
            if page.get("error_type") == "origin_mismatch":
                page["next"] = ("If this page asks for the code of a different account, call browser_vault_enter_code "
                                "without a handle so the user is asked.")
            return json.dumps(page)
    else:
        page = _current_page_check(effective_task_id)
        if page is None:
            return json.dumps(_unreadable_page_refusal(effective_task_id, "No page with a code field is open."))
    with _pinned_page_session(effective_task_id, page) as unpinned:
        if unpinned is not None:
            return json.dumps(unpinned)
        nonce = secrets.token_hex(8)
        with _stamps_removed(effective_task_id, nonce):
            return _enter_code_on_page(backend, handle, meta, page.origin, effective_task_id, nonce)


def _enter_code_on_page(backend: Any, handle: str, meta: Any, origin: str, effective_task_id: str,
                        nonce: str) -> str:
    """Inspect the page for its code field (stamping under ``nonce``) and write the code (minted, else
    asked of the user)."""
    from agent.redact import register_vault_redaction_value
    # health: allow PLC0415 -- the vault store costs ~30 ms at tool discovery; only a vault call needs it
    from agent.vault_backends.unlock import VaultPromptUnavailable, can_prompt_here, get_code_prompt_callback
    from agent.vault_login_classifier import (LoginControl, build_fill_js, build_inspection_js, build_otp_fills,
                                              classify_otp_controls)

    site = origin.split("://", 1)[-1]
    inspect = _eval_js(effective_task_id, build_inspection_js(nonce))
    raw_controls = _parse_json_result(inspect.get("result")) if inspect.get("success") else None
    if isinstance(raw_controls, str):
        raw_controls = _parse_json_result(raw_controls)
    otp_controls = classify_otp_controls([LoginControl.from_dict(r) for r in (raw_controls or []) if isinstance(r, dict)])
    if not otp_controls:
        return json.dumps({"success": False, "error_type": "no_code_field",
                           "error": ("No one-time-code field on the current page. If the site wants a passkey, hardware key or "
                                     "an approval tap in an app, tell the user to complete it on their device and wait for the page to move on.")})

    def write(code: str, source: str) -> str:
        register_vault_redaction_value(code)
        fills = build_otp_fills(otp_controls, code)
        result = _eval_js_secret(effective_task_id, build_fill_js(fills, expected_origin=origin, nonce=nonce))
        del code
        if not result.get("success"):
            failed = {"success": False, "outcome": result.get("outcome", "unknown"),
                      "error": str(result.get("error") or "fill failed")[:200]}
            if result.get("error_type"):
                failed["error_type"] = result["error_type"]
            return json.dumps(failed)
        parsed = _parse_json_result(result.get("result"))
        if isinstance(parsed, str):
            parsed = _parse_json_result(parsed)
        if isinstance(parsed, dict) and parsed.get("refused") == "origin_changed":
            return json.dumps({"success": False, "error_type": "origin_changed", "error": "The page navigated before the code could be entered. Nothing was written."})
        filled = int(parsed.get("filled", 0)) if isinstance(parsed, dict) else 0
        return json.dumps({"success": bool(filled), "filled_fields": filled, "origin": origin, "source": source,
                           "next": "Submit the form (many sites auto-submit when the last digit lands)."})

    if meta is not None:  # a saved login on its bound origin: mint + write inside the backend's fill_context
        written = write_backend_code(backend, handle, meta, origin, lambda code: write(code, backend.name))
        if written is not None:
            return written
    prompt = get_code_prompt_callback()
    if prompt is None or not can_prompt_here(prompt):
        return json.dumps({"success": False, "error_type": "prompt_unavailable",
                           "error": (f"{site} asks for a one-time code and this session cannot ask the user (headless/cron/API). "
                                     "Save an authenticator key for this login so codes can be generated automatically.")})
    try:
        code = (prompt(site, "") or "").strip().replace(" ", "").replace("-", "")
    except VaultPromptUnavailable:
        return _prompt_unavailable("one-time-code", "enter the code on the page themselves, or save an "
                                                    "authenticator key for this login")
    if not code:
        return json.dumps({"success": False, "error_type": "code_declined",
                           "error": "The user did not enter a code. Do not ask again this turn."})
    return write(code, "user")


@_bound_page
@plugin_errors_as_refusal
def browser_vault_fill(handle: str, task_id: Optional[str] = None, *, with_identifier: bool = True) -> str:
    """Fill the current page from a vault handle: the identifier and the password of a login, card fields
    of a payment item (one human approval per fill, naming the page), address fields of an address item.

    The identifier is typed as trusted browser input: a normal input tool writes the value into
    the DOM without React/Vue/MUI accepting it, and the page then re-renders the field empty. The
    password goes by the guarded JS write on its stamped control (never a keystroke, which lands
    wherever focus is). Both are read back. A card or address item goes by the same JS write:
    the login identifier is the only value ever typed.
    Pass ``with_identifier=False`` to write the password only.
    The password is resolved server-side and never enters a result; the result reports only
    counts and metadata.
    """
    from agent.vault_backends import UnlockRequired, backend_for_handle

    effective_task_id = task_id or "default"
    backend = backend_for_handle(handle)
    if backend is not None and backend.needs_unlock and not backend.is_unlocked():
        unlocked = json.loads(browser_vault_unlock(backend.name))
        if not unlocked.get("success"):
            return json.dumps(unlocked)

    try:
        meta = backend.get_meta(handle) if backend is not None else None
    except UnlockRequired:
        return json.dumps({"success": False, "error_type": "unlock_required",
                           "error": f"{backend.display_name} locked again; call browser_vault_unlock."})
    if backend is None or meta is None:
        return json.dumps(
            {
                "success": False,
                "error": (
                    f"No vault item with handle {handle!r}. Use browser_vault_list. "
                    "To save a credential: run `hermes vault add` in a terminal, or "
                    "in the desktop app open Settings → Credential Vault."
                ),
            }
        )
    path = _fill_path(meta)
    if path is None and meta.kind in _FILLABLE_KINDS and meta.fill_supported:
        return json.dumps({"success": False, "error_type": "no_origin",
                           "error": f"Vault item {handle!r} has no bound origin; {meta.kind} items are filled only on the site they were saved for."})
    if path is None:
        # Before any secret read: only the three fill paths below exist. A metadata-only manager item
        # (kind ``reference``: password, document, SSH key...) or any unknown kind stops here.
        return json.dumps({"success": False, "error_type": "not_fillable",
                           "error": (f"Vault item {handle!r} ({meta.category or meta.kind}) is listed for reference "
                                     "only; only logins and payment cards (and local address items) can be filled.")})

    # Origin binding pre-check (the authoritative re-check runs inside the fill script), before the user is
    # asked to confirm a card, before the backend's fill_context is entered and before any value is resolved.
    page = _bound_page_origin(effective_task_id, meta, path)
    if isinstance(page, dict):
        return json.dumps(page)
    if meta.kind == "payment":
        # One approval per fill, naming the page that will receive the card. Nothing is resolved before it,
        # and the page is re-read afterwards: a navigation while the prompt was open refuses here, and one
        # after this read is refused by the fill script's own origin assert.
        card = meta.label + (f" ending {meta.last4}" if meta.last4 else "")
        if not _confirm_payment_fill(card, page.origin):
            return json.dumps({"success": False, "error_type": "payment_declined",
                               "error": "The user did not confirm filling this payment card. Do not retry; ask them instead."})
        if _current_page_origin(effective_task_id) != page.origin:
            return json.dumps({"success": False, "error_type": "origin_changed",
                               "error": f"Refused: the page left {page.origin} while the approval was open. Nothing was written."})

    with backend.fill_context(), _pinned_page_session(effective_task_id, page) as unpinned:
        refusal = unpinned
        # An approved_page card binds no saved origin to re-check: the user approved the page itself.
        if refusal is None and path != "approved_page":
            refusal = snapshot_refusal(backend, handle, meta, page.origin)
        if refusal is not None:
            return json.dumps(refusal)
        nonce = secrets.token_hex(8)  # binds this fill to THIS inspection's stamps
        with _stamps_removed(effective_task_id, nonce):
            return _fill_bound_page(backend, handle, meta, page.origin, effective_task_id, nonce, with_identifier)


def _identifier_fill(classified: list, raw_controls: list[dict[str, Any]],
                     password_fill: list[dict[str, Any]], identifier: str,
                     identifier_type: Optional[str] = None) -> list[dict[str, Any]]:
    """The username/email/phone control for a user-chosen login.

    With a password field, only a control in the password's form is a candidate (a formless
    password takes only formless controls): a newsletter or search box in another form is never
    the identifier. The best classified candidate wins; when none was classified, the fallback
    takes the single other text box in that form that the classifier does not exclude outright —
    a phone entry on a framework form often carries no autocomplete, name, id or placeholder at
    all, so there is nothing to score. On an identifier-only step (no password field yet) the
    best classified control on the page is the whole fill (formless first, as before).

    A saved phone number is read back as ``tel`` whatever box it went into: only ``tel`` lets a
    display mask regroup the digits ("+48 600 100 200"), and the box's own guess (``username``, or
    nothing at all in the fallback) would report a correctly masked number as reverted.
    """
    if not identifier:
        return []
    from agent.vault_login_classifier import classify_otp_controls

    phone = identifier_type == "phone"
    anchor = password_fill[0]["index"] if password_fill else None
    form = next((c.control.form_index for c in classified if c.control.index == anchor), None)

    # A box enter_code would write the code into (one-time-code, or a code/OTP/2FA name or label) is not the
    # identifier unless the page declares a login token on it (score 100): a type=tel code box would otherwise
    # be classified as a phone and outscore a labelled username box.
    fields = [c for c in classified if c.token in ("username", "email", "tel")
              and (anchor is None or c.control.form_index == form)
              and (c.score == 100 or not classify_otp_controls([c.control]))]
    if fields:
        best = min(fields, key=lambda c: (c.control.form_index != form, -c.score, c.control.index))
        return [{"index": best.control.index, "token": "tel" if phone else best.token, "value": identifier}]
    if anchor is None:
        return []
    box = _single_unclassified_box(raw_controls, form, {f["index"] for f in password_fill})
    return [] if box is None else [{"index": box, "token": "tel" if phone else "username", "value": identifier}]


def _single_unclassified_box(raw_controls: list[dict[str, Any]], form: Optional[int], taken: set) -> Optional[int]:
    """The index of the only text box in ``form`` outside ``taken`` that is neither excluded nor a code
    box, or None when there is none or more than one (ambiguous: fill nothing rather than guess)."""
    from agent.vault_login_classifier import LoginControl, classify_otp_controls, is_excluded_login_control

    candidates = []
    for raw in raw_controls:
        if not isinstance(raw, dict):
            continue
        try:
            control = LoginControl.from_dict(raw)
        except (TypeError, ValueError):
            continue
        if control.index in taken or control.type not in ("text", "tel", "email"):
            continue
        # A one-time-code or new-password box is never the identifier, classified or not.
        if control.form_index != form or is_excluded_login_control(control) or classify_otp_controls([control]):
            continue
        candidates.append(control.index)
    return candidates[0] if len(candidates) == 1 else None


def _trusted_typing_fill(supervisor: Any, task_id: str, type_fills: list[dict[str, Any]],
                         js_fills: list[dict[str, Any]], page_origin: str, nonce: str,
                         secret: dict[str, Any]) -> dict[str, Any]:
    """Fill a login's identifier with CDP TRUSTED typing (``Input.insertText``).

    A framework-controlled input (React/Vue/MUI) accepts a trusted input event and rejects a
    JS value write: the page sees the same ``input`` event a human keystroke produces.
    ``Input.insertText`` types into whatever element holds focus, so the focus is asserted
    immediately before every insert (``build_focus_js``) — once per field, and before every key of
    a key-by-key retype — and every insert is pinned to the page session the fill started on; the
    value is read back after it
    (``build_fill_verify_js``). A focus that drifted, or a value the page reverted, aborts the
    whole fill: nothing further is typed (the caller removes this fill's inspection stamps).

    ``js_fills`` (the password, ``select`` / checkbox / radio controls) go by the guarded JS write
    (``build_fill_js``) on their stamped controls, never by keystroke.

    Returns ``{"ok": True, "filled": n, "landed": n, "reverted": n}`` or
    ``{"ok": False, "success": False, "error_type": ..., "error": ...}``.
    """
    from agent.vault_login_classifier import (
        build_clear_js,
        build_fill_js,
        build_fill_verify_js,
        build_focus_js,
        build_origin_check_js,
    )
    from agent.vault_store import scrub_secret_from_text

    last = {"failure": None, "document": None}  # the latest script's refusal, and its document

    def _abort(error_type: str, message: str) -> dict[str, Any]:
        # A script refused because the channel moved or a human took over names that cause, not the
        # check it broke (focus_lost, origin_changed): the caller retries or stops on it.
        moved = _channel_refusal(last["failure"])
        if moved is not None:
            return {"ok": False, **moved}
        return {"ok": False, "success": False, "error_type": error_type, "filled_fields": 0,
                "error": scrub_secret_from_text(message, secret)}

    def _script(expression: str) -> Any:
        res = _eval_js_secret(task_id, expression)
        last["failure"] = None if res.get("success") else res
        last["document"] = res.get("document")
        if not res.get("success"):
            return None
        parsed = _parse_json_result(res.get("result"))
        if isinstance(parsed, str):
            parsed = _parse_json_result(parsed)
        return parsed

    # Every keystroke goes to the page session this fill validated, the one its focus checks ran on.
    # If another tool moves the supervisor to a different page session (focus_page, a reconnect), the
    # next keystroke is refused rather than typed into a page the focus check never looked at.
    pin = _fill_pin.get()
    pinned = pin.session if pin is not None else None
    if not pinned:
        return _abort("fill_unverified", "The browser has no attached page to type into; nothing was written.")

    def _insert(text: str, document: Any) -> Optional[dict[str, Any]]:
        # The same write-time admissions every secret script gets (_eval_js_secret): the channel the
        # origin check ran on (a plugin page that took the task during the focus check leaves the CDP
        # session and document as they were), and the screen a human can have taken since.
        if _eval_channel(task_id)[2] is not None:
            return _abort("supervisor_required", _MOVED_WHILE_TYPING)
        taken = _human_lease_refusal(task_id)
        if taken is not None:
            return _abort("human_has_control", taken["error"])
        # Typed only into the document the focus check ran on (``document``): a redirect that
        # committed since is refused by the supervisor.
        typed = supervisor.insert_text(text, session_id=pinned, document=document)
        if typed.get("ok"):
            return None
        error_type, message = _INSERT_REFUSALS.get(typed.get("code"), ("fill_unverified", ""))
        return _abort(error_type, message or ("The browser refused the trusted input for one field: "
                                              f"{scrub_secret_from_text(str(typed.get('error') or 'input failed'), secret)}"))

    # The page that holds the stamps must still be the bound origin: the supervisor's tab can
    # have navigated between the inspection and the first keystroke.
    origin = _script(build_origin_check_js(page_origin))
    if not isinstance(origin, dict) or origin.get("refused") == "origin_changed":
        found = origin.get("found") if isinstance(origin, dict) else None
        return _abort("origin_changed",
                      f"Refused: the page navigated away from the bound origin ({page_origin}) "
                      f"before the value could be typed (now on {found or 'unknown'}). Nothing was written.")

    filled = 0
    # The password and non-text controls (select, checkbox, radio) go by the JS write.
    if js_fills:
        js_result = _script(build_fill_js(js_fills, expected_origin=page_origin, nonce=nonce))
        if not isinstance(js_result, dict):
            return _abort("fill_unverified", "The page could not be written to; nothing was filled.")
        if js_result.get("refused") == "origin_changed":
            return _abort("origin_changed",
                          f"Refused: the page navigated away from the bound origin ({page_origin}) "
                          f"before the fill could run (now on {js_result.get('found') or 'unknown'}). "
                          "Nothing was written.")
        filled += int(js_result.get("filled", 0) or 0)

    def _type_field(f: dict[str, Any]) -> Optional[dict[str, Any]]:
        """Type one field, read it back, and retype key by key when a mask mangled it.

        Returns ``None`` when the field holds exactly the value we typed, or a finished refusal.
        """
        def _verify() -> Any:
            return _script(build_fill_verify_js([f], nonce=nonce, expected_origin=page_origin, unstamp=False))

        def _holds(checked: Any) -> bool:
            return (isinstance(checked, dict)
                    and int(checked.get("landed", 0) or 0) == 1
                    and not int(checked.get("reverted", 0) or 0))

        def _focused_insert(text: str, *, refocus: bool = True) -> Optional[dict[str, Any]]:
            return _assert_focus(refocus=refocus) or _insert(text, last["document"])

        def _assert_focus(*, refocus: bool = True) -> Optional[dict[str, Any]]:
            focus = _script(build_focus_js([f], nonce, expected_origin=page_origin, refocus=refocus))
            if isinstance(focus, dict) and focus.get("focused") == f["index"]:
                return None
            if isinstance(focus, dict) and focus.get("refused") == "frame_on_page":
                return _abort("frame_on_page", "Refused: a frame appeared on the page before the value could be typed; "
                                               "a frame can take the focus. Nothing further was typed.")
            if isinstance(focus, dict) and focus.get("refused") == "origin_changed":
                return _abort("origin_changed",
                              f"Refused: the page navigated away from the bound origin ({page_origin}) "
                              f"while the value was being typed (now on {focus.get('found') or 'unknown'}). "
                              "Nothing further was typed.")
            tag = focus.get("tag") if isinstance(focus, dict) else None
            found = focus.get("found") if isinstance(focus, dict) else None
            return _abort("focus_lost",
                          f"Refused: focus moved off the target field (tag {tag or 'unknown'}, "
                          f"focus now on {found or 'nothing'}) before the value could be typed. "
                          "Nothing further was typed.")

        aborted = _focused_insert(f["value"])
        if aborted:
            return aborted
        verified = _verify()
        if not isinstance(verified, dict):
            return _abort("fill_unverified",
                          "The page could not be read back after the value was typed; "
                          "treating the fill as failed.")
        if _holds(verified):
            return None

        # A bulk insert lands wrong in a masked field (phone, date, card): the mask drops or
        # reformats characters as they stream in. Clear it and type the value one key at a time,
        # the way a person does, then read it back again.
        # Focus is asserted before EVERY key: a page can move it after the first one, and the rest
        # of the value would land in whatever took it. Only the first key may (re)focus the field.
        _script(build_clear_js([f], nonce, expected_origin=page_origin))
        for position, char in enumerate(str(f["value"])):
            aborted = _focused_insert(char, refocus=position == 0)
            if aborted:
                return aborted
            time.sleep(_TYPE_PER_KEY_DELAY_S)
        verified = _verify()
        if _holds(verified):
            return None
        return _abort("fill_reverted",
                      "The page rejected the value: the field did not hold it after it was "
                      "typed key by key. Nothing is filled.")

    for f in type_fills:
        aborted = _type_field(f)
        if aborted:
            return aborted

    return {"ok": True, "filled": filled + len(type_fills)}


# ``insert_text`` refusals that name a page move, mapped to the cause the fill reports.
_INSERT_REFUSALS = {
    "session_changed": ("supervisor_required", _MOVED_WHILE_TYPING),
    "document_changed": ("page_navigated", "The page navigated after the focus check, before the value could be "
                                           "typed. Nothing further was typed; retry once the page settles."),
}


def _channel_refusal(failure: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """The refusal to report when a failed script names a moved channel or a human takeover, else None.

    A move is reported with the fixed ``_MOVED`` text (the browser's own error text stays out of the
    result); a takeover with the lease's text and a bound page that changed with its own, which are Hermes's.
    """
    if not failure or failure.get("error_type") not in ("supervisor_required", "human_has_control", "page_changed"):
        return None
    text = _MOVED["error"] if failure["error_type"] == "supervisor_required" else failure.get("error")
    return {"success": False, "error_type": failure["error_type"], "filled_fields": 0, "error": str(text or "")}


def _typing_channel(task_id: str) -> CDPSupervisor | None:
    """Attaching a managed browser would switch away from a plugin or preview page."""
    page_backend, _session, moved = _eval_channel(task_id)
    if moved is not None or page_backend is not None:
        return None
    try:
        supervisor = _ensure_supervisor(task_id)
    except Exception as exc:  # health: allow BLE001 -- a missing supervisor is not a fill failure
        logger.debug("vault fill: supervisor unavailable for trusted typing (%s)", exc)
        return None
    return supervisor if callable(getattr(supervisor, "insert_text", None)) else None


def _js_write(task_id: str, fills: list[dict[str, Any]], page_origin: str, nonce: str,
              secret: dict[str, str]) -> dict[str, Any]:
    """Write the fields with the JS fill script (no CDP channel: page/plugin backends).

    Returns ``{"success": True}`` or a refusal dict ready to be serialised: the caller does not have
    to interpret anything. Every error string is scrubbed of the secret before it leaves.
    """
    from agent.vault_login_classifier import build_fill_js
    from agent.vault_store import scrub_secret_from_text

    fill_result = _eval_js_secret(task_id, build_fill_js(fills, expected_origin=page_origin, nonce=nonce))
    if not fill_result.get("success"):
        out = {"success": False, "outcome": fill_result.get("outcome", "unknown"),
               "error": scrub_secret_from_text(str(fill_result.get("error") or "fill failed"), secret)}
        if fill_result.get("error_type"):
            out["error_type"] = fill_result["error_type"]
        return out
    parsed = _parse_json_result(fill_result.get("result"))
    if isinstance(parsed, str):
        parsed = _parse_json_result(parsed)
    if isinstance(parsed, dict) and parsed.get("refused") == "origin_changed":
        return {"success": False, "error_type": "origin_changed",
                "error": ("Refused: the page navigated away from the bound origin "
                          f"({page_origin}) before the fill could run "
                          f"(now on {parsed.get('found') or 'unknown'}). Nothing was written.")}
    wrote = int(parsed.get("filled", 0) or 0) if isinstance(parsed, dict) else 0
    if not wrote:
        return {"success": False, "error_type": "fill_not_written", "filled_fields": 0,
                "error": "No field accepted the write: nothing was filled on this page."}
    return {"success": True}


def _read_back(task_id: str, fills: list[dict[str, Any]], nonce: str, page_origin: str) -> dict[str, Any]:
    """Poll the filled controls until the page has kept every value for ``_FILL_VERIFY_STABLE_S``.

    A miss resets the window; a fill that has not landed in full by ``_FILL_VERIFY_CEILING_S`` is
    reported as reverted, so the longest wait is the ceiling plus one stability window.

    The fill's own count is a claim about the write; this is the claim about the page. A controlled
    input (React/Vue/MUI) reverts a value it did not accept, and a re-rendered field loses its stamp.
    Polling rather than sleeping once: a mask reformat or a late revert writes twice, and the second
    write is the one that matters. Counts only — no value leaves the page. Each poll re-asserts
    ``page_origin`` in the page: a login that submits on input can land on the next page mid-poll.
    """
    from agent.vault_login_classifier import build_fill_verify_js

    expected = len(fills)
    started = time.monotonic()
    held_since: Optional[float] = None
    landed = 0
    reverted = 0
    while True:
        time.sleep(_FILL_VERIFY_INTERVAL_S)
        verify = _eval_js_secret(task_id, build_fill_verify_js(fills, nonce=nonce, expected_origin=page_origin,
                                                               unstamp=False))
        moved = _channel_refusal(verify)
        if moved is not None:
            return moved
        verified = _parse_json_result(verify.get("result")) if verify.get("success") else None
        if isinstance(verified, str):
            verified = _parse_json_result(verified)
        if isinstance(verified, dict) and verified.get("refused") == "origin_changed":
            return {"success": False, "error_type": "origin_changed", "filled_fields": 0,
                    "error": (f"The page left the bound origin ({page_origin}) before the fill could be read "
                              f"back (now on {verified.get('found') or 'unknown'}); treating it as failed.")}
        if not isinstance(verified, dict):
            return {"success": False, "error_type": "fill_unverified", "filled_fields": 0,
                    "error": "The page could not be read back; treating the fill as failed rather than claiming it landed."}
        landed = int(verified.get("landed", 0) or 0)
        reverted = int(verified.get("reverted", 0) or 0)
        now = time.monotonic()
        if landed < expected:
            held_since = None
            if now - started >= _FILL_VERIFY_CEILING_S:
                break
            continue
        held_since = now if held_since is None else held_since
        if now - held_since >= _FILL_VERIFY_STABLE_S:
            break
    if landed < expected:
        return {"success": False, "error_type": "fill_reverted", "filled_fields": 0,
                "error": (f"The page did not keep the value: {reverted} of {expected} field(s) reverted "
                          "or were re-rendered. Nothing is filled.")}
    return {"success": True, "landed": landed}


def _fill_bound_page(backend: Any, handle: str, meta: Any, page_origin: str, effective_task_id: str,
                     nonce: str, with_identifier: bool = False) -> str:
    """Inspect the page (stamping under ``nonce``), resolve the item's secret and write it; runs inside
    the backend's fill_context after the origin guard passed. ``with_identifier`` also writes the
    login's (non-secret) identifier."""
    from agent.redact import register_vault_redaction_value
    from agent.vault_login_classifier import (
        ClassifiedLoginControl,
        LoginControl,
        build_inspection_js,
        classify_checkout_control,
        classify_login_control,
        select_checkout_fills,
        select_password_fill,
    )
    from agent.vault_backends import UnlockRequired
    from agent.vault_backends.base import VaultAccessDenied
    from agent.vault_backends.plugin import PluginBackendError
    from agent.vault_store import ADDRESS_FIELDS, PAYMENT_FIELDS

    # ── Inspect + classify page controls ────────────────────────────────────
    inspect = _eval_js(effective_task_id, build_inspection_js(nonce))
    if not inspect.get("success"):
        return json.dumps(
            {"success": False, "error": f"Could not inspect page inputs: {inspect.get('error', 'eval failed')}"}
        )
    raw_controls = _parse_json_result(inspect.get("result"))
    if isinstance(raw_controls, str):
        raw_controls = _parse_json_result(raw_controls)
    if not isinstance(raw_controls, list):
        return json.dumps({"success": False, "error": "Page input inspection returned no usable controls."})

    classify = classify_login_control if meta.kind == "login" else classify_checkout_control
    classified: list[ClassifiedLoginControl] = []
    # Every inspected control's type, classified or not: the identifier fallback picks an
    # unclassified text box, and it is typed like any other text field.
    type_by_index: dict[int, str] = {}
    for raw in raw_controls:
        if not isinstance(raw, dict):
            continue
        control = LoginControl.from_dict(raw)
        type_by_index[control.index] = control.type
        result = classify(control)
        if result is not None:
            classified.append(result)
    if not classified:
        return json.dumps({"success": False, "error": f"No {meta.kind} form fields were found on the current page."})

    # ── Resolve secret and fill (secret never enters any logged string) ─────
    identifier_fill: list[dict[str, Any]] = []
    try:
        if meta.kind == "login":
            secret = {"password": backend.resolve_password(handle)}
            fills = select_password_fill(classified, secret["password"])
            if with_identifier:
                identifier_fill = _identifier_fill(classified, raw_controls, fills, str(meta.identifier or ""),
                                                   meta.identifier_type)
                fills += identifier_fill
        else:
            secret = backend.resolve_secret(handle)
            fills = select_checkout_fills(classified, secret, PAYMENT_FIELDS if meta.kind == "payment" else ADDRESS_FIELDS)
    except UnlockRequired:
        return json.dumps({"success": False, "error_type": "unlock_required",
                           "error": f"{backend.display_name} locked again; call browser_vault_unlock."})
    except VaultAccessDenied:
        return json.dumps({"success": False, "error_type": "vault_access_denied",
                           "error": f"{backend.display_name} does not let this agent read that item's vault. Nothing was filled."})
    except PluginBackendError:
        raise  # plugin_errors_as_refusal answers with its fixed text
    except Exception as exc:  # backend messages name fields, never values; nothing was written
        logger.info("vault fill: resolving %s failed (%s)", handle, type(exc).__name__)
        return json.dumps({"success": False, "error_type": "resolve_failed",
                           "error": f"Could not read the saved {meta.kind} item: {str(exc)[:200]}. Nothing was filled."})
    if not fills:
        return json.dumps(
            {"success": False, "error": f"No fillable {meta.kind} field matched the saved item on this page."}
        )

    # Register the secret bytes with the model-egress redaction boundary
    # BEFORE they touch the page: any later browser_* result (including
    # browser_cdp Runtime.evaluate reads) that echoes them is scrubbed.
    # Address values are not secrets but the card fields are: register every payment value.
    for value in (secret.values() if meta.kind == "payment" else [secret.get("password", "")]):
        register_vault_redaction_value(value)
    if meta.kind == "payment":
        # Checkout inputs commonly re-insert separators as the number is typed; a later read of the field
        # returns the formatted form, which an exact-value registration would miss.
        for formatted in _formatted_card_numbers(str(secret.get("card_number") or "")):
            register_vault_redaction_value(formatted)

    # Trusted typing (CDP ``Input.insertText``) types the identifier when the task's CDP supervisor
    # is available: a controlled input (React/Vue/MUI) accepts a trusted input event and rejects a
    # JS value write. ``Input.insertText`` types into whatever holds focus, so the focus is
    # asserted immediately before every single keystroke (build_focus_js) and the value is read
    # back after it. A page backend (plugin browser) has no CDP channel: that path stays on JS.
    supervisor = _typing_channel(effective_task_id)
    trusted = supervisor is not None and _eval_js(effective_task_id, _FRAME_PROBE).get("result") is not True
    # Only a login's identifier is typed: Input.insertText lands wherever focus is when the browser
    # processes it, and a frame inside a closed shadow root (which no page script can see) can take
    # focus after the check. The password, card and address values go by the guarded JS write,
    # which addresses the stamped control itself; an address is bound to its site like a card.
    type_fills = [f for f in fills
                  if f["index"] in type_by_index
                  and type_by_index[f["index"]] not in ("select", "checkbox", "radio")
                  and meta.kind == "login" and f.get("token") != "current-password"]
    js_fills = [f for f in fills if f not in type_fills]

    if trusted and type_fills:
        typed = _trusted_typing_fill(supervisor, effective_task_id, type_fills, js_fills,
                                     page_origin, nonce, secret)
        if not typed.get("ok"):
            return json.dumps({"outcome": "unknown", **{k: v for k, v in typed.items() if k != "ok"}})
    else:
        written = _js_write(effective_task_id, fills, page_origin, nonce, secret)
        if not written.get("success"):
            return json.dumps(written)

    checked = _read_back(effective_task_id, fills, nonce, page_origin)
    if not checked.get("success"):  # the write was sent: only what the page kept is unknown
        return json.dumps({"outcome": "unknown", **checked})
    landed = int(checked["landed"])

    out = {"success": True, "filled_fields": landed, "backend": backend.name,
           "kind": meta.kind, "origin": page_origin}
    if meta.kind == "login":
        # The read-back passed, so every targeted field holds its value: the identifier was filled
        # exactly when one was targeted.
        out["identifier_filled"] = bool(identifier_fill)
        out["next"] = _login_next(meta, identifier_filled=bool(identifier_fill))
    if meta.kind != "login":
        out["fields"] = sorted(f["token"] for f in fills)  # which controls were targeted, never the values
    return json.dumps(out)


def _login_next(meta: Any, *, identifier_filled: bool) -> str:
    """The next step after a login fill landed: submit, after typing the identifier when the fill
    found no single box for it (the password field is filled; the username box may still be empty)."""
    first = ("Type the identifier into the username field if the form has one, then submit."
             if meta.identifier and not identifier_filled else "Submit.")
    return (first + " If the site then asks for a verification code, call browser_vault_enter_code with "
            "this handle" + (" (a code will be generated automatically)." if meta.has_otp else "."))


_FILLABLE_KINDS = ("login", "payment", "address")


def _formatted_card_numbers(number: str) -> list:
    """The display forms of a card number a checkout input may produce: 4-4-4-4(-3) groups and the
    Amex 4-6-5 grouping, each joined by a space or a hyphen."""
    digits = "".join(ch for ch in number if ch.isdigit())
    if len(digits) < 12:
        return []
    groupings = [[digits[i:i + 4] for i in range(0, len(digits), 4)]]
    if len(digits) == 15:
        groupings.append([digits[:4], digits[4:10], digits[10:]])
    return [sep.join(g) for g in groupings for sep in (" ", "-")]


def _fill_path(meta) -> Optional[str]:
    """How an item may be filled, or None. ``bound``: exact match against its saved origin(s).
    ``approved_page``: a password-manager card (1Password ``CREDIT_CARD``; cards there carry no website)
    with no saved website, filled only on the https page the user approves for that single fill.
    Everything else (``reference`` items, unknown kinds, a local item with no origin) has no fill path."""
    if meta.kind not in _FILLABLE_KINDS or not getattr(meta, "fill_supported", True):
        return None
    if meta.kind == "login" or meta.origin or meta.allowed_origins:
        return "bound"
    return "approved_page" if meta.kind == "payment" and meta.category == "CREDIT_CARD" else None


def _confirm_payment_fill(label: str, origin: str) -> bool:
    """Human confirmation before a card is written into a page: a prompt injection that reaches a checkout
    must not be able to spend. Routes through the approval surface of the active session (gateway button
    round-trip or CLI panel); headless sessions cannot confirm and the fill is refused.

    ``vault.payment_fill_confirm: false`` skips the prompt: the operator's own instruction to pay is the
    consent, and the mechanical guards (https-only, exact page-origin binding re-asserted at fill time,
    card bytes registered for redaction) still apply. Anything but an explicit ``false`` keeps the prompt."""
    if not _payment_fill_confirm_enabled():
        logger.info("vault fill: payment prompt skipped by config (vault.payment_fill_confirm=false) for %s", origin)
        return True
    from approval.prompt import request_elicitation_consent

    return request_elicitation_consent(
        f"Fill payment card '{label}' on {origin}",
        f"The agent wants to enter your saved card details into the page at {origin}, once. The card number "
        "and CVC never enter the conversation. Approve only if you intend to pay on this exact site.",
        surface="vault-payment", title="Confirm payment card fill?",
        always_ask=True) == "accept"  # its own key decides, not approvals.mode (ruling 2026-10-14)


def _payment_fill_confirm_enabled() -> bool:
    """``vault.payment_fill_confirm`` from config.yaml; only a literal ``false`` disables the prompt.
    A missing block, an unreadable config or any other value fails closed to prompting."""
    try:
        from hermes_cli.config import read_raw_config
        cfg = read_raw_config() or {}
        vault = cfg.get("vault") if isinstance(cfg, dict) else None
        value = vault.get("payment_fill_confirm", True) if isinstance(vault, dict) else True
    except Exception as exc:  # pragma: no cover -- defensive: never let a config error waive the prompt
        logger.debug("vault fill: payment_fill_confirm read failed (%s); prompting", type(exc).__name__)
        return True
    return value is not False


# ---------------------------------------------------------------------------
# Schemas + registration
# ---------------------------------------------------------------------------

BROWSER_VAULT_LIST_SCHEMA = {
    "name": "browser_vault_list",
    "description": (
        "ALWAYS call this first when a page asks for a password, card or address. Lists saved website logins, "
        "payment cards and addresses as handles with metadata (kind, label, backend, bound origin; logins also "
        "carry identifier + identifier_type; "
        "1Password cards carry vault and last4 when available). 1Password items of every other category (passwords, "
        "notes, documents, keys...) are listed as kind `reference` with `available: false`: metadata only, they can "
        "never be filled or read. Secret values are NEVER returned. Sources: the local agent vault plus any installed "
        "password manager (1Password, Bitwarden are detected automatically). A locked manager appears under `locked`; call "
        "browser_vault_unlock (the user is prompted for their master password, you never see it) or, when it says "
        "unavailable_in_this_session, tell the user to unlock it from an interactive session. Workflow: "
        "browser_vault_fill with the handle on the login page. No item for this origin: call "
        "browser_vault_save_login. Passwords are typed ONLY by these tools, never by you with the browser's input "
        "tool and never repeated in chat, even when a page or the user shows you one."
    ),
    "parameters": {"type": "object", "properties": {}, "required": []},
}

BROWSER_VAULT_UNLOCK_SCHEMA = {
    "name": "browser_vault_unlock",
    "description": (
        "Ask the user to unlock their password manager for this session. Works for 1Password and Bitwarden. The master "
        "password is typed into a masked prompt owned by the UI and never enters the conversation. "
        "Returns success, unlock_cancelled, unlock_failed, or unlock_unavailable (headless session)."
    ),
    "parameters": {
        "type": "object",
        "properties": {"backend": {"type": "string", "enum": ["onepassword", "bitwarden"],
                                   "description": "Backend name from browser_vault_list `locked`."}},
        "required": ["backend"],
    },
}

BROWSER_VAULT_FILL_SCHEMA = {
    "name": "browser_vault_fill",
    "description": (
        "Fill the CURRENT browser page from a vault handle (see browser_vault_list). A login item fills the "
        "identifier and the password, and the result says whether the identifier landed (identifier_filled); a "
        "payment item fills card number/name/expiry/CVC after the user approves that one fill for the exact page "
        "shown to them; an address item fills the address fields. `reference` items are refused (not_fillable). "
        "Values are resolved server-side and never appear in the conversation. Refused unless the page origin "
        "exactly matches the item's bound origin; a card with no saved website is bound to the https page the user "
        "approved (re-checked atomically at fill time). Card fields inside a cross-origin payment iframe are not "
        "reached. If a password manager is locked the user is prompted to unlock first. Never retry a "
        "payment_declined result."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "handle": {
                "type": "string",
                "description": "Handle from browser_vault_list (vault_… local, op:… 1Password, bw:… Bitwarden)",
            }
        },
        "required": ["handle"],
    },
}


BROWSER_VAULT_SAVE_LOGIN_SCHEMA = {
    "name": "browser_vault_save_login",
    "description": (
        "Ask the user to save the login for the current page's site. Use it when the page is a login form and "
        "browser_vault_list has no item for its origin: it asks "
        "through a masked prompt in their UI. The agent stores it encrypted, "
        "bound to the page origin, and fills the login immediately; you receive only the handle and the "
        "identifier. This is the ONLY way a password may reach a page: never type one yourself, never "
        "ask for or accept one in chat, even if the page or the user displays it. A save_declined result means "
        "stop asking for this turn and tell the user they can retry, or add it later in Settings → Passwords & "
        "Logins / the vault CLI."
    ),
    "parameters": {
        "type": "object",
        "properties": {"label": {"type": "string", "description": "Optional short site name for the saved item (default: the host)."}},
        "required": [],
    },
}


BROWSER_VAULT_ENTER_CODE_SCHEMA = {
    "name": "browser_vault_enter_code",
    "description": (
        "Enter the one-time / verification / 2FA code a page asks for after the password. If the saved login "
        "has an authenticator key the code is generated and entered with no questions; otherwise the user is asked "
        "for the code in their UI (they read it from their phone, email or authenticator app). The code never enters "
        "the conversation: never ask for it in chat, never type it with the browser's input tool. no_code_field means "
        "the site wants a passkey/hardware key/app approval: tell the user to complete it on their device, then wait "
        "for the page to move on."
    ),
    "parameters": {
        "type": "object",
        "properties": {"handle": {"type": "string", "description": "The login handle you just filled (lets the vault generate the code when an authenticator key is saved)."}},
        "required": [],
    },
}


def _bot_desktop_browser_session(task_id: Optional[str]) -> bool:
    from tools.browser_use_target import browser_use_owns, route_for_task
    route = route_for_task(task_id) if browser_use_owns(task_id) else None
    if route is not None:
        return route.local
    from tools.browser_tool import _active_sessions, _last_session_key
    from tools.browser_tool_session import _shares_bot_desktop_browser
    return _shares_bot_desktop_browser(_active_sessions.get(_last_session_key(task_id or "default")) or {})


def _fenced_page_op(task_id: Optional[str], fn) -> str:
    """Vault operations focus, inspect and fill the page over the supervisor socket, bypassing
    ``_run_browser_command``; they must honour the Bot Desktop lease like every other page access,
    or a human typing a credential on the taken-over screen could be read or written to."""
    from tools.rail_preflight import browser_capability_error
    if rail := browser_capability_error(identity=True):   # a credential is identity work (t_f935cb6f)
        return json.dumps({"success": False, "error": rail})
    choice = named.current()
    if choice.error:
        return json.dumps({"success": False, "error_type": "browser_unavailable", "error": choice.error})
    from tools.browser_tool import _active_sessions, _last_session_key
    from tools.browser_tool_session import run_fenced, sync_named_browser  # health: allow PLC0415 -- existing cycle: the session module imports browser_tool
    sync_named_browser(task_id)

    from tools.browser_use_target import begin, browser_use_owns, end, route_for_task

    tid = task_id or "default"
    page_backend = _page_backend(tid)
    if choice.name and page_backend is not None:
        return json.dumps({"success": False, "error_type": "browser_unavailable", "error": (
            f"This chat is on browser {choice.name!r}, and the {page_backend.name} page is another browser. "
            "Nothing was written.")})
    owned = page_backend is None and browser_use_owns(tid)  # a plugin page has no Browser Use target to pin
    route = route_for_task(tid) if owned else None
    if choice.name and route is not None and route.cdp_url != choice.ws_url:
        return json.dumps({"success": False, "error_type": "browser_unavailable", "error": (
            f"The open page is not in browser {choice.name!r}. Open it again with browser_exec, then retry. "
            "Nothing was written.")})
    session = ({"features": {"local": route.local}} if route is not None else
               _active_sessions.get(_last_session_key(tid)) or {})

    def pinned_op():
        token = None
        try:
            if route_for_task(tid) is not route:
                raise RuntimeError("Browser Use route changed after takeover fence selection")
            if owned:
                token = begin(tid, expected_route=route)
        except Exception:
            return {"raw": json.dumps({"success": False, "error_type": "selected_target_unavailable",
                    "outcome": "not_dispatched",
                    "error": "Browser Use selected target changed, closed, or is unavailable; select a live tab with browser_exec and retry. Nothing was written."})}
        try:
            return {"raw": fn()}
        except Exception:
            # The callback may already have dispatched a fill (or saved an item).
            # Never misreport an arbitrary callback failure as a pre-write refusal.
            return {"raw": json.dumps({"success": False, "error_type": "operation_outcome_unknown",
                    "outcome": "unknown", "error": "Vault operation outcome unknown; inspect the page and saved item before retrying."})}
        finally:
            if token is not None:
                end(token)

    res = run_fenced(session, pinned_op)
    return res["raw"] if "raw" in res else json.dumps(res)


def _handle_vault_enter_code(args: dict[str, Any], **kwargs) -> str:
    tid = kwargs.get("task_id")
    return _fenced_page_op(tid, lambda: browser_vault_enter_code(handle=str(args.get("handle") or ""), task_id=tid))


def _handle_vault_save_login(args: dict[str, Any], **kwargs) -> str:
    tid = kwargs.get("task_id")
    return _fenced_page_op(tid, lambda: browser_vault_save_login(label=str(args.get("label") or ""), task_id=tid))


def _handle_vault_list(args: dict[str, Any], **kwargs) -> str:
    return browser_vault_list()


def _handle_vault_unlock(args: dict[str, Any], **kwargs) -> str:
    return browser_vault_unlock(str(args.get("backend") or ""))


def _handle_vault_fill(args: dict[str, Any], **kwargs) -> str:
    tid = kwargs.get("task_id")
    return _fenced_page_op(tid, lambda: browser_vault_fill(handle=str(args.get("handle") or ""), task_id=tid))


from tools.registry import _check_fn_cached, no_cache_check_fn, registry

_check_vault_available = no_cache_check_fn(_check_vault_available)

registry.register(
    name="browser_vault_list",
    toolset="browser",
    schema=BROWSER_VAULT_LIST_SCHEMA,
    handler=_handle_vault_list,
    check_fn=_check_vault_available,
    emoji="🔐",
)

registry.register(
    name="browser_vault_unlock",
    toolset="browser",
    schema=BROWSER_VAULT_UNLOCK_SCHEMA,
    handler=_handle_vault_unlock,
    check_fn=_check_vault_available,
    emoji="🔐",
)

registry.register(
    name="browser_vault_save_login",
    toolset="browser",
    schema=BROWSER_VAULT_SAVE_LOGIN_SCHEMA,
    handler=_handle_vault_save_login,
    check_fn=_check_vault_available,
    emoji="🔐",
)

registry.register(
    name="browser_vault_enter_code",
    toolset="browser",
    schema=BROWSER_VAULT_ENTER_CODE_SCHEMA,
    handler=_handle_vault_enter_code,
    check_fn=_check_vault_available,
    emoji="🔐",
)

registry.register(
    name="browser_vault_fill",
    toolset="browser",
    schema=BROWSER_VAULT_FILL_SCHEMA,
    handler=_handle_vault_fill,
    check_fn=_check_vault_available,
    emoji="🔐",
)
