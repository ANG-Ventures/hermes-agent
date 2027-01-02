"""Studio side of a worker whose agent loop runs on the card's pool host (``hermes_cli.kanban_loop_host`` decides).

The dispatcher starts this module where it starts ``hermes chat`` today, so its pid is the worker pid: claim, liveness,
timeout and exit receipt are unchanged. It claims the owner grant, sends the loop a per-run home and environment over
an ssh connection, then blocks on that pipe and answers the loop's requests (one JSON line each,
``hermes_cli.kanban_loop_remote``) with the existing kanban handlers. The grant and ``auth.json`` never leave this
host, the loop is not told its run id, and the board is opened only here. The loop's ``tick`` carries the heartbeat.

The loop does not hang on that connection (``hermes_cli.kanban_loop_attach``): when it drops, this process connects
again and goes on reading the loop's requests and output where it stopped (:class:`Line`), from the first connection
on: a start that was sent is sent again until the loop says hello, and starts one loop. The run is lost only when the
host has proven it dead, or after ``GIVE_UP_SECONDS`` without a connection to the host, by when the loop has ended
itself. So this host can be too busy to hold a connection, or away, for ``kanban_loop_attach.ORPHAN_SECONDS``
(15 minutes), and the run is late, not lost.

When this process ends, the host's run must end too. This process says so on the run (:data:`ENDED`) only with the
host's proof that every process of it is gone, or after those ``GIVE_UP_SECONDS`` on this process's monotonic clock.
For a run that ended without that word the dispatcher asks the host itself (``kanban_loop_host.settle_stops``), and
starts no next run of the card before it. Once this process is told to end it applies no further request.

All of that needs a dispatcher that waits. One whose process is older than this code (it keeps its code in memory
across a deploy) starts this stub from the new files and knows no such wait: it would start the card's next run
beside a loop that outlived this process. It does not set :data:`WAITS_ENV`, and its run is then ``tied``: the loop
ends when its connection does, this process connects once, and a lost connection is a lost run, as before.

This process lives as long as the run, so a deploy can replace the tree under it. Its imports are pinned to the commit
it started from (``hermes_cli.pinned_imports``), which is also the commit the loop runs. For a host that does not have
the last deploy yet the dispatcher names the commit before it (:data:`COMMIT_ENV`), and this process then runs that
commit's stub (:func:`_main_at`), so the two ends of the protocol are always one commit. Third-party imports stay in the
venv it started in (:func:`stub_argv`).

Every import beyond the standard library and the stdlib-only ``_startup_fast`` is inside a function: the dispatcher
imports this module only for an opted-in card, and then only for :func:`opted_in`, :func:`login_url` and
:func:`stub_argv`.
"""
from __future__ import annotations

import base64
import contextlib
import functools
import gzip
import io
import json
import logging
import hashlib
import os
import queue
import re
import shlex
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import zlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Collection, Iterator, NamedTuple, Optional

from hermes_cli._startup_fast import project_root_str

logger = logging.getLogger(__name__)
ROOT = Path(project_root_str())
HOST_GATE = "/opt/hermes-gate/hooks/gate_portable.py"
INFRA_EXIT = 126           # in kanban_db.KANBAN_INFRA_EXIT_CODES: requeue, no failure counted
NO_GENERATION = 96         # a host's exit code for a commit it has no linked environment for (:func:`boot_remote`)
FREE_LOSSES = 3            # lost loops per card before a loss exits 1 and the normal counter applies
EXIT_WAIT_SECONDS = 60     # the loop's own teardown after its receipt: silence this long on a live connection ends the wait
TEARDOWN_SECONDS = 300     # after the receipt: how long this process keeps connecting again for the loop's last output
COMMIT_ENV = "HERMES_KANBAN_LOOP_COMMIT"     # dispatcher to stub: the commit both ends run; internal, not a setting
WAITS_ENV = "HERMES_KANBAN_LOOP_WAITS"       # dispatcher to stub: it starts no next run before this one is proven dead; internal
GIVE_UP_SECONDS = 15 * 60 + 120     # no connection to the host for this long: its loop has ended itself (ORPHAN_SECONDS there)
RETRY_MAX_SECONDS = 30     # the longest pause between two tries to connect again
STOP_WAIT_SECONDS = 15     # for the host to end the run and prove it when this process is told to end (STOP_SECONDS there)
HERE_SECONDS = 30          # for a new connection's first word; without it no header is sent
STALL_SECONDS = 45         # an open connection that brings nothing for this long, not even a stamp (one every 5 s), is dropped
SENT = "loop_host_sent"                 # on the run, before its start goes to the host: the host, the commit and the fence
STARTED, REFUSED, LOST = "loop_host_started", "loop_host_refused", "loop_host_lost"
REATTACHED = "loop_host_reattached"     # on the run: a connection dropped and the next one found the loop running
ENDED = "loop_host_ended"               # on the run: the host proved it dead (``proof``), or was unreachable past the loop's own end

# What the dispatcher stamped on this process that the loop needs too. The grant, run id, claim lock, board path and
# lineage tag (it holds the run id) are deliberately absent.
_SPAWN_NAMES = (
    "HERMES_KANBAN_TASK", "HERMES_KANBAN_WORKSPACE", "HERMES_KANBAN_BRANCH", "HERMES_KANBAN_DECOMPOSES", "HERMES_KANBAN_LOADOUT",
    "HERMES_KANBAN_CARD_BRAIN", "HERMES_KANBAN_SHIM_MODEL_CAPPED_FROM", "KANBAN_CLAIMED_CARD_PIN",
    "KANBAN_PLACEMENT_CAPS", "KANBAN_DEADLINE_EPOCH", "KANBAN_MAX_RUNTIME_S", "TERMINAL_TIMEOUT",
    "TERMINAL_MAX_FOREGROUND_TIMEOUT", "HERMES_PROFILE", "HERMES_SESSION_SOURCE", "HERMES_TENANT", "GH_CALLER",
    "HERMES_GATEWAY_INSTALL_DISABLED", "BROWSER_LEASE_URL", "BROWSER_LEASE_TOKEN", "BROWSER_LEASE_CLASS",
    "BROWSER_LEASE_EXPIRES_AT", "BROWSER_RUN_TOKEN", "HERMES_ONLY_MODEL_ENDPOINT", "HERMES_MODEL_TEST_RIG")
# Never taken from the profile's .env, like every HERMES_KANBAN_* name: board authority, and what is the host's own.
_NEVER_SENT = frozenset({
    "KANBAN_OPERATOR_TOKEN", "KANBAN_WORKER_PLACEMENT", "HERMES_HOME", "HERMES_REAL_HOME", "HOME", "PATH",
    "PYTHONPATH", "TMPDIR", "MEM0_CA_BUNDLE"})      # a file of the Studio's
_SKILLS = re.compile(r"^(?:~|\$HOME|\$\{HOME\}|/(?:Users|home)/[^/]+)/\.hermes/skills-shared(?=/|$)")
_HOST_SKILLS = "${HOME}/.hermes-worker/skills-shared"     # the hosts' existing one-way mirror
MEMORY = "mem0.json"
# A key in that file -> the variable the provider also reads it from.
_MEMORY_KEYS = {"hindsight_api_key": "MEM0_HINDSIGHT_API_KEY", "admin_api_key": "MEM0_ADMIN_API_KEY",
                "api_key": "MEM0_API_KEY"}
_SECRET_ENDS = ("key", "token", "secret", "password")      # no setting that ends so is written on the host


def runtime_commit() -> Optional[str]:
    """Full sha of the tree this process runs from; None when it cannot be read."""
    from hermes_cli.checkout_bytecode import _read_git_revision_fingerprint
    sha = (_read_git_revision_fingerprint(ROOT) or "").rsplit(":", 1)[-1]
    return sha if re.fullmatch(r"[0-9a-f]{40}", sha) else None


def previous_commit() -> Optional[str]:
    """Full sha deployed here before this process's tree's own, from the checkout's log of HEAD; None when that cannot be
    read or does not name HEAD. What a pool host may still have right after a deploy."""
    try:
        moves = (ROOT / ".git" / "logs" / "HEAD").read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return None
    return _deployed_before(moves, runtime_commit())


