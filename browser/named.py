"""Named local browsers (``browser.named_browsers``: name -> loopback DevTools address), chosen per chat.

``browser_navigate(browser=<name>)`` records the choice for the calling chat; every CDP lookup
(``session_cdp.get_cdp_override_raw`` and its ``tools.browser_tool_cdp`` twin) reads it back. The choice is one
small file per chat, so it survives a gateway restart: a chat that picked an account must not wake up in another
browser. With a choice made nothing stands in for that browser: an unknown name, a bad address or a closed browser
is an error naming it (``unavailable_error``), and the override is a dead URL meanwhile.

A name in ``browser.named_browsers_explicit_only`` is never that remembered choice: naming it picks it for the calling
turn only, in memory, until the chat's next ``browser_navigate``.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, NamedTuple, Optional
from urllib.parse import urlsplit

from agent.aux_accounting import get_blackbox_turn
from agent.delegation_context import current_delegation_id, delegation_root_session_id, is_delegated_child_context
from agent.proxy_bypass import LOOPBACK_HOSTS, is_loopback_host, loopback_request_kwargs, split_host_port
from browser.session_cloud import browser_cfg
from gateway.session_context import get_session_env, resolve_current_session_id
from hermes_constants import get_hermes_home
from tools import browser_lease
from utils.files import atomic_write_text

ORDINARY = "default"  # reserved: browser_navigate(browser="default") returns the chat to the ordinary browser
_PROBE_TIMEOUT_S = 5.0
# choice file of a chat -> (turn id, explicit-only name) of its last explicit-only navigate; void in any other turn.
_turn_picks: dict[Path, tuple[str, str]] = {}


class Current(NamedTuple):
    """The calling chat's named browser: ``name`` ("" = none chosen), its live WebSocket URL, or the error."""

    name: str = ""
    ws_url: str = ""
    error: Optional[str] = None


def named_browsers() -> dict[str, str]:
    """``browser.named_browsers`` of the active profile, read on every call."""
    def parse(value) -> dict[str, str]:
        if not isinstance(value, dict):
            return {}
        return {str(name): str(address or "").strip() for name, address in value.items() if str(name) != ORDINARY}
    return browser_cfg("named_browsers", {}, parse)


def explicit_only() -> frozenset[str]:
    """``browser.named_browsers_explicit_only``, read on every call. A bare name counts as a list of one."""
    def parse(value) -> frozenset[str]:
        names = [value] if isinstance(value, str) else value or ()
        return frozenset(str(name) for name in names) - {ORDINARY}
    return browser_cfg("named_browsers_explicit_only", frozenset(), parse)


def _loopback_url(address: str) -> str:
    """``http://host:port`` for a loopback DevTools address, else "". A full ``/devtools/browser/<id>`` URL is
    refused: its id changes at every browser start."""
    try:
        parts = urlsplit(address)
        port = parts.port
    except ValueError:
        return ""
    if (parts.scheme != "http" or not port or parts.path not in ("", "/") or parts.query
            or parts.username or not is_loopback_host(parts.hostname)):
        return ""
    return f"http://{parts.netloc}"


def _address(url: str) -> str:
    """``host:port`` of an endpoint, "" for none. ``localhost``, ``127.0.0.1`` and ``::1`` are one host: a browser may
    advertise another of them than its configured one. Every comparison of two endpoints goes through here."""
    host, port = split_host_port(url)
    return f"{'localhost' if host in LOOPBACK_HOSTS else host}:{port}" if host else ""


def same_address(a: str, b: str) -> bool:
    """Both endpoints are on one host and port, whichever browser answers there."""
    return _address(a) == _address(b)


def same_endpoint(a: str, b: str) -> bool:
    """Both URLs are one browser: the same address, and the same browser id in the path."""
    return same_address(a, b) and urlsplit(a).path == urlsplit(b).path


