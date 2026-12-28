"""Studio side of a worker whose agent loop runs on the card's pool host (``hermes_cli.kanban_loop_host`` decides).

The dispatcher starts this module where it starts ``hermes chat`` today, so its pid is the worker pid: claim, liveness,
timeout and exit receipt are unchanged. It claims the owner grant, sends the loop a per-run home and environment over
ONE ssh connection, then blocks on that pipe and answers the loop's requests (one JSON line each,
``hermes_cli.kanban_loop_remote``) with the existing kanban handlers. The grant and ``auth.json`` never leave this
host, the loop is not told its run id, and the board is opened only here. No timer thread: the loop's ``tick`` carries
the heartbeat.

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
import functools
import gzip
import io
import json
import logging
import os
import re
import select
import shlex
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

from hermes_cli._startup_fast import project_root_str

logger = logging.getLogger(__name__)
ROOT = Path(project_root_str())
HOST_GATE = "/opt/hermes-gate/hooks/gate_portable.py"
INFRA_EXIT = 126           # in kanban_db.KANBAN_INFRA_EXIT_CODES: requeue, no failure counted
FREE_LOSSES = 3            # connection losses per card before a loss exits 1 and the normal counter applies
EXIT_WAIT_SECONDS = 60     # the loop's own teardown after its receipt, then ssh is ended
COMMIT_ENV = "HERMES_KANBAN_LOOP_COMMIT"     # dispatcher to stub: the commit both ends run; internal, not a setting
STARTED, REFUSED, LOST = "loop_host_started", "loop_host_refused", "loop_host_lost"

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
    """Base URL ``task``'s worker will call, when its loop can log in there with what it is sent: the profile's config
    and ``.env``. The worker's own resolver answers from those two (so ``model.base_url`` counts), and the key it finds
    has to be a value of that ``.env``. None for a provider with any login in ``auth.json``, which the worker could pick
    and which is never sent, for OAuth, a key command or a cloud SDK, and for a provider that does not resolve: that
    loop runs here."""
    from agent.credential_pool import custom_provider_pool_key_candidates
    from agent.credential_pool.seeding import has_stored_login, without_pools
    from hermes_cli.auth_plugin_providers import registry_lookup
    from hermes_cli.config import load_config
    from hermes_cli.config_backend import ConfigBackendUnavailable
    from hermes_cli.config_providers import find_provider_entry
    from hermes_cli.kanban_db_dispatch import _worker_profile_scope
    from hermes_cli.kanban_provider_health import effective_provider, model_override
    from hermes_cli.kanban_tick_steps import tick_memo
    from hermes_cli.profiles import normalize_profile_name, resolve_profile_env
    from hermes_cli.runtime_provider import resolve_runtime_provider
    provider = (effective_provider(task) or "").strip().lower()
    if not provider:
        return None
    try:
        home = resolve_profile_env(normalize_profile_name(task.assignee))
        model = model_override(task)[0]

        def resolve() -> Optional[str]:
            with _worker_profile_scope(home):
                entry = find_provider_entry(load_config().get("providers"), provider)[1] or {}
                known = registry_lookup(provider)       # OpenRouter has no row there
                by_key = known.auth_type == "api_key" if known else bool(entry) or provider == "openrouter"
                if entry.get("key_cmd") or not by_key:
                    return None         # resolving it would run the command, or refresh an OAuth login
                with without_pools():
                    runtime = resolve_runtime_provider(requested=provider, target_model=model)
                key, url = runtime["api_key"], runtime["base_url"]
                pools = {provider, *(str(k).strip().lower() for k in custom_provider_pool_key_candidates(url, provider) if k)}
                if not key or key not in profile_env(Path(home)).values() or any(map(has_stored_login, pools)):
                    return None
            return url
        # Asked for every card on every host: once per route and dispatcher tick (t_64d384ee). An error is not kept.
        return tick_memo(("login_url", str(home), provider, model), resolve)
    except (Exception, ConfigBackendUnavailable) as exc:  # health: allow BLE001 -- a provider plugin can raise anything; it must not end the tick
        logger.info("%s: no login for %s to send to a pool host: %s", task.id, provider, exc)
        return None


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


def derive_config(cfg: dict) -> dict:
    """The loop's config: the profile's without cron, gateway and platform blocks, on the local terminal, behind the
    host's gate. That gate judges every call but the board's, whatever the profile's own hooks match: the Studio's
    gate judges the board calls here."""
    from gateway.config import Platform, platform_value
    platforms = {p.value for p in Platform} | Platform._bundled_plugin_platforms()[0]
    out = {k: v for k, v in cfg.items()
           if k not in ("cron", "gateway", "platforms", "hooks") and platform_value(k) not in platforms}
    out = _portable(out)
    if isinstance(out.get("platform_toolsets"), dict):
        out["platform_toolsets"] = {k: v for k, v in out["platform_toolsets"].items() if k == "cli"}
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


def _add_own_files(tar: tarfile.TarFile, home: Path, rel: str) -> None:
    """Add ``home/rel``, following links only inside it: a link that resolves anywhere else or nowhere, and any
    profile's ``auth.json`` under any name, is skipped and logged. Two links are followed out of the profile: its
    ``plugins`` directory (one for the whole fleet) and a ``SOUL.md`` that is another profile's ``SOUL.md``."""
    from hermes_constants import fleet_home_for
    top, _, rest = rel.partition("/")
    root = (home / top).resolve() / rest if rest else home.resolve() / rel
    fleet = fleet_home_for(home.resolve())
    soul = root.resolve()
    if rel == soul.name == "SOUL.md" and soul.parent.parent == fleet / "profiles" and soul.is_file():
        root = soul
    auth = [a for a in (home / "auth.json", fleet / "auth.json", *fleet.glob("profiles/*/auth.json")) if a.exists()]

    def own(info: tarfile.TarInfo) -> Optional[tarfile.TarInfo]:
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