@functools.lru_cache(maxsize=1)      # a dispatcher tick asks for every card, about the same log
def _deployed_before(moves: str, head: Optional[str]) -> Optional[str]:
    """The commit before ``head`` in a log of HEAD. A move back to an earlier commit takes back what came after it: the one
    a rollback left is not the one before (t_17bbd9ce)."""
    before: dict[Optional[str], Optional[str]] = {}      # each commit not taken back -> the one before it
    last: Optional[str] = None
    for sha in (sha for move in moves.splitlines() for sha in move.split(" ", 2)[:2] if sha.strip("0")):
        while sha in before and last != sha:
            last = before.pop(last)
        before.setdefault(sha, last)
        last = sha
    return before.get(head)


def opted_in(task: Any) -> bool:
    """Whether a card that is to loop on a host can. No for a goal-loop card (its judge loop reads the board in
    process) and for a native-lane profile (it runs no agent loop): each runs the old way. No as well for an assignee
    that is no profile at all (``human:<name>``, the review-hold lane): its name is refused with ValueError, and a
    dispatch tick that asks about such a card must get an answer, not the exception."""
    from hermes_cli.kanban_native_worker import worker_command
    from hermes_cli.profiles import normalize_profile_name, resolve_profile_env
    if not (task.assignee and runtime_commit()) or task.goal_mode:
        return False
    try:
        return worker_command(resolve_profile_env(normalize_profile_name(task.assignee))) is None
    except (FileNotFoundError, ValueError):
        return False


def login_url(task: Any) -> Optional[str]:
    """The address of :func:`lane_login`."""
    login = lane_login(task)
    return login.url if login else None


class Login(NamedTuple):
    """A model lane's address, what of the profile's ``.env`` logs in there, and the headers its config adds."""
    url: str
    env: dict[str, str]
    headers: dict[str, str]


def _config_headers(wire: Optional[str], url: str, provider: str, requested: Optional[str], key: str) -> dict[str, str]:
    """The headers the config in scope adds to a lane's calls, as its client puts them together: the model's own, which an
    Anthropic or Bedrock client leaves out, under those of the lane's provider entry."""
    from agent.auxiliary_client import _apply_user_default_headers
    from agent.custom_entry_pool import custom_header_name
    from agent.header_merge import merge_headers_ci
    from hermes_cli.config import get_custom_provider_extra_headers
    return merge_headers_ci(
        None if wire in ("anthropic_messages", "bedrock_converse") else _apply_user_default_headers(None),
        get_custom_provider_extra_headers(url, provider_name=custom_header_name(provider, requested, url, key)))


def lane_login(task: Any, there: Optional[tuple[str, dict[str, str]]] = None) -> Optional[Login]:
    """Base URL ``task``'s worker will call, when its loop can log in there with what it is sent: the profile's config
    and ``.env``. The worker's own resolver answers from those two (so ``model.base_url`` counts), and the key it finds
    has to be a value of that ``.env``. None for a provider with any login in ``auth.json``, which the worker could pick
    and which is never sent, for OAuth, a key command or a cloud SDK, and for a provider that does not resolve: that
    loop runs here. A ``keyless_door`` provider needs no login: its own address.

    With it, what of that ``.env`` the login takes: the key, under every name it has there, and the lane's address where
    a variable gives it. Nothing else of the file.

    ``there``: the same question for a loop that has this home (:func:`sent_home`), only these variables and nothing of
    this machine's managed config, which is not sent."""
    from agent.credential_pool import custom_provider_pool_key_candidates
    from agent.credential_pool.seeding import has_stored_login, without_pools
    from agent.runtime_scope import bind_state, scope_for_profile
    from hermes_cli.auth_plugin_providers import registry_lookup
    from hermes_cli.config import load_config
    from hermes_cli.config_backend import ConfigBackendUnavailable
    from hermes_cli.config_env_refs import refs_read_from
    from hermes_cli.config_providers import find_provider_entry
    from hermes_cli.kanban_db_dispatch import _worker_profile_scope
    from hermes_cli.kanban_provider_health import effective_provider, model_override
    from hermes_cli.kanban_tick_steps import route_memo
    from hermes_cli.managed_scope import without_managed_scope
    from hermes_cli.profiles import normalize_profile_name, resolve_profile_env
    from hermes_cli.runtime_provider import resolve_runtime_provider
    from providers import get_provider_profile
    provider = (effective_provider(task) or "").strip().lower()
    if not provider:
        return None
    try:
        home, env = there or (resolve_profile_env(normalize_profile_name(task.assignee)), None)
        model = model_override(task)[0]

        def resolve() -> Optional[Login]:
            # ``env`` is bound as another home's: a name that is not in it is missing, not read from this process.
            # So is one every process has its own of (``USER``): the host's value is not known here.
            with (_worker_profile_scope(home) if env is None
                  else bind_state(scope_for_profile(home), secrets=env, hydrate_secrets=False)), \
                    (contextlib.nullcontext() if env is None else refs_read_from(env)):
                door = get_provider_profile(provider)
                if door is not None and door.keyless_door:
                    wire = door.api_mode_for_model(model or "") or door.api_mode
                    return None if has_stored_login(provider) else Login(
                        door.base_url, {}, _config_headers(wire, door.base_url, provider, provider, ""))
                entry = find_provider_entry(load_config().get("providers"), provider)[1] or {}
                known = registry_lookup(provider)       # OpenRouter has no row there
                by_key = known.auth_type == "api_key" if known else bool(entry) or provider == "openrouter"
                if entry.get("key_cmd") or not by_key:
                    return None         # resolving it would run the command, or refresh an OAuth login
                with without_pools():
                    runtime = resolve_runtime_provider(requested=provider, target_model=model)
                key, url = runtime["api_key"], runtime["base_url"]
                pools = {provider, *(str(k).strip().lower() for k in custom_provider_pool_key_candidates(url, provider) if k)}
                sent = profile_env(Path(home)) if env is None else env
                if not key or key not in sent.values() or any(map(has_stored_login, pools)):
                    return None
                headers = _config_headers(runtime.get("api_mode"), url, runtime.get("provider") or provider,
                                          runtime.get("requested_provider") or provider, key)
            return Login(url, {name: value for name, value in sent.items() if value == key
                               or value.startswith(("http://", "https://")) and url.startswith(value.rstrip("/"))},
                         headers)
        # Asked for every card on every host: once per route and dispatcher tick (t_64d384ee). An error is not kept.
        if env is None:
            return route_memo("lane_login", home, resolve, provider, model)
        with without_managed_scope():
            return resolve()
    except (Exception, ConfigBackendUnavailable) as exc:  # health: allow BLE001 -- a provider plugin can raise anything; it must not end the tick
        logger.info("%s: no login for %s to send to a pool host: %s", task.id, provider, exc)
        return None


@contextlib.contextmanager
def sent_home(profile: str, logins: Collection[Login], box: Optional[dict] = None) -> Iterator[str]:
    """The home a helper with these ``logins`` (in a box: with that one route) is sent, unpacked on its own. To ask :func:`lane_login` there, and not in
    the profile's home: some of the resolver's reads take that home's ``.env`` before the variables they are given."""
    from hermes_cli.profiles import normalize_profile_name, resolve_profile_env
    home = Path(resolve_profile_env(normalize_profile_name(profile)))
    with tempfile.TemporaryDirectory(prefix="helper-home-") as tmp:
        with tarfile.open(fileobj=io.BytesIO(home_tar(home, logins=logins, box=box))) as tar:
            tar.extractall(tmp, filter="data")
        yield tmp


def stub_argv(loop_argv: list[str]) -> list[str]:
    """argv of this stub for a loop that would have been ``hermes <loop_argv>``. The interpreter is named by its venv's
    real directory: Python derives ``sys.path`` from this name, and the ``venv`` link can point at another release
    while the stub runs. Only the directory: ``bin/python`` itself links out of the venv."""
    python = Path(sys.executable)
    return [str(python.parent.resolve() / python.name), "-P", "-m", "hermes_cli.kanban_loop_stub", *loop_argv]


