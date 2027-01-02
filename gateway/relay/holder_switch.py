"""``platforms.discord.connection``: who holds this bot's Discord connection.

``local`` (the default): this gateway, as ever. ``holder``: a holder process on another computer
(``python -m fabric.connector``); this gateway dials it over the relay and opens no Discord connection of its own::

    platforms:
      discord:
        connection: holder
        holder:
          url: http://127.0.0.1:18840   # this gateway's end of an ssh forward to the holder, which speaks no TLS
          bot_id: "1234"                # the bot's Discord user id
          gateway_id: aegis             # this gateway's name at the holder
          forwarded: true               # an ssh forward or a TLS proxy carries the link (``link_seal``); default false

The secret both sides share is ``GATEWAY_RELAY_SECRET`` in ``.env``. The ``holder`` block and the secret do nothing
while ``connection`` is not ``holder``. ``connection: holder`` that cannot work (a value or the secret missing, another
relay in use) is logged as an error, and this gateway opens no Discord connection: the holder may have it, and a second
one answers messages twice. A ``connection`` that is neither word is logged too, and the connection stays local.

Settings that cannot be read just now are another matter: a gateway behind a holder that connected by itself would
put the bot online twice. So a failed read changes nothing. The asker gets the last answer the settings gave: this
process's, or the one ``discord_holder.json`` in the home keeps from the process before it (the gateway writes it,
off its loop, at its start and after each reconcile's load: :func:`remember`). The gateway asks again on its next
watcher ticks, then less and less often, until a read works (``gateway.run_platform_reconcile``). A config.yaml that named a holder and is now
empty or gone counts as such a read (half a write), so going back is ``connection: local``, written out. Only a
home's first read ever has no last answer: when that one fails, the gateway connects by itself until the next
tick's read works. When the kept answer is there and cannot be read either (too many open files takes both),
nobody knows who has the connection, and that load opens none (:data:`NOT_KNOWN`). The same when the kept answer
is damaged (empty, cut short, not the three values): it is logged, and the next load that reads config.yaml writes
it anew. A home with no kept answer never named a holder, and connects by itself whatever fails.

Discord switched off (``enabled: false``) with ``connection: holder`` still in the file is kept as "no connection
from here": the next start that cannot read config.yaml connects nowhere, where it used to connect from the
bot's token beside a holder that may still run. Going back to this gateway's own connection is
``connection: local``, written out.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import re
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Callable, Mapping, Optional
from urllib.parse import urlsplit

from hermes_cli.urllib_security import require_tls_or_loopback

logger = logging.getLogger("gateway.relay")

#: Set by the loader in Discord's ``extra`` when a holder is in effect.
THROUGH_HOLDER = "_through_holder"
#: Set by the loader in Discord's ``extra`` when Discord is on and connects nowhere (:data:`NOT_KNOWN`).
NOWHERE = "_connects_nowhere"
#: The file in a home that keeps the holder its settings last named, for the next process: absent for ``local``.
LAST_ANSWER_FILE = "discord_holder.json"
#: Per home: what :func:`discord_holder` answered, the reason it gave when the switch has no effect (``[]`` once
#: logged), and what that was read from. One send asks several times, and an answer costs a read of config.yaml.
#: Only an answer the settings gave is kept: one from a read that failed says nothing about them.
_answers: dict[str, tuple[Any, Optional["Holder"], list[str]]] = {}


@dataclass(frozen=True)
class Holder:
    url: str
    bot_id: str
    gateway_id: str
    #: Something between the two carries their link (an ssh forward, a proxy): see ``link_seal``.
    forwarded: bool = False


#: No usable holder, and no connection from here either: a load that could read neither config.yaml nor the answer the
#: home keeps, or settings that name a holder and cannot work.
NOT_KNOWN = Holder("", "", "")

#: The windows of the re-dial to a holder (``redial_backoff``), and the most the gateway's reconnect watcher waits
#: between two tries to connect to one. A relay's ladder climbs to minutes to spread a fleet over a connector that
#: restarted; a holder has this one gateway, whose turns wait for the link (measured before these: re-dials 0.8, 2,
#: 6.2 and 18.5 s after a holder restart, and 111 s to the first link of a gateway started before its holder).
HOLDER_REDIAL_FIRST_S = 1.0
HOLDER_REDIAL_MAX_S = 5.0


def holder_retry_delay(platform: Any, delay: float) -> float:
    """*delay*, the watcher's wait before it next tries to connect *platform*: at most ``HOLDER_REDIAL_MAX_S``
    for the relay that is the link to a holder."""
    return min(delay, HOLDER_REDIAL_MAX_S) if getattr(platform, "value", platform) == "relay" and discord_holder() else delay


def parse_holder(discord: Mapping[str, Any]) -> Optional[Holder]:
    """The holder *discord* (the platform's settings) names; None for ``local``. ValueError says what is wrong."""
    connection = discord.get("connection", "local")
    if connection == "local":
        return None
    if connection != "holder":
        raise ValueError(f"connection must be local or holder, not {connection!r}")
    block = discord.get("holder")
    block = block if isinstance(block, dict) else {}
    missing = [name for name in ("url", "bot_id", "gateway_id") if not str(block.get(name) or "").strip()]
    if missing:
        raise ValueError("holder: " + ", ".join(missing) + " not set")
    if not re.fullmatch("[0-9]+", str(block["bot_id"]).strip()):
        raise ValueError(f"holder.bot_id must be the bot's Discord user id, a number, not {block['bot_id']!r}")
    require_tls_or_loopback(str(block["url"]))
    forwarded = block.get("forwarded", False)
    if not isinstance(forwarded, bool):
        raise ValueError(f"holder.forwarded must be true or false, not {forwarded!r}")
    return Holder(_dialled(str(block["url"]).strip().rstrip("/")), str(block["bot_id"]).strip(),
                  str(block["gateway_id"]).strip(), forwarded)


def _dialled(url: str) -> str:
    """*url* with the address a holder listens on for the name ``localhost``: that name is two addresses, and a program
    on ``[::1]`` could answer for one of them, for the link or for a file beside it. TLS says itself who answers."""
    at = urlsplit(url)
    if at.scheme not in {"http", "ws"} or at.hostname != "localhost":
        return url
    return at._replace(netloc="127.0.0.1" + (f":{at.port}" if at.port is not None else "")).geturl()


def keep_secret_private() -> None:
    """The home's ``.env``, which has the secret of the link, made readable by its owner only."""
    from hermes_cli.config import _secure_user_file
    from hermes_constants import get_hermes_home

    _secure_user_file(get_hermes_home() / ".env")


def platform_blocks(home: Any, name: str) -> tuple[dict, dict]:
    """``(config, block)``: *home*'s YAML (user or managed) and the merged settings of platform *name* in it, by the
    gateway loader's own steps minus its env and plugin side effects."""
    from gateway.config_loader import read_yaml_layers

    cfg = read_yaml_layers(home)
    return (cfg, _block(cfg, name)) if isinstance(cfg, dict) else ({}, {})


def _block(cfg: dict, name: str) -> dict:
    from gateway.config import Platform
    from gateway.config_loader import bridge_platform_shared_keys, merge_platform_sections

    gateway: Any = cfg.get("gateway") if isinstance(cfg.get("gateway"), dict) else {}
    platforms = merge_platform_sections(cfg, gateway, {})
    bridge_platform_shared_keys(cfg, gateway.get("platforms"), {}, platforms, [Platform(name)])
    block = platforms.get(name)
    return block if isinstance(block, dict) else {}


def discord_holder(*, log: bool = False) -> Optional[Holder]:
    """The holder this gateway's Discord goes through, or None when it goes through none. *log* as in
    :func:`asked_holder`."""
    holder = asked_holder(log=log)
    return None if holder is NOT_KNOWN else holder


def asked_holder(*, log: bool = False) -> Optional[Holder]:
    """The holder this gateway's Discord goes through, None for a connection of its own, or :data:`NOT_KNOWN` for no
    connection at all. *log* says why a switch that is on has no effect, once for each state of the settings.

    The answer is read again when what it is read from changes: the home, its config.yaml or the managed one, the
    process environment (the relay variables, and any ``${VAR}`` the YAML names), the secret scope in force (inside
    one a ``${VAR}`` takes the scope's value), or whether a routed profile asks.

    A read that fails (too many open files, half a write, a managed config.yaml that cannot be read, a config.yaml
    that named a holder and is now empty) changes nothing: see the module's text. Its answer is not kept, so the
    next call reads again."""
    from gateway.config_loader import read_yaml_layers, with_yaml_fallback
    from hermes_constants import get_hermes_home

    home = get_hermes_home()
    asker, read_from = asked(home)
    known = _answers.get(str(home))
    if read_from is not None and known is not None and known[0] == read_from:
        holder, why_not = known[1], known[2]
    else:
        last = _Last(home, asker)
        answer = with_yaml_fallback(
            home, lambda: _decide(home, read_yaml_layers(home, strict_managed=True), last), lambda: None)
        holder, why_not, _was_read = _keep(home, read_from, answer, last)
    _say(holder, why_not, log)
    return holder


def loaded_holder(home: Any, cfg: Optional[dict], asked: tuple) -> tuple[Optional[Holder], bool]:
    """``(holder, was read)`` for the gateway loader, from its own read of *home*'s YAML (*cfg*; None when it could
    not read all of it), so that a load and its holder cannot come from two reads that disagree. *asked* is
    :func:`asked` from before that read. The answer is the one :func:`discord_holder` gives from now on. The holder
    is :data:`NOT_KNOWN` when *cfg* is None and the kept answer cannot be read either."""
    from gateway.config_loader import with_yaml_fallback

    asker, read_from = asked
    last = _Last(home, asker)
    answer = None if cfg is None else with_yaml_fallback(
        home, lambda: _decide(home, copy.deepcopy(cfg), last), lambda: None)
    known = _answers.get(str(home))
    if answer is not None and known is not None and read_from is not None and known[:2] == (read_from, answer[0]):
        answer = answer[0], known[2]  # the same settings and answer: why it has no effect is said once
    holder, why_not, was_read = _keep(home, read_from, answer, last)
    _say(holder, why_not, True)
    return holder, was_read


def process_has_holder() -> bool:
    """Whether a holder has this gateway process's Discord connection, whichever profile's scope asks: a chat routed
    to another profile runs in that profile's home, whose settings name no holder. Blocking when this process has
    no answer yet."""
    from hermes_constants import get_routing_process_hermes_home

    home = get_routing_process_hermes_home()
    known = _answers.get(str(home))
    holder = known[1] if known is not None else _read_last_answer(Path(home) / LAST_ANSWER_FILE)
    return holder is not None and holder != NOT_KNOWN


class _Last:
    """The holder the settings last named to the asker, read when it is first needed: a load whose config.yaml
    names no holder and is not empty never opens the kept answer, so a damaged one left by a holder that is
    switched off cannot touch it."""

    def __init__(self, home: Any, asker: tuple) -> None:
        self._home, self._asker, self._read = home, asker, False
        self._holder: Optional[Holder] = None

    def __call__(self) -> Optional[Holder]:
        if not self._read:
            self._holder, self._read = _last_answer(self._home, self._asker), True
        return self._holder


def asked(home: Any) -> tuple[tuple, Optional[tuple]]:
    """``(asker, read from)``: who asks (the secret scope in force, whether for a routed profile), and the change
    signature of everything the answer is read from; that is None when the environment could not be copied."""
    from agent.secret_scope import current_secret_scope, override_names_routed_home

    scope = current_secret_scope()
    asker = (frozenset(scope.items()) if scope is not None else None, override_names_routed_home())
    try:
        return asker, (_yaml_version(home), frozenset(os.environ.items()), *asker)
    except (KeyError, RuntimeError):
        # Another thread took a variable out while the environment was copied, here or in the config backend's
        # first use: this ask is answered from the settings, without the kept answer.
        return asker, None


def _last_answer(home: Any, asker: tuple) -> Optional[Holder]:
    """The holder the settings last named to *asker*: in this process, else (not for a routed profile, which can
    use none) in the one before it."""
    known = _answers.get(str(home))
    if known is not None and known[0][2:] == asker:
        return known[1]
    if asker[1]:
        return None
    kept = _read_last_answer(Path(home) / LAST_ANSWER_FILE)
    if kept is None and known is not None and not known[0][3]:
        # The home's own answer, given in this process to an asker under another secret scope, and not written
        # yet: the gateway writes the file off its loop, after its first load. A read that failed in between
        # said "no holder", and Discord was connected from here.
        return known[1]
    return kept


def _keep(home: Any, read_from: Optional[tuple], answer: Optional[tuple[Optional[Holder], list[str]]],
          last: Callable[[], Optional[Holder]]) -> tuple[Optional[Holder], list[str], bool]:
    """``(holder, why not, was read)``. *answer* is what the settings say now, kept for the next ask; None when
    they could not be read, and the holder is then *last*, the one they last named."""
    if answer is None:
        return last(), [], False
    holder, why_not = answer
    if read_from is not None:
        _answers[str(home)] = (read_from, holder, why_not)
    return holder, why_not, True


def remember(home: Any, loaded: Optional[tuple[Optional[Holder], bool]]) -> None:
    """Blocking. Keeps in *home* the holder a load's own read named (*loaded*, ``GatewayConfig.discord_holder``) for
    the process after this one; no file for none. A load that read nothing says nothing, and the file stays."""
    if loaded is None or not loaded[1]:
        return
    path = Path(home) / LAST_ANSWER_FILE
    if loaded[0] is None or loaded[0] != _read_last_answer(path):  # none is kept as no file: nothing to read
        _write_last_answer(path, loaded[0])


def _read_last_answer(path: Path) -> Optional[Holder]:
    """The holder *path* keeps; None when it keeps none; :data:`NOT_KNOWN` when it is there and cannot be read."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        return _not_read(path, exc)
    try:
        kept = Holder(**json.loads(raw.decode("utf-8-sig")))  # bytes that are no UTF-8 raise a ValueError too
        if not (all(isinstance(value, str) for value in (kept.url, kept.bot_id, kept.gateway_id))
                and isinstance(kept.forwarded, bool)):
            raise TypeError("its values must be text, and forwarded true or false")
        kept = replace(kept, url=_dialled(kept.url))
    except (ValueError, TypeError) as exc:
        # There, and not an answer (empty, cut short, other keys, not text): read as "none", a start that cannot read
        # config.yaml either connected from the token beside the holder, with no line. The next load that
        # reads config.yaml writes the file anew.
        logger.error("the Discord holder answer kept in %s is damaged (%s): this gateway opens no Discord "
                     "connection until config.yaml is read", path, exc)
        return NOT_KNOWN
    return NOT_KNOWN if kept == NOT_KNOWN else kept


def _not_read(path: Path, exc: OSError) -> Optional[Holder]:
    """What a kept answer that could not be opened says: nothing when it is not there, else :data:`NOT_KNOWN`."""
    # Too many open files fails the open of a file that is not there as well. Whether it is there takes no
    # descriptor to ask, and a home that never named a holder keeps none: it connects by itself, as ever.
    try:
        path.stat()
    except FileNotFoundError:
        return None
    except OSError:
        pass
    logger.warning("could not read the Discord holder answer kept in %s: %s", path, exc)
    return NOT_KNOWN


def _write_last_answer(path: Path, holder: Optional[Holder]) -> None:
    from utils.files import atomic_json_write

    try:
        if holder is None:
            path.unlink(missing_ok=True)
        else:
            # Written only when true: an older version takes a file with a key it does not know for damaged.
            atomic_json_write(path, {name: value for name, value in asdict(holder).items() if value is not False})
    except OSError as exc:
        logger.warning("could not keep the Discord holder answer in %s: %s", path, exc)


def _say(holder: Optional[Holder], why_not: list[str], log: bool) -> None:
    if not (log and why_not):
        return
    try:
        reason = why_not.pop()
    except IndexError:  # another thread logged it between the two lines
        return
    if holder is NOT_KNOWN:
        logger.error("platforms.discord.connection is holder and cannot work, so this gateway opens NO Discord "
                     "connection (a holder may have it): %s. Mend that, or set connection: local", reason)
    else:
        logger.error("platforms.discord.connection has no effect, this gateway connects to Discord itself: %s", reason)


def _yaml_version(home: Any) -> tuple:
    """Change signature of the YAML ``read_yaml_layers(home)`` reads. ``gate_config_version`` is the same thing, in a
    package that costs a script half a second to import."""
    from hermes_cli.config_backend import config_cache_version_or_none, config_version_or_none, get_config_backend
    from hermes_cli.managed_scope import get_managed_dir

    managed = get_managed_dir() if get_config_backend().honors_managed_config() else None
    return (config_cache_version_or_none(home / "config.yaml"),
            config_version_or_none(managed / "config.yaml") if managed is not None else None)


def _decide(home: Any, cfg: Any, last: Callable[[], Optional[Holder]]) -> tuple[Optional[Holder], list[str]]:
    """``(holder, why not)`` as *cfg*, one read of *home*'s YAML, says. Raises when *cfg* is no answer: a block the
    loader cannot process, or a config.yaml that named a holder (*last*) and is now empty, which is a write that
    has not finished, not the order to connect to Discord from here."""
    from gateway.config import PlatformConfig

    cfg = cfg if isinstance(cfg, dict) else {}
    config = PlatformConfig.from_dict(_block(cfg, "discord"))
    if config.extra.get("_enabled_explicit") and not config.enabled:
        # Off, with a holder still named: kept as "no connection from here" (:data:`NOT_KNOWN`), not as "none".
        # A start that cannot read config.yaml after that would otherwise connect from the bot's token, beside
        # a holder that may still run.
        return (NOT_KNOWN if config.extra.get("connection") == "holder" else None), []
    if "connection" not in config.extra:
        if not _user_settings(home) and last() is not None:
            raise ValueError("config.yaml named a Discord holder and is empty or gone now")
        return None, []
    try:
        holder = parse_holder(config.extra)
        if holder is None:
            return None, []
        gateway: Any = cfg.get("gateway") if isinstance(cfg.get("gateway"), dict) else {}
        relay = PlatformConfig.from_dict(_block(cfg, "relay"))
        if os.environ.get("GATEWAY_RELAY_URL", "").strip() or gateway.get("relay_url") or relay.extra.get("relay_url"):
            raise ValueError("a relay URL is set, and a gateway has one relay link")
        if relay.extra.get("_enabled_explicit") and not relay.enabled:
            raise ValueError("platforms.relay.enabled is false, and that wins: no link to the holder either. Set it "
                             "to true to use the holder")
        if not (os.environ.get("GATEWAY_RELAY_SECRET", "").strip() or str(gateway.get("relay_secret") or "").strip()):
            raise ValueError("GATEWAY_RELAY_SECRET is not set")
        from agent.secret_scope import override_names_routed_home
        if override_names_routed_home():
            raise ValueError("only the profile the gateway was started for can use a holder")
        return holder, []
    except ValueError as exc:
        # Connected from here all the same, the bot was online twice: a holder runs whatever this home lacks.
        return (NOT_KNOWN if config.extra.get("connection") == "holder" else None), [str(exc)]


def _user_settings(home: Any) -> Any:
    """*home*'s own config.yaml, without the managed one; falsy when it is absent or empty."""
    from hermes_cli.config_backend import config_exists, read_config_doc

    path = Path(home) / "config.yaml"
    return read_config_doc(path) if config_exists(path) else None


def connects_elsewhere(config: Any) -> bool:
    """Whether *config* (Discord's ``PlatformConfig``) is off only because a holder has the connection. The setting
    alone does not say so: a holder that was refused leaves Discord to the relay in use."""
    return getattr(config, "disabled_by_relay", False) and config.extra.get(THROUGH_HOLDER) is True


def send_only(config: Any) -> Any:
    """*config*, enabled, for a send that needs the bot's token and no connection (a script, a cron job, the
    ``send_message`` tool); None unless a holder has the connection and the token is here."""
    return replace(config, enabled=True) if connects_elsewhere(config) and config.token else None