def home_tar(home: Path) -> bytes:
    """The per-run home: derived config, soul, memory settings, and the provider and enabled plugins (the model lane is
    one of them). The profile's ``prompt-trim.off`` is not sent: the config that is sent says off instead."""
    import hermes_yaml as yaml
    from agent.prompt_trim import OFF_FILE
    from hermes_cli.config import read_user_config_raw
    cfg = read_user_config_raw(home / "config.yaml")
    sent = derive_config(cfg)
    if (home / OFF_FILE).exists():
        sent["agent"] = {**(sent.get("agent") or {}), "prompt_trim": {"enabled": False}}
    text = yaml.safe_dump(sent, sort_keys=False).encode()
    out = io.BytesIO()
    with _HomeTar.open(fileobj=out, mode="w:gz", dereference=True) as tar:
        _add_bytes(tar, "config.yaml", text)
        _add_memory(tar, home)
        plugins = (cfg.get("plugins") or {}).get("enabled") or []
        for rel in ("SOUL.md", ".no-bundled-skills", "plugins/model-providers", *(f"plugins/{p}" for p in plugins)):
            if ".." not in rel:
                _add_own_files(tar, home, rel)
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
            f'{{ echo "loop host: no linked environment for {commit[:12]}, or no gate" >&2; exit 96; }}; '
            f'HERMES_DISABLE_LAZY_INSTALLS=1 exec "$g/venv/bin/python" -P -c {shlex.quote(boot)} "$g/checkout"')


def ssh_argv(commit: str, task_id: str) -> list[str]:
    """The one connection. The host starts only the named commit's generation, with its environment and the gate;
    anything else exits before the loop says hello, which :func:`serve` reads as a refusal."""
    # The task assignment is spelled out: fleet-worker-shell picks the session's TMPDIR from it.
    return placed_ssh_argv(boot_remote(commit, before=f'export HERMES_KANBAN_TASK={shlex.quote(task_id)}; '))