# -- what is sent -------------------------------------------------------------------------------------------------

def mirrored_skill_dir(entry: str) -> bool:
    """Whether a ``skills.external_dirs`` entry is one the hosts mirror. No other skill of the profile is sent."""
    return bool(_SKILLS.match(entry))


def _portable(value: Any) -> Any:
    """``value`` with skill dirs on the host's mirror and every other ``/Users/`` path dropped."""
    if isinstance(value, dict):
        return {k: _portable(v) for k, v in value.items() if "/Users/" not in str(k) and _keeps(v)}
    if isinstance(value, list):
        return [_portable(v) for v in value if _keeps(v)]
    return _SKILLS.sub(lambda _m: _HOST_SKILLS, value) if isinstance(value, str) else value


def _keeps(value: Any) -> bool:
    return not isinstance(value, str) or "/Users/" not in _SKILLS.sub("", value)


#: The fleet's own tool gate as a profile's config names it, below the Hermes root: the installed hook tree's
#: current release. The one link on the way is ``current``, to a release beside it.
FLEET_GATE = ("hooks-installed", "current", "hooks", "gate.py")
_GATE_PYTHON = "/usr/bin/python3"


def is_fleet_gate(hook: Any) -> bool:
    """Whether *hook*, one entry of a config's ``hooks.pre_tool_call``, runs the fleet's own tool gate and nothing
    else: exactly ``/usr/bin/python3 <root>/hooks-installed/current/hooks/gate.py``, that file being one of the
    installed tree (not a link out of it), or the pool host's ``/usr/bin/python3 -I HOST_GATE``, as
    :func:`derive_config` writes it. Any other interpreter, script, link or argument is a hook of the profile's
    own, whose rule the pool host's gate would not keep."""
    from hermes_constants import get_default_hermes_root
    try:
        argv = shlex.split(str(hook.get("command") or "")) if isinstance(hook, dict) else []
    except ValueError:
        return False
    if argv == [_GATE_PYTHON, "-I", HOST_GATE]:
        return True
    installed = get_default_hermes_root() / FLEET_GATE[0]
    if argv != [_GATE_PYTHON, str(installed.joinpath(*FLEET_GATE[1:]))]:
        return False
    try:    # the tree is the root's own folder, and only ``current`` leads on, to a release in it
        script, tree = Path(argv[1]).resolve(), get_default_hermes_root().resolve() / FLEET_GATE[0]
        return script.parts[-2:] == FLEET_GATE[2:] and script.parent.parent.parent == tree == installed.resolve()
    except (OSError, RuntimeError):     # a link that cannot be followed is not the installed gate
        return False


def only_fleet_gate(hooks: Any) -> bool:
    """Whether a config's ``hooks`` block holds the fleet's own tool gate and no other hook."""
    if not isinstance(hooks, dict):
        return False
    named = {event: entries for event, entries in hooks.items() if entries}
    entries = named.get("pre_tool_call")
    return set(named) == {"pre_tool_call"} and isinstance(entries, list) and all(map(is_fleet_gate, entries))


def derive_config(cfg: dict) -> dict:
    """The loop's config: the profile's without cron, gateway, platform and persistence blocks, on the local terminal,
    behind the host's gate. That gate judges every call but the board's, whatever the profile's own hooks match: the
    Studio's gate judges the board calls here. Without ``persistence`` a run home never puts sessions in files of their
    own: ``send_transcript_home`` brings back only its ``state.db`` and its turns, and the hosts' backups read run homes
    raw."""
    from gateway.config import Platform, platform_value
    from hermes_cli.toolset_validation import DEFAULT_PLATFORM_ROW
    platforms = {p.value for p in Platform} | Platform._bundled_plugin_platforms()[0]
    out = {k: v for k, v in cfg.items()
           if k not in ("cron", "gateway", "platforms", "hooks", "persistence") and platform_value(k) not in platforms}
    out = _portable(out)
    if isinstance(out.get("platform_toolsets"), dict):
        out["platform_toolsets"] = {k: v for k, v in out["platform_toolsets"].items()
                                    if k in ("cli", DEFAULT_PLATFORM_ROW)}
    out["terminal"] = {**(out.get("terminal") or {}), "backend": "local"}
    out["hooks"] = {"pre_tool_call": [{"command": f"/usr/bin/python3 -I {HOST_GATE}", "matcher": "(?!kanban_).*",
                                       "timeout": 10, "fail_closed": True}]}
    return out


def profile_env(home: Path) -> dict[str, str]:
    """What of the profile's whole ``.env`` is sent."""
    from agent.secret_scope import build_profile_secret_scope
    return {k: v for k, v in build_profile_secret_scope(home).items()
            if k not in _NEVER_SENT and not k.startswith("HERMES_KANBAN_")}


def _memory_settings(home: Path) -> Optional[dict]:
    """The profile's memory settings; None when it has none, none that can be read, or a link to a login file."""
    try:
        path = (home / MEMORY).resolve()
        cfg = json.loads(path.read_text(encoding="utf-8-sig")) if path.name != "auth.json" else None
        return cfg if isinstance(cfg, dict) else None
    except (OSError, ValueError):
        return None


def memory_env(home: Path) -> dict[str, str]:
    """The key of the store that answers recall, as a variable: no key is written on the host."""
    cfg = _memory_settings(home) or {}
    hindsight = str(cfg.get("recall_backend") or cfg.get("backend")).strip().lower() == "hindsight"
    return {name: str(cfg[key]) for key, name in _MEMORY_KEYS.items()
            if cfg.get(key) and hindsight == (key == "hindsight_api_key")}


def _add_memory(tar: tarfile.TarFile, home: Path) -> None:
    """Add the memory settings without their keys and read-only, whatever the profile says. Nor is the CA file they name
    sent: a pool host trusts the fleet's CA itself, and a path that is not there fails every search."""
    if not (home / MEMORY).exists():
        return
    cfg = _memory_settings(home)
    if cfg is None:
        _log(f"not sent: {MEMORY} (not a JSON object, or a link to a login file)")
        return
    cfg = {k: v for k, v in _portable(cfg).items() if k != "ca_bundle" and not k.lower().endswith(_SECRET_ENDS)}
    _add_bytes(tar, MEMORY, json.dumps({**cfg, "read_only": True}).encode())


def loop_env(home: Path) -> tuple[dict[str, str], list[str]]:
    """The loop's environment, and which of its names are sent as secrets: the profile's whole ``.env`` (owner ruling
    2026-12-24) and its memory store's key, under the card's own spawn values. The loop reads the secrets; its terminal
    keeps them from its commands (``terminal_backends.local_env_policy.loop_secret_env``)."""
    env = profile_env(home) | memory_env(home)
    own = {k: os.environ[k] for k in _SPAWN_NAMES if k in os.environ}
    own.update(TERMINAL_ENV="local", TERMINAL_CWD=os.environ["HERMES_KANBAN_WORKSPACE"])
    return env | own, sorted(env.keys() - own.keys())


def _plugin_file(info: tarfile.TarInfo) -> Optional[tarfile.TarInfo]:
    name = info.name.rsplit("/", 1)[-1]
    skip = name in ("__pycache__", ".git", "node_modules", "golden", "tests") or ".bak" in name
    return None if skip or name.startswith("test_") else info


class _HomeTar(tarfile.TarFile):
    def gettarinfo(self, name=None, arcname=None, fileobj=None):
        """None, which ``add`` skips, for a link whose target is gone: ``add`` stats it before any filter runs."""
        try:
            return super().gettarinfo(name, arcname, fileobj)
        except OSError as exc:
            _log(f"not sent: {arcname} ({exc.strerror})")
            return None