def _chats() -> list[str]:
    """Whose choice applies here, nearest first. A delegated child follows its chat until it chooses for
    itself; its own choice never moves the chat."""
    route = get_session_env("HERMES_SESSION_KEY", "")
    if is_delegated_child_context():
        chats = [f"child:{current_delegation_id()}", route or delegation_root_session_id()]
    else:
        chats = [route or resolve_current_session_id() or ""]
    return [chat for chat in chats if chat]


def _choice_file(chat: str) -> Path:
    return get_hermes_home() / "state" / "named-browser" / hashlib.sha256(chat.encode()).hexdigest()


def _read_choice(chat: str) -> str:
    try:
        return _choice_file(chat).read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return ""


def _turn() -> str:
    """The running agent turn, bound for all of it (its tool calls included); "" outside one."""
    turn = get_blackbox_turn()
    return turn[1] if turn else ""


def _picked() -> str:
    """The explicit-only browser this very chat (never its subagents) named in this turn, else ""."""
    chats = _chats()
    turn, name = _turn_picks.get(_choice_file(chats[0]), ("", "")) if chats else ("", "")
    return name if turn == _turn() else ""


def end_pick() -> None:
    """The chat navigates without naming a browser: its turn's explicit-only pick is over."""
    if chats := _chats():
        _turn_picks.pop(_choice_file(chats[0]), None)


def add_note(out: Any, note: str) -> Any:
    """``out``, a tool's answer, with ``note`` for the model as well; None if it is no answer that can carry one."""
    if isinstance(out, dict):  # a native screenshot: its text part and the summary for text-only providers
        # health: allow PLC0415 -- startup cost: the dispatch module, already loaded wherever a screenshot is returned
        from agent.tool_dispatch_helpers import _append_subdir_hint_to_multimodal
        _append_subdir_hint_to_multimodal(out, f"\n\nNote: {note}")
        return out
    try:
        res = json.loads(out)
    except (TypeError, ValueError):
        return None
    if not isinstance(res, dict):
        return None
    return json.dumps({**res, "browser_note": " ".join(filter(None, (res.get("browser_note"), note)))}, ensure_ascii=False)


def note_ended_pick(out: Any) -> Any:
    """``out``, a tool's answer, saying once that the chat's explicit-only pick was another turn's: the call ran in
    the browser ``chosen`` gives without it."""
    chats = _chats()
    if not chats:
        return out
    path = _choice_file(chats[0])
    pick = _turn_picks.get(path)
    if pick is None or pick[0] == _turn():
        return out
    used = f"browser {now!r}" if (now := chosen()) else "the ordinary browser"
    noted = add_note(out, f"The pick of browser {pick[1]!r} ended with the last turn; this ran in {used}; "
                          "name it again with browser_navigate to go back.")
    if noted is None:
        return out
    if _turn_picks.get(path) is pick:  # a parallel navigate may have picked anew
        _turn_picks.pop(path, None)
    return noted


def end_call() -> None:
    """After a navigate. A call outside any turn has no rest of the turn to keep its pick for."""
    if not _turn():
        end_pick()


def chosen() -> str:
    """The name the calling chat chose, "" for the ordinary browser and on an identity lease, which outranks the
    choice. A name that left the config is still the choice: dropping it would move the chat to another account.
    A remembered name that is explicit-only now is no choice."""
    if browser_lease.selected() is not None:
        return ""
    if name := _picked():
        return name
    barred = explicit_only()
    name = next((name for chat in _chats() if (name := _read_choice(chat)) and name not in barred), "")
    return "" if name == ORDINARY else name


def dropped_choice() -> str:
    """The chat's remembered name that ``chosen`` passes over because it is explicit-only now, else ""."""
    chats = _chats()
    if not chats or browser_lease.selected() is not None or _picked():
        return ""
    name = _read_choice(chats[0])
    return name if name in explicit_only() else ""


def forget() -> None:
    """Delete the calling chat's remembered choice."""
    _choice_file(_chats()[0]).unlink(missing_ok=True)