# -- answering the loop -------------------------------------------------------------------------------------------

def _log(msg: str) -> None:
    print(f"[loop-stub] {msg}", flush=True)


def import_transcript(data: bytes) -> tuple[int, int, int]:
    """Import a per-run store into this profile's store: (sessions added, already present, in the sent store). A
    session already here is left as it is; one that could not be exported counts only in the last number. The file is
    checked and read whole before the first write. This is the store-to-store move, not the session-file import, which
    refuses a session over 5 MiB and drops its usage rows."""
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
        sent = _parents_first([p for p in map(source.export_session_for_move, ids) if p is not None])
    landed = [target.import_moved_session(p, profile_name=os.environ["HERMES_PROFILE"]) for p in sent]
    return landed.count("imported"), landed.count("present"), len(ids)


class Stub:
    def __init__(self, commit: str):
        from hermes_cli.config import load_config
        from agent.shell_hooks.runner import _make_callback
        from agent.shell_hooks.spec import _parse_hooks_block
        from tools import kanban_tools
        self.kt, self.commit = kanban_tools, commit
        self.task = os.environ["HERMES_KANBAN_TASK"]
        self.host = json.loads(os.environ.get("KANBAN_WORKER_PLACEMENT") or "{}").get("host")
        self.gates = [_make_callback(s) for s in _parse_hooks_block(load_config().get("hooks"))
                      if s.event == "pre_tool_call"]
        self.started = False
        self.code: Optional[int] = None
        self.code_removed = False

    def _event(self, kind: str, **payload: Any) -> None:
        from hermes_cli.kanban_worker_route import _append_run_event
        _append_run_event(kind, {"host": self.host, "commit": self.commit, **payload})

    def answer(self, msg: dict) -> Any:
        return getattr(self, "on_" + str(msg.get("op")))(msg)

    def on_hello(self, msg: dict) -> None:
        self.started = True
        self._event(STARTED, home=msg["home"], transcript=msg["transcript"])

    def on_tool(self, msg: dict) -> str:
        """The registry's own handler, behind the Studio's gate. Only the kanban toolset: the loop must not reach any
        other tool on this host."""
        from tools.registry import registry, tool_error
        name, args = str(msg["name"]), dict(msg["args"])
        entry = registry.get_entry(name)
        if entry is None or entry.toolset != "kanban":
            return tool_error(f"{name} is not a board tool")
        os.environ["HERMES_SESSION_ID"] = str(msg.get("session") or "")     # provenance on comments and handbacks
        for gate in self.gates:
            verdict = gate(tool_name=name, args=args, session_id=msg.get("session") or "") or {}
            if verdict.get("action") in ("block", "approve"):               # nobody is here to approve
                return tool_error(str(verdict.get("message") or f"{name} refused by the gate"))
            args.update(verdict.get("args") or {})
        try:
            return entry.handler(args, **({"task_id": msg["task_id"]} if msg.get("task_id") else {}))
        except Exception as exc:
            return tool_error(f"{name}: {type(exc).__name__}: {exc}")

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

    def on_transcript(self, msg: dict) -> bool:
        """Whether every session of the run's store is in the profile's store now. False never changes the run's exit."""
        try:
            added, present, total = import_transcript(gzip.decompress(base64.b64decode(msg["store"], validate=True)))
        except Exception as exc:
            _log(f"transcript refused, it stays on {self.host}: {type(exc).__name__}: {exc}")
            return False
        whole = added + present == total
        _log(f"transcript: {added} added, {present} present, of {total} sessions"
             + ("" if whole else f"; incomplete, it stays on {self.host}"))
        return whole

    def on_exit(self, msg: dict) -> None:
        from hermes_cli.kanban_loop_remote import CODE_REMOVED
        from hermes_cli.kanban_worker_exit import write_exit_status
        self.code = int(msg["code"])
        self.code_removed = msg.get("failure_reason") == CODE_REMOVED
        write_exit_status(self.code, msg.get("failure_reason"), exit_class=msg.get("exit_class"),
                          model_turn_completed=bool(msg.get("model_turn_completed")))

    def ended(self, rc: int) -> int:
        """Exit code for a connection that ended with no receipt from the loop."""
        from hermes_cli.kanban_db_dispatch import task_and_events
        task, events = task_and_events(self.task)
        if task is None or str(task.current_run_id) != os.environ.get("HERMES_KANBAN_RUN_ID"):
            return 0                                                       # handed back before the connection ended
        if not self.started and 0 <= rc != 255:
            _log(f"{self.host} refused the loop for {self.commit[:12]} (rc {rc}); the card's next run leaves this host out")
            self._event(REFUSED, rc=rc)
            return INFRA_EXIT
        losses = sum(e.kind == LOST for e in events)
        _log(f"connection to {self.host} ended (rc {rc}), loss {losses + 1} on this card")
        self._event(LOST, rc=rc)
        return INFRA_EXIT if losses < FREE_LOSSES else 1