def _add_own_files(tar: tarfile.TarFile, home: Path, rel: str, without: Collection[str] = ()) -> None:
    """Add ``home/rel``, following links only inside it: a link that resolves anywhere else or nowhere, and any
    profile's ``auth.json`` under any name, is skipped and logged. Two links are followed out of the profile: its
    ``plugins`` directory (one for the whole fleet) and a ``SOUL.md`` that is another profile's ``SOUL.md``. Names in
    ``without`` are left out."""
    from hermes_constants import fleet_home_for
    top, _, rest = rel.partition("/")
    root = (home / top).resolve() / rest if rest else home.resolve() / rel
    fleet = fleet_home_for(home.resolve())
    soul = root.resolve()
    if rel == soul.name == "SOUL.md" and soul.parent.parent == fleet / "profiles" and soul.is_file():
        root = soul
    auth = [a for a in (home / "auth.json", fleet / "auth.json", *fleet.glob("profiles/*/auth.json")) if a.exists()]

    def own(info: tarfile.TarInfo) -> Optional[tarfile.TarInfo]:
        if info.name.rsplit("/", 1)[-1] in without:
            return None
        path = root / info.name[len(rel):].lstrip("/")
        real = path.resolve()
        if (root.resolve() != root or not real.is_relative_to(root) or "auth.json" in (path.name, real.name)
                or any(real.samefile(a) for a in auth)):
            _log(f"not sent: {info.name} (resolves to {real})")
            return None
        return _plugin_file(info)

    if os.path.lexists(root):
        tar.add(root, arcname=rel, filter=own)


def _add_bytes(tar: tarfile.TarFile, name: str, data: bytes) -> None:
    info = tarfile.TarInfo(name)
    info.size, info.mode = len(data), 0o600
    tar.addfile(info, io.BytesIO(data))


#: In a URL: a name or a password before the ``@``, or a query that gives a value. Each ``${NAME}`` in it reads as a NUL,
#: which can be the start of the URL and is no value.
_URL_LOGIN = re.compile(r"(?:://|\0)[\0:]*[^/\s@:\0][^/\s@]*@|(?:://|\0)[^\s?&]*[?&]\S*=\0*[^&\s#\0]")


def _kept(logins: Collection[Login]) -> Callable[[str], bool]:
    """Whether a config text is what one of ``logins`` needs, as it reads with the variables that are sent: exactly its
    key or a header of it, or its address, whose path may end in a slash more or less."""
    from hermes_cli.config import _ENV_REF_RE, _env_ref_var_name
    env = {name: value for login in logins for name, value in login.env.items()}
    keep = {*env.values(), *(text for login in logins for text in login.headers.values())}

    def address(text: str) -> str:
        return text if "?" in text or "#" in text else text.rstrip("/")     # there the end is a value's, not the path's
    addresses = {address(login.url) for login in logins}

    def kept(text: str) -> bool:
        text = _ENV_REF_RE.sub(lambda ref: env.get(_env_ref_var_name(ref[1]) or "", ref[0]), text)
        return text in keep or address(text) in addresses
    return kept


def _written_out(value: Any, secret: bool, kept: Callable[[str], bool]) -> bool:
    """Whether a config value is a credential itself: any text where ``secret``, else a URL with a login in it. A
    ``${NAME}`` is none, alone, after ``Bearer`` or in a URL; nor is what is ``kept``."""
    from hermes_cli.config_credential_values import _ENV_REF_RE, _mask_candidate
    from hermes_cli.config_secret_display import _maskable_secret_text
    text = _maskable_secret_text(value)
    if kept(text):
        return False
    return bool(_mask_candidate(text) if secret else _URL_LOGIN.search(_ENV_REF_RE.sub("\0", text)))


def _without_keys(value: Any, kept: Callable[[str], bool], secret: bool = False) -> Any:
    """``value`` without the credentials that are written out in it (:func:`_written_out`). Where a key names a
    credential, a block of headers or one of variables, every text below it is one: their names say nothing sure."""
    from hermes_cli.config import _is_secret_config_key
    if isinstance(value, list):
        return [_without_keys(v, kept, secret) for v in value if not _written_out(v, secret, kept)]
    if not isinstance(value, dict):
        return value
    out = {}
    for key, v in value.items():
        name = str(key).lower()
        held = (secret or _is_secret_config_key(name) or name.endswith("headers")
                or isinstance(v, dict) and name.endswith(("env", "environment")))
        if not _written_out(v, held, kept):
            out[key] = _without_keys(v, kept, held)
    return out


def home_tar(home: Path, over: Optional[dict] = None, logins: Optional[Collection[Login]] = None,
             box: Optional[dict] = None) -> bytes:
    """The per-run home: derived config (``over`` replaces whole top-level settings of it), soul, memory settings, and the provider and enabled plugins (the model lane is
    one of them). ``logins``: the config holds no written-out credential but what these need; None leaves it as it is. The profile's
    ``prompt-trim.off`` is not sent: the config that is sent says off instead. ``box``: the one route of a helper in a box,
    which is sent only what ``kanban_helper_sent`` names."""
    import hermes_yaml as yaml
    from agent.prompt_trim import OFF_FILE
    from hermes_cli import kanban_helper_sent
    from hermes_cli.config import read_user_config_raw
    cfg = read_user_config_raw(home / "config.yaml")
    derived = derive_config(cfg)
    sent = (kanban_helper_sent.config(derived, box) if box else derived) | (over or {})
    if (home / OFF_FILE).exists():
        sent["agent"] = {**(sent.get("agent") or {}), "prompt_trim": {"enabled": False}}
    if logins is not None:
        kept, model = _kept(logins), sent.get("model")
        if isinstance(model, dict) and _written_out(model.get("api"), True, kept):
            sent["model"] = {k: v for k, v in model.items() if k != "api"}      # a key here, an address in ``providers``
        sent = _without_keys(sent, kept)
    text = yaml.safe_dump(sent, sort_keys=False).encode()
    out = io.BytesIO()
    with _HomeTar.open(fileobj=out, mode="w:gz", dereference=True) as tar:
        _add_bytes(tar, "config.yaml", text)
        plugins = (cfg.get("plugins") or {}).get("enabled") or []
        files = ["SOUL.md", ".no-bundled-skills", "plugins/model-providers", *(f"plugins/{p}" for p in plugins)]
        if box:
            files = [".no-bundled-skills", "plugins/model-providers"]
        else:
            _add_memory(tar, home)
        for rel in files:
            if ".." not in rel:
                _add_own_files(tar, home, rel, kanban_helper_sent.NOT_CODE if box else ())
    return out.getvalue()


def host_ssh_argv(host: Any, remote: str) -> list[str]:
    """argv of one connection to pool host ``host`` (a ``PoolHost``) that runs ``remote`` there."""
    from hermes_cli.kanban_worker_pool import _ssh_argv
    ssh, *rest = _ssh_argv(host, remote)
    return [ssh, "-T", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
            "-o", "ControlMaster=no", "-o", "ControlPath=none", *rest]


def placed_ssh_argv(remote: str) -> list[str]:
    """argv of one connection to this run's placed host that runs ``remote`` there. The connection's systemd scope holds
    the whole worker, so it is registered for the run first: the release records the run's memory from the registered
    scopes (``kanban_headroom.measure_run_footprint``), and without this one it read only those of this side's own
    file reads (an attach), about 0.01 GB (t_338ca78b). In bash by name: the host's login shell can be another."""
    from hermes_cli.kanban_worker_pool import PoolHost
    from terminal_backends.ssh import _register_scope
    placed = json.loads(os.environ["KANBAN_WORKER_PLACEMENT"])
    env = placed["env"]
    host = PoolHost(name=placed["host"], ssh_host=env["TERMINAL_SSH_HOST"], ssh_user=env["TERMINAL_SSH_USER"],
                    ssh_port=int(env.get("TERMINAL_SSH_PORT") or 22), ssh_identity=env.get("TERMINAL_SSH_KEY"),
                    slots=None, capacity_pct=100.0, absence="", profiles=(), state="up", enabled=True, priority=0)
    register = _register_scope(env.get("TERMINAL_SSH_CONTROL_SCOPE") or "")
    return host_ssh_argv(host, (f"bash -c {shlex.quote(register)}; " if register else "") + remote)