def choose(name: str) -> Optional[str]:
    """Point the calling chat at ``name`` from now on, or for this turn if it is explicit-only; error text, or None.
    A closed browser is still chosen, so a later call without a name fails too instead of acting on the previous
    account."""
    if browser_lease.selected() is not None:
        return "browser and lease_identity cannot be combined: this run is on an identity lease"
    if name != ORDINARY and name not in named_browsers():
        return _unknown(name)
    chats = _chats()
    if not chats:
        return f"Browser {name!r} was not selected: this call belongs to no chat to remember it for"
    path = _choice_file(chats[0])
    if name in explicit_only():
        _turn_picks[path] = (_turn(), name)
        return None
    end_pick()
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, name)
    return None


def carry_choice(old_session_id: str, new_session_id: str) -> None:
    """Compression gave the conversation a new session id: keep its browser."""
    if name := _read_choice(old_session_id):
        atomic_write_text(_choice_file(new_session_id), name)
    if pick := _turn_picks.pop(_choice_file(old_session_id), None):
        _turn_picks[_choice_file(new_session_id)] = pick


def _unknown(name: str) -> str:
    known = ", ".join(sorted(named_browsers())) or "none"
    return (f"Unknown browser {name!r}: it is not in browser.named_browsers (configured: {known}). "
            "No other browser was used in its place. browser_navigate with browser='default' returns this chat to the "
            "ordinary browser.")


def override_url() -> str:
    """The CDP override the chat's choice imposes, no network I/O; "" when it chose none."""
    name = chosen()
    return (_loopback_url(named_browsers().get(name, "")) or browser_lease.DEAD_URL) if name else ""


def current() -> Current:
    """The chat's named browser, asked now: its WebSocket URL changes at every browser start."""
    name = chosen()
    if not name:
        return Current()
    address = named_browsers().get(name)
    if address is None:
        return Current(name, error=_unknown(name))
    url = _loopback_url(address)
    if not url:
        return Current(name, error=(f"Browser {name!r} has an unusable address in browser.named_browsers: it must be "
                                    "a loopback host and port such as http://127.0.0.1:9401. "
                                    "No other browser was used in its place."))
    import requests  # health: allow PLC0415 -- startup cost: only a chat on a named browser pays for it
    try:
        response = requests.get(f"{url}/json/version", timeout=_PROBE_TIMEOUT_S, **loopback_request_kwargs(url))
        response.raise_for_status()
        ws_url = str(response.json().get("webSocketDebuggerUrl") or "")
        if not is_loopback_host(urlsplit(ws_url).hostname):  # the answer, too, must stay on this machine
            ws_url = ""
    except (requests.RequestException, ValueError, AttributeError):
        ws_url = ""
    if not ws_url:
        return Current(name, error=(f"Browser {name!r} is closed: no browser answers at {url}. Start it, then retry. "
                                    "No other browser was used in its place."))
    return Current(name, ws_url)


def is_left_behind(cdp_url: str, ordinary: str) -> bool:
    """``cdp_url`` is on a configured named browser while the chat has none chosen (it went back to the ordinary
    browser, or asked for an identity lease) and ``ordinary``, the override in force, is not that browser."""
    named_addresses = {_address(_loopback_url(a)) for a in named_browsers().values()} - {""}
    return _address(cdp_url) in named_addresses and not same_address(cdp_url, ordinary)


def is_barred(cdp_url: str, opened_as: str) -> bool:
    """``cdp_url`` is on an explicit-only browser, so only a chat that is on that very browser now may act there.
    ``opened_as`` is the name the chat was on when it reached ``cdp_url``: a browser may advertise another loopback
    address than its configured one, so the URL alone does not tell."""
    addresses = {name: _address(_loopback_url(a)) for name, a in named_browsers().items()}
    barred = explicit_only()
    here = {_address(cdp_url), addresses.get(opened_as, "")} - {""}
    return opened_as in barred or any(address in here for name, address in addresses.items() if name in barred)


def unavailable_error() -> Optional[str]:
    """Why the chat's named browser cannot be used right now, or None (also when it chose none)."""
    return current().error