def serve(proc: subprocess.Popen, start: dict, stub: Stub) -> int:
    """Send ``start``, answer requests until the pipe ends, and return this process's exit code."""
    to_loop, from_loop = proc.stdin, proc.stdout
    assert to_loop is not None and from_loop is not None, "the loop's connection is two pipes"

    def send(value: Any) -> None:
        to_loop.write(json.dumps(value).encode() + b"\n")
        to_loop.flush()

    try:
        send(start)
        # After the receipt the wait is bounded: a process the loop left behind can hold the channel open.
        while stub.code is None or select.select([from_loop], [], [], EXIT_WAIT_SECONDS)[0]:
            line = from_loop.readline()
            if not line:
                break
            send({"answer": stub.answer(json.loads(line))})
    except (BrokenPipeError, ConnectionResetError, json.JSONDecodeError) as exc:
        _log(f"connection broke: {type(exc).__name__}")
    try:
        to_loop.close()
    except OSError:
        pass
    try:
        rc = proc.wait(EXIT_WAIT_SECONDS if stub.code is None else 5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        rc = 255
    if stub.code_removed:       # after the loop's own last words: the crash line quotes the end of this log
        _log(f"code generation {stub.commit[:12]} was removed on {stub.host} under the loop, which then exited {stub.code}")
    return stub.ended(rc) if stub.code is None else stub.code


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
    from hermes_cli.env_loader import load_hermes_dotenv
    from hermes_cli.kanban_provider_health import _usage_registry_path
    from hermes_cli.model_registry import slot_view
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
    stub = Stub(commit)
    if not stub.kt.register_current_worker_from_env():
        return 0                        # the run was already reclaimed
    stub.on_tick({})                    # seeds the comment watermark: what is on the card now is in kanban_show
    _log(f"loop on {stub.host} at {commit[:12]}; environment names sent: {' '.join(sorted(env))}")
    masks = masks_for_loop(hermes_home_key(home))  # digests only: this adds no value to what is sent
    _log("credential digests sent: " + (str(sum(map(len, masks["sizes"].values()))) if masks else "none, masking is off"))
    registry = _usage_registry_path()   # the lane plugins mint ``claude-alr`` only where they can read it
    start = {"commit": commit, "task": stub.task, "argv": sys.argv[1:], "env": env, "secret_names": secret_names,
             "masks": masks, "profile": os.environ["HERMES_PROFILE"], "home": base64.b64encode(home_tar(home)).decode(),
             "slots": slot_view(),      # a file of the root, not the profile; a bare ``opus`` gets no cache markers
             "registry": registry.read_text(encoding="utf-8-sig") if registry.is_file() else ""}
    proc = subprocess.Popen(ssh_argv(commit, stub.task), stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    code = serve(proc, start, stub)
    if stub.code is None:
        from hermes_cli.kanban_worker_exit import write_exit_status
        write_exit_status(code)
    return code


if __name__ == "__main__":
    sys.exit(main())