def boot_remote(commit: str, entry: str = "hermes_cli.kanban_loop_remote", before: str = "") -> str:
    """The command a host runs for the one connection: ``entry``'s ``main`` under the named commit's generation,
    with its environment and the gate; anything else exits before the far side says hello."""
    boot = ("import sys; sys.path.insert(0, sys.argv.pop()); "
            f"from {entry} import main; main()")
    return (f'{before}g="$HOME/.hermes-worker/hermes-cli/gen-{commit[:12]}"; '
            f'[ -x "$g/venv/bin/python" ] && [ -f {HOST_GATE} ] || '
            f'{{ echo "loop host: no linked environment for {commit[:12]}, or no gate" >&2; exit {NO_GENERATION}; }}; '
            f'HERMES_DISABLE_LAZY_INSTALLS=1 exec "$g/venv/bin/python" -P -c {shlex.quote(boot)} "$g/checkout"')


def ssh_argv(commit: str, task_id: str) -> list[str]:
    """One connection to the run's loop. The host runs only the named commit's generation, with its environment and
    the gate; anything else exits before the loop says hello, which :func:`serve` reads as a refusal."""
    # The task assignment is spelled out: fleet-worker-shell picks the session's TMPDIR from it.
    return placed_ssh_argv(boot_remote(commit, entry="hermes_cli.kanban_loop_attach",
                                       before=f'export HERMES_KANBAN_TASK={shlex.quote(task_id)}; '))


# -- answering the loop -------------------------------------------------------------------------------------------

def _log(msg: str) -> None:
    print(f"[loop-stub] {msg}", flush=True)


#: Of a session's row: the chat it belongs to, and where its next message goes.
_CHAT = ("user_id", "session_key", "chat_id", "chat_type", "thread_id", "display_name", "origin_json", "handoff_state",
         "handoff_platform", "transport_profile")
#: All that is taken of the row of a session that was in a box: when it ran and how long it is. No cost, title or prompt.
_BOXED = ("id", "source", "started_at", "ended_at", "end_reason", "model", "message_count", "tool_call_count")


def _of_a_helper(payload: dict, boxed: bool) -> dict:
    """A card-event helper's moved session as nobody's chat and nobody's child: its home side names no parent for it."""
    session = payload["session"] | {name: None for name in (*_CHAT, "parent_session_id") if name in payload["session"]}
    session["source"] = "kanban"
    if not boxed:
        return {**payload, "session": session}
    return {"session": {name: session[name] for name in _BOXED}, "messages": payload["messages"]}


def unpacked_to(limit: int, packed: str) -> bytes:
    """A store as it was sent. One of more than ``limit`` bytes is refused, and not unpacked further than that."""
    stream = zlib.decompressobj(wbits=31)       # one gzip member, as ``pack_store`` makes it
    store = stream.decompress(base64.b64decode(packed, validate=True), limit + 1)
    if len(store) > limit or not stream.eof:
        raise ValueError(f"cut off, or more than {limit} bytes")
    return store


def import_transcript(data: bytes, only: Optional[str] = None, boxed: bool = False) -> tuple[int, int, int]:
    """Import a per-run store into this profile's store: (sessions added, already present, in the sent store). A
    session already here is left as it is; one that could not be exported counts only in the last number. An empty
    session the gateway's ledger references is in none of them: it cannot move, and holds nothing to keep. The file is
    checked and read whole before the first write. This is the store-to-store move, not the session-file import, which
    refuses a session over 5 MiB and drops its usage rows. ``only``: the one session id of a card-event helper's run;
    whatever else its store holds is not looked at (:func:`_of_a_helper`)."""
    from persistence import SessionLedgered
    from persistence.conversation.sessions import SessionWindow
    from persistence_assembly import (
        AdminUnsupported, open_persistence_reader, open_profile_repair, open_store_admin, profile_scope)
    from hermes_cli.sessions_repair_profiles import _parents_first
    with tempfile.TemporaryDirectory(prefix="loop-transcript-") as tmp:
        path = Path(tmp) / "state.db"
        path.write_bytes(data)
        admin = open_store_admin(path)
        source = open_profile_repair(profile_scope(home=path.parent), read_only=True)
        target = open_profile_repair(profile_scope(), read_only=False)
        if (isinstance(admin, AdminUnsupported) or isinstance(source, AdminUnsupported)
                or isinstance(target, AdminUnsupported)):
            raise ValueError("this profile's store takes no moved session")
        check = admin.verify_file(path)
        if check["valid"] is not True:
            raise ValueError(check["message"])
        with open_persistence_reader(path) as store:
            ids = [e.session.session_id for e in store.sessions.search_sessions(window=SessionWindow(limit=None))]
        if only is not None:
            if only not in ids:
                raise ValueError(f"it has no session {only}, the one of this run")
            if len(ids) > 1:
                _log(f"transcript: {len(ids) - 1} sessions of other ids left out")
            ids = [only]
        payloads = []
        for sid in ids:
            try:
                payloads.append(source.export_session_for_move(sid))
            except SessionLedgered:
                if source.count_messages_all(sid):
                    raise
                _log(f"transcript: {sid} is ledgered and empty, left out")
        whole = [p for p in payloads if p is not None]
        if only is not None:
            whole = [_of_a_helper(p, boxed) for p in whole]
        sent = _parents_first(whole)
    landed = [target.import_moved_session(p, profile_name=os.environ["HERMES_PROFILE"]) for p in sent]
    return landed.count("imported"), landed.count("present"), len(payloads)


def _unpacked(packed: str) -> bytes:
    return gzip.decompress(base64.b64decode(packed, validate=True))


def import_turns(sent: dict, host: Optional[str], unpacked: Callable[[str], bytes] = _unpacked) -> None:
    """Add the turns a run on ``host`` ``sent`` (``pack_turns``) to this profile's Blackbox store, where cost reports and
    the usage ledger read them: a Claude Duet turn has its dollars nowhere else. Raises when they were not added, also
    when the host could not read them or its commit does not send them yet: the run then still owes them."""
    if sent.get("turns_unread"):
        raise OSError(f"the run's turns could not be read: {sent['turns_unread']}")
    if "turns" not in sent:
        raise ValueError(f"{host} sent no turns field: its commit is older than the one that sends them")
    if sent["turns"] is None:           # the run recorded none
        return
    from plugins.blackbox.move import take
    _log(f"turns: {take(unpacked(sent['turns']), host)} rows added")


class Stub:
    def __init__(self, commit: str, task: Optional[str] = None):
        from hermes_cli.config import load_config
        from agent.shell_hooks.runner import _make_callback
        from agent.shell_hooks.spec import _parse_hooks_block
        from tools import kanban_tools
        self.kt, self.commit = kanban_tools, commit
        self.task = task or os.environ["HERMES_KANBAN_TASK"]
        self.fence = self.named()
        from hermes_cli.kanban_loop_attach import FENCE
        if not FENCE.fullmatch(self.fence):
            raise SystemExit(f"loop stub: {self.fence!r} cannot name a run on a host")
        self.host = json.loads(os.environ.get("KANBAN_WORKER_PLACEMENT") or "{}").get("host")
        self.gates = [_make_callback(s) for s in _parse_hooks_block(load_config().get("hooks"))
                      if s.event == "pre_tool_call"]
        self.sent = self.started = False    # a start went to the host; the loop said hello
        self.over = False                   # this process was told to end, or gave the run up: no request is applied
        self.code: Optional[int] = None
        self.code_at = float("-inf")    # when the receipt was recorded
        self.code_removed = False
        self.fault: Optional[str] = None    # the host's word on why its loop ended: a write of the run's files failed
        self.why = ""                       # the loop's own word on why it ended itself
        self.did: Any = None                # the host's word on what a helper had done when its run ended
        self.store: Optional[str] = None    # the run's store on the host, until all of it is here

    def named(self) -> str:
        """Names the run on its host; the loop is not sent it. A run with no id is named by this process, which is one
        run. Card and run ids are one board's: the board is named too, by this host and the board's file."""
        board = hashlib.sha256(f"{os.uname().nodename}:{os.path.realpath(os.environ['HERMES_KANBAN_DB'])}".encode())
        return f"{board.hexdigest()[:12]}-{self.task}-{os.environ.get('HERMES_KANBAN_RUN_ID') or f'pid{os.getpid()}'}"

    def die(self, signum: int) -> None:
        """This process was told to end, and the host was asked to end the run."""
        _die(signum)

    def _event(self, kind: str, **payload: Any) -> None:
        from hermes_cli.kanban_worker_route import _append_run_event
        _append_run_event(kind, {"host": self.host, "commit": self.commit, **payload})

    def answer(self, msg: dict) -> Any:
        return getattr(self, "on_" + str(msg.get("op")))(msg)

    def sending(self) -> None:
        """A start is about to go to the host: from here on a loop of this run may exist there, and the dispatcher
        must be able to find it."""
        if not self.sent:
            self.sent = True
            self._event(SENT, fence=self.fence)

    def on_hello(self, msg: dict) -> None:
        if not self.started:
            self.started = True
            self.store = msg["transcript"]
            self._event(STARTED, home=msg["home"], transcript=msg["transcript"], fence=self.fence)

    def over_there(self, **word: Any) -> None:
        """Write on the run that it is over on its host, and how that is known; before it, that its transcript is
        still there, when the loop did not live to send it or it was refused here."""
        from hermes_cli.kanban_loop_transcript import OWED
        if self.store:
            self._event(OWED, transcript=self.store)
        self._event(ENDED, **word)

    def on_tool(self, msg: dict) -> str:
        """The registry's own handler, behind the Studio's gate. Only the kanban toolset: the loop must not reach any
        other tool on this host."""
        from tools.registry import tool_error
        name, args = str(msg["name"]), dict(msg["args"])
        entry = self.board_tool(name)
        if entry is None:
            return tool_error(f"{name} is not a board tool")
        os.environ["HERMES_SESSION_ID"] = str(msg.get("session") or "")     # provenance on comments and handbacks
        for gate in self.gates:
            verdict = gate(tool_name=name, args=args, session_id=msg.get("session") or "") or {}
            if verdict.get("action") in ("block", "approve"):               # nobody is here to approve
                return tool_error(str(verdict.get("message") or f"{name} refused by the gate"))
            args.update(verdict.get("args") or {})
        if why := self.strays(args):
            return tool_error(f"{name} refused: {why}")
        try:
            return self.call(entry, args, msg)
        except Exception as exc:
            return tool_error(f"{name}: {type(exc).__name__}: {exc}")

    def board_tool(self, name: str) -> Any:
        from tools.registry import registry
        entry = registry.get_entry(name)
        return entry if entry is not None and entry.toolset == "kanban" else None

    def call(self, entry: Any, args: dict, msg: dict) -> str:
        return entry.handler(args, **({"task_id": msg["task_id"]} if msg.get("task_id") else {}))

    def strays(self, args: dict) -> Optional[str]:
        """Why a board call is not made with the arguments the gates left it; a worker's always is."""
        return None

    def on_tick(self, msg: dict) -> list[str]:
        """Heartbeat when due (the existing bridge keeps its own 60 s interval) and new operator comments."""
        notes: list[str] = []
        self.kt.heartbeat_current_worker_from_env(progress_at=msg.get("progress_at"))
        self.kt.inject_new_comments_from_env(SimpleNamespace(steer=lambda text: notes.append(text) or True))
        return notes

    def on_refusal(self, msg: dict) -> bool:
        from hermes_cli.kanban_worker_exit import block_on_safeguard_refusal
        return block_on_safeguard_refusal(msg["result"])

    def on_absent(self, msg: dict) -> bool:
        from hermes_cli.kanban_worker_exit import block_on_rail_absent
        return block_on_rail_absent(msg["message"])

    def on_budget(self, msg: dict) -> None:
        import logging
        from agent.turn_finalizer import _record_kanban_budget_exhausted
        _record_kanban_budget_exhausted(self.task, msg["used"], msg["max"], logging.getLogger(__name__))

    def unpacked(self, packed: str) -> bytes:
        return _unpacked(packed)

    def landed(self, store: bytes) -> tuple[int, int, int]:
        return import_transcript(store)

    def on_transcript(self, msg: dict) -> bool:
        """Whether every session and every turn of the run is in the profile's stores now. False never changes the
        run's exit."""
        try:
            added, present, total = self.landed(self.unpacked(msg["store"]))
            import_turns(msg, self.host, self.unpacked)
        except Exception as exc:
            _log(f"transcript refused, it stays on {self.host}: {type(exc).__name__}: {exc}")
            return False
        whole = added + present == total
        if whole:
            self.store = None
        _log(f"transcript: {added} added, {present} present, of {total} sessions"
             + ("" if whole else f"; incomplete, it stays on {self.host}"))
        return whole

    def on_exit(self, msg: dict) -> None:
        from hermes_cli.kanban_loop_remote import CODE_REMOVED
        from hermes_cli.kanban_worker_exit import write_exit_status
        self.code, self.code_at = int(msg["code"]), time.monotonic()
        self.code_removed = msg.get("failure_reason") == CODE_REMOVED
        write_exit_status(self.code, msg.get("failure_reason"), exit_class=msg.get("exit_class"),
                          model_turn_completed=bool(msg.get("model_turn_completed")))

    def ended(self, rc: int, **output: Any) -> int:
        """Exit code for a loop that ended, or was given up, with no receipt. ``output``: what of the loop's output
        was not read, for the event."""
        from hermes_cli.kanban_db_dispatch import task_and_events
        task, events = task_and_events(self.task)
        if task is None or str(task.current_run_id) != os.environ.get("HERMES_KANBAN_RUN_ID"):
            return 0                                                       # handed back before the loop ended
        if not self.started and 0 <= rc != 255:
            _log(f"{self.host} refused the loop for {self.commit[:12]} (rc {rc}); the card's next run leaves this host out")
            self._event(REFUSED, rc=rc)
            return INFRA_EXIT
        losses = sum(e.kind == LOST for e in events)
        said = {k: v for k, v in (("fault", self.fault), ("why", self.why)) if v}
        _log(f"the loop on {self.host} is gone (rc {rc}), loss {losses + 1} on this card"
             + "".join(f": {v}" for v in said.values()))
        self._event(LOST, rc=rc, **said, **output)
        return INFRA_EXIT if losses < FREE_LOSSES else 1


class _Stopped(BaseException):
    """This process was signalled to end: the dispatcher's reclaim or timeout."""


def _stopped(signum: int, _frame: Any) -> None:
    raise _Stopped(signum)


def _die(signum: int) -> None:
    """End this process by the signal it was sent, as if it had never been caught: the dispatcher reads that."""
    signal.signal(signum, signal.SIG_DFL)
    os.kill(os.getpid(), signum)  # windows-footgun: ok — the stub of a pool-host loop runs on a POSIX board host


class Line:
    """This side of the loop's two files, across connections: how far each is read, and the last answer sent. A
    request is answered when its line is read, and the offset moves past it in the same step, so a request is never
    answered twice. The answer itself goes again with every new connection: the one that carried it may have died
    first, and the loop takes an answer once.

    A thread of its own reads each connection to its end, whatever the main thread does: it writes the loop's output
    to the run log and queues the requests. So a long answer on its way to the host never waits for output on its way
    here, and the two ends cannot block each other."""

    def __init__(self, connect, stub: Stub):
        self.connect, self.stub = connect, stub
        self.req_at = self.log_at = self.tries = 0
        self.last: Optional[dict] = None
        self.silent = False         # the last connection was alive and said nothing for the bounded wait
        self.proc: Optional[subprocess.Popen] = None
        self._lock = threading.Lock()
        self.stamp: Optional[int] = None    # the host's newest clock stamp, to send back
        self._stamped, self.stopped = threading.Event(), threading.Event()
        self.said: Optional[dict] = None    # the host's newest word on whether the run is dead, and by which proof
        self.gone = False                   # the host said the loop has ended and all it wrote is read here
        self.word_at = time.monotonic()     # the loop's last word: output or a request
        self.frame_at = time.monotonic()    # the connection's last word of any kind, a stamp included

    def _open(self, wait: float = HERE_SECONDS, **more: Any) -> tuple[subprocess.Popen, Any]:
        """A new connection, and its header once the far end has said it is there. A start goes only then, so a
        connection that never reached the host has started nothing there."""
        from hermes_cli.kanban_loop_attach import Reader
        with self._lock:                    # the header is the connection's first line: nothing before it
            self.proc = None
            self.proc = proc = self.connect()
            assert proc.stdout is not None, "the loop's connection is two pipes"
            reader = Reader(proc.stdout.fileno())
            if reader.line(wait) is None:
                raise ConnectionError("the host did not answer")
            if "start" in more:
                self.stub.sending()
            self._write(proc, {"fence": self.stub.fence, "req_at": self.req_at, "log_at": self.log_at,
                               "resend": self.last, **more})
        return proc, reader

    @staticmethod
    def _write(proc: Optional[subprocess.Popen], value: Any) -> None:
        if proc is None or proc.stdin is None:
            raise BrokenPipeError("no connection")
        proc.stdin.write(json.dumps(value).encode() + b"\n")
        proc.stdin.flush()

    @staticmethod
    def _close(proc: Optional[subprocess.Popen], seconds: float) -> int:
        """End a connection this side is done with; its exit code, 255 for one that had to be killed or never was."""
        if proc is None:
            return 255
        with contextlib.suppress(OSError):
            if proc.stdin is not None:
                proc.stdin.close()
        try:
            return proc.wait(seconds)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            return 255

    def send(self, value: Any) -> None:
        with self._lock:
            self._write(self.proc, value)

    def echo(self, ended: threading.Event) -> None:
        """Send each of the host's stamps back: that, and nothing else, tells the loop this process is there. Not from
        the reading thread: a send can wait behind one long answer, and the reading must go on meanwhile."""
        while not ended.is_set():
            if self._stamped.wait(1.0):
                self._stamped.clear()
                with contextlib.suppress(OSError, ValueError):      # no connection now: the next one is stamped
                    self.send({"beat": self.stamp})

    def _read(self, reader: Any, frames: queue.SimpleQueue) -> None:
        """Read one connection to its end: output into the run log, where ssh used to write it; requests and the
        host's own words into ``frames``, then None."""
        with contextlib.suppress(OSError, ValueError):
            while (line := reader.line()) is not None:
                frame = json.loads(line)
                self.frame_at = time.monotonic()
                if "stamp" in frame:
                    self.stamp = frame["stamp"]
                    self._stamped.set()
                    continue
                if "log" in frame:
                    if (data := reader.take(frame["log"])) is None:
                        break
                    while data:
                        data = data[os.write(2, data):]
                    self.log_at = frame["at"]
                elif "at" in frame:
                    if (body := reader.line()) is None:
                        break
                    frames.put((frame["at"], json.loads(body)))
                else:
                    self.stub.did = frame.get("did", self.stub.did)
                    if "dead" in frame:
                        self.said = frame
                        self.stopped.set()
                    frames.put((None, frame))
                self.word_at = time.monotonic()
        frames.put(None)

    def _answer(self, at: int, frame: dict) -> None:
        """Apply one request and answer it. Not one of another run, and none once this process is ending: the loop
        is then told its link is closed, and what it was told was not applied must not be."""
        if self.stub.over or frame.get("fence") != self.stub.fence:
            return
        self.last = {"seq": frame["seq"], "answer": self.stub.answer(frame)}
        self.req_at, self.word_at = at, time.monotonic()
        self.send(self.last)

    def _frames(self, frames: queue.SimpleQueue) -> bool:
        """Answer the connection's requests to its end. True when it was left alive instead: after the receipt the
        loop is at its end, the host may never say so, and it said nothing for the bounded wait. A connection that
        stays open and brings nothing at all, not even a stamp, is broken."""
        while True:
            try:
                item = frames.get(timeout=1.0)
            except queue.Empty:
                if self.stub.code is not None and time.monotonic() - self.word_at > EXIT_WAIT_SECONDS:
                    return True
                if time.monotonic() - self.frame_at > STALL_SECONDS:
                    raise ConnectionResetError(f"it brought nothing for {STALL_SECONDS} s") from None
                continue
            if item is None:
                return False
            at, frame = item
            if at is not None:
                self._answer(at, frame)
            elif "gone" in frame:           # the loop ended and all it wrote is read: the host may end what is left
                self.gone = True
                self.stub.fault, self.stub.why = frame.get("fault"), str(frame.get("why") or "")
                self.send({"done": True})
            elif "attached" in frame and self.tries:    # the first word of a connection that is not the run's first
                running = bool(frame.get("running", True))
                self.stub._event(REATTACHED, tries=self.tries, running=running)
                _log(f"attached to the loop on {self.stub.host} again; it ran on" if running else
                     f"connected to {self.stub.host} again; its loop has ended, reading what it left")
                self.tries = 0

    def run(self, **more: Any) -> int:
        """One connection, from its header to its end; returns ssh's exit code."""
        from agent.memory_provider import spawn_context_thread
        try:
            proc, reader = self._open(**more)
        except OSError as exc:              # ssh did not start, the host never spoke, or it ended before the header
            _log(f"no connection: {type(exc).__name__}: {exc}")
            return self._close(self.proc, 5)
        self.silent, self.word_at, self.frame_at = False, time.monotonic(), time.monotonic()
        frames: queue.SimpleQueue = queue.SimpleQueue()
        spawn_context_thread(self._read, name="loop-stub-read", args=(reader, frames)).start()
        broke = False
        try:
            self.silent = self._frames(frames)
        except (BrokenPipeError, ConnectionResetError) as exc:
            _log(f"connection broke: {type(exc).__name__}: {exc}")
            broke = True
        return self._close(proc, 5 if broke or self.stub.code is not None else EXIT_WAIT_SECONDS)

    def stop(self) -> Optional[dict]:
        """Have the host end the run and prove it dead: down the open connection, then over one made for these few
        words. Returns the host's word (``dead`` with its proof, or not dead), or None when ``STOP_WAIT_SECONDS``
        brought none: the dispatcher then asks the host. From here on this process applies no request."""
        self.stub.over = True
        until = time.monotonic() + STOP_WAIT_SECONDS
        with contextlib.suppress(OSError, ValueError, subprocess.SubprocessError):
            proc = self.proc
            if proc is not None and proc.poll() is None:
                self.stopped.clear()
                self.send({"stop": True})
                if self.stopped.wait(STOP_WAIT_SECONDS - 3):
                    return self.said
            proc, reader = self._open(max(until - time.monotonic(), 0), stop=True)
            while (line := reader.line(max(until - time.monotonic(), 0))) is not None:
                said = json.loads(line)
                if isinstance(said, dict):
                    self.stub.did = said.get("did", self.stub.did)
                if isinstance(said, dict) and "dead" in said:
                    self.said = said
                    return said
        return None

    def end(self) -> bool:
        """:meth:`stop`, and the word on the run that it is dead, when the host proved it."""
        said = self.stop() or {}
        if said.get("dead"):
            self.stub.over_there(how="dead", proof=said.get("proof"))
        return bool(said.get("dead"))

    def where(self) -> str:
        return f"~/.hermes-worker/loops/{self.stub.fence}/log on {self.stub.host}"

    def leave(self) -> None:
        """After the receipt, when the host has not said the run is dead: have it ended (it used to end with the
        connection), and say in the run log what of its output was not read and where that stays."""
        said = self.stop()
        if said is None:
            _log(f"the loop's output was read up to byte {self.log_at}; the host could not be asked how much more "
                 f"there is. What follows that byte stays in {self.where()}")
        elif said.get("dead"):       # :func:`serve` writes the word on the run
            _log(f"the run on {self.stub.host} was ended; {max(said.get('log_size', 0) - self.log_at, 0)} bytes of its "
                 f"output were not read and stay in {self.where()}")
        else:
            _log(f"{self.stub.host} could not end the run: something of it still lives there. The dispatcher asks it "
                 f"again; the output read stops at byte {self.log_at}, the rest stays in {self.where()}")


def serve(connect, start: dict, stub: Stub, tied: bool = False) -> int:
    """Start the loop over ``connect()`` (a new connection's ``Popen``, its two pipes), answer its requests until it
    ends, connecting again whenever the connection does first, and return this process's exit code. ``tied``: one
    connection, which the host is told to end the run with."""
    from agent.memory_provider import spawn_context_thread
    from hermes_cli.kanban_loop_attach import GONE
    line, ended = Line(connect, stub), threading.Event()
    spawn_context_thread(line.echo, name="loop-stub-echo", args=(ended,)).start()
    before = {s: signal.signal(s, _stopped) for s in (signal.SIGTERM, signal.SIGHUP)}  # windows-footgun: ok — a board host with pool hosts is POSIX; this runs only for a card placed on one
    output: dict[str, str] = {}
    try:
        rc, down = line.run(start=start, **({"tied": True} if tied else {})), time.monotonic()
        # A start that went to the host may have started a loop, whatever became of its connection: it goes again,
        # under the same fence, until the loop says hello. A connection that never reached the host sent none, and a
        # host that refused in so many words (an exit code of its own) has no loop.
        while not tied and rc != GONE and (stub.started or (stub.sent and (rc <= 0 or rc == 255))):
            if not line.tries:              # the connection that just ended had reached the loop: the wait starts here,
                down = time.monotonic()     # not at the loop's last word, which a long command makes old
            away = time.monotonic() - down
            if stub.code is not None:       # the receipt is recorded and stays; what is owed is the loop's last output
                if line.silent or time.monotonic() - stub.code_at > TEARDOWN_SECONDS:
                    line.leave()
                    break
            elif away > GIVE_UP_SECONDS:    # on this process's monotonic clock; the loop's end is 15 minutes on its own
                stub.over = True
                output = {"output": f"read up to byte {line.log_at}; what follows stays in {line.where()}"}
                _log(f"no connection to {stub.host} for {away:.0f} s: its loop has ended itself. Its output was "
                     f"{output['output']}")
                stub.over_there(how="unreachable", seconds=int(away))
                break
            pause = min(2 ** line.tries, RETRY_MAX_SECONDS)
            line.tries += 1
            _log(f"connection to {stub.host} ended (rc {rc}); "
                 + ("the loop runs on there, " if stub.started else "its start had been sent, ") + f"connecting again in {pause} s")
            time.sleep(pause)
            rc = line.run(**({} if stub.started or line.gone else {"start": start}))
        if (line.said or {}).get("dead"):   # also of a start the host refused: its loop came and went
            stub.over_there(how="dead", proof=(line.said or {}).get("proof"))
    except _Stopped as stop:
        line.end()
        stub.die(stop.args[0])
        raise
    finally:
        ended.set()
        for signum, handler in before.items():
            signal.signal(signum, handler)
    if stub.code_removed:       # after the loop's own last words: the crash line quotes the end of this log
        _log(f"code generation {stub.commit[:12]} was removed on {stub.host} under the loop, which then exited {stub.code}")
    return stub.ended(rc, **output) if stub.code is None else stub.code


def _main_at(commit: str) -> int:
    """:func:`main` of ``commit``'s own copy of this module, every import after it from ``commit`` too. A commit that is
    not in this checkout raises: no other one may run in its place."""
    import importlib
    from hermes_cli.pinned_imports import pin_imports
    pin_imports(ROOT, commit)
    then = importlib.import_module("hermes_cli.kanban_loop_stub")     # this one is ``__main__``
    vars(then)["runtime_commit"] = lambda: commit                     # its own answer is the tree's HEAD
    return then.main()


def main() -> int:
    asked = os.environ.pop(COMMIT_ENV, None)
    if asked and asked != runtime_commit():
        return _main_at(asked)
    from hermes_cli.pinned_imports import pin_imports
    commit = runtime_commit() or ""
    try:
        pin_imports(ROOT, commit)       # before any other import: a handler's own imports run hours from here
    except (OSError, subprocess.SubprocessError) as exc:
        _log(f"imports not pinned to {commit[:12]}, a deploy during this run can break board calls: {exc}")
    from agent.delegation_context import claim_kanban_worker_authority
    from agent.execution import enter_process_from_env
    claim_kanban_worker_authority()
    enter_process_from_env()
    home = Path(os.environ["HERMES_HOME"])
    from agent.redact_home_files import masks_for_loop
    from hermes_cli.config import load_config_readonly
    from hermes_cli.kanban_db_graph import fences_let_go
    from hermes_cli.env_loader import load_hermes_dotenv
    from hermes_cli.kanban_provider_health import _usage_registry_path
    from hermes_cli.model_registry import model_meta_view, plugin_views_to_send, slot_view
    from hermes_cli.process_env_files import apply_process_env_files
    from hermes_constants import hermes_home_key
    env, secret_names = loop_env(home)  # before this process loads the profile's .env for its own handlers
    load_hermes_dotenv(hermes_home=home)
    apply_process_env_files(load_config_readonly())
    from agent.only_model_endpoint import real_start_refusal
    if refusal := real_start_refusal("kanban worker"):
        from hermes_cli.kanban_db import KANBAN_TERMINAL_PROVIDER_EXIT_CODE
        from hermes_cli.kanban_worker_exit import write_exit_status
        _log(refusal)
        write_exit_status(KANBAN_TERMINAL_PROVIDER_EXIT_CODE)
        return KANBAN_TERMINAL_PROVIDER_EXIT_CODE
    from hermes_cli.kanban_board_ref import start_refusal
    if refusal := start_refusal():      # every board call of the loop would be refused here; do not start it
        from hermes_cli.kanban_worker_exit import write_exit_status
        _log(refusal)
        write_exit_status(1)
        return 1
    stub = Stub(commit)
    tied = os.environ.pop(WAITS_ENV, None) is None
    if not stub.kt.register_current_worker_from_env():
        return 0                        # the run was already reclaimed
    stub.on_tick({})                    # seeds the comment watermark: what is on the card now is in kanban_show
    _log(f"loop on {stub.host} at {commit[:12]}; environment names sent: {' '.join(sorted(env))}")
    masks = masks_for_loop(hermes_home_key(home))  # digests only: this adds no value to what is sent
    _log("credential digests sent: " + (str(sum(map(len, masks["sizes"].values()))) if masks else "none, masking is off"))
    if tied:
        _log("the dispatcher that started this run runs code from before a card's next run waited for its host's "
             "proof (it is restarted later than its files were deployed): this loop ends with its connection, as before")
    registry = _usage_registry_path()   # the lane plugins mint ``claude-alr`` only where they can read it
    start = {"commit": commit, "task": stub.task, "argv": sys.argv[1:], "env": env, "secret_names": secret_names,
             "masks": masks, "profile": os.environ["HERMES_PROFILE"], "home": base64.b64encode(home_tar(home)).decode(),
             "beside": fences_let_go(stub.task, SENT, ENDED),
             "slots": slot_view(),      # a file of the root, not the profile; a bare ``opus`` gets no cache markers
             "meta": model_meta_view(),  # this process is new: it knows no tier the file has lost
             "plugin_views": plugin_views_to_send(),
             "registry": registry.read_text(encoding="utf-8-sig") if registry.is_file() else ""}
    def connect() -> subprocess.Popen:
        pipe = subprocess.PIPE
        # detached-spawn: ok — ssh must outlive a SIGTERM of this process's session long enough to carry the stop to the host
        return subprocess.Popen(ssh_argv(commit, stub.task), stdin=pipe, stdout=pipe, start_new_session=True)

    code = serve(connect, start, stub, tied)
    if stub.code is None:
        from hermes_cli.kanban_worker_exit import write_exit_status
        write_exit_status(code)
    return code


if __name__ == "__main__":
    sys.exit(main())
