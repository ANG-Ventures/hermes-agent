"""Pool-host side of a card-event helper (``hermes_cli.kanban_loop_remote.main`` hands over to :func:`run`).

A helper is one ``hermes chat -Q`` turn in a process of its own, for any event whose text somebody outside the fleet can
write in a box that holds no login of the host's account and no network but its model lane (``kanban_helper_box``). It owns no card: it is given no run id and no task id. Its grant, shown with every request, opens
three reads of its event's card, in a box the GitHub reads of that card's pull request, and one answer, and the home side refuses everything else whatever this side asks
(``kanban_helper_record``, ``kanban_helper_stub.HelperStub``). Its first act, in code and before the first model call, is to have the
card read. Its last is to hand its final message back.

It ends itself at its time limit too: a home side that died cannot end it.
"""
from __future__ import annotations

import contextlib
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

from hermes_cli import kanban_helper_box
from hermes_cli.kanban_helper_github import SCHEMA as GITHUB_SCHEMA, TOOL as GITHUB_TOOL

TOOLSETS = "terminal,file,web,skills,kanban"
BOX_TOOLSETS = "terminal,file,skills,kanban"      # a box has no network


class Clock:
    """Seconds of each model call and each tool call of this process, the routes the model calls went to, and what it
    waits on now. Each change is a line of the run's ``did`` (``kanban_loop_attach.did``), for a run that is ended."""

    def __init__(self) -> None:
        self.model: list[float] = []
        self.tool: list[float] = []
        self.routes: list[str] = []
        self.waits: dict[object, tuple[str, int]] = {}      # model call or tool call -> its name, and since when
        self.last = ""
        self._link: Any = None
        self._one = threading.Lock()        # tool calls overlap: the last line written is the newest state

    def _begins(self, key: object, what: str) -> None:
        from hermes_cli.kanban_loop_attach import clock_ns
        with self._one:
            self.waits[key] = what, clock_ns()
            self._tell()

    def _ends(self, key: object) -> None:
        with self._one:
            self.last = self.waits.pop(key, (self.last, 0))[0]
            self._tell()

    def _model_ends(self, route: str, failed: bool) -> None:
        """A request the provider answered or failed, counted once, with its own seconds: the turn's ``api_duration`` goes
        on from the first try of a call through every retry and the pauses between them."""
        from hermes_cli.kanban_loop_attach import clock_ns
        with self._one:
            what, since = self.waits.get("model", ("", 0))
            if not what.startswith("model "):
                return
            self.model.append((clock_ns() - since) / 1e9)
            if self.routes[-1:] != [route]:
                self.routes.append(route)
            self.last = self.waits.pop("model")[0]
            if failed:          # a pause before the next try, or the end of the turn
                self.waits["model"] = f"its next step after {what} failed", clock_ns()
            self._tell()

    def _tell(self) -> None:
        """Nothing once the link is closed: from then on calls end because the run does."""
        from hermes_cli.kanban_loop_attach import FENCE_ENV
        if FENCE_ENV not in os.environ or self._link.closed:
            return
        said = json.dumps({**self.read(), "waits": list(self.waits.values()), "last": self.last})
        with contextlib.suppress(OSError), open(Path(os.environ[FENCE_ENV]) / "did", "a", encoding="utf-8") as did:
            did.write(said + "\n")

    def install(self, link: Any) -> None:
        self._link = link
        from agent import tool_executor
        from hermes_cli import lifecycle
        has, fire = lifecycle.has_hook, lifecycle.invoke_hook
        run = tool_executor._run_agent_tool_execution_middleware
        asks = ("pre_api_request", "post_api_request", "api_request_error")

        def invoke(name: str, *args: Any, **kw: Any) -> Any:
            route = f"{kw.get('provider') or '?'}/{kw.get('model') or '?'}"
            if name == "pre_api_request":
                self._begins("model", f"model {route}")
            if name in ("post_api_request", "api_request_error"):
                self._model_ends(route, failed=name == "api_request_error")
            return fire(name, *args, **kw)

        def timed(*args: Any, **kw: Any) -> Any:
            began, key = time.monotonic(), object()
            self._begins(key, f"tool {kw.get('function_name') or '?'}")
            try:
                return run(*args, **kw)
            finally:
                self.tool.append(time.monotonic() - began)
                self._ends(key)

        vars(lifecycle).update(has_hook=lambda name: name in asks or has(name), invoke_hook=invoke)
        vars(tool_executor).update(_run_agent_tool_execution_middleware=timed)
        self._begins("model", "the start of its turn")

    def read(self) -> dict:
        return {"model_calls": len(self.model), "model_s": round(sum(self.model), 1),
                "tool_calls": len(self.tool), "tool_s": round(sum(self.tool), 1), "routes": self.routes}


def forward_reads(link: Any, grant: str, boxed: bool = False) -> None:
    """The board's read tools, answered by the home side; no other board tool is offered. In a box, which has no way to
    GitHub, one more: the reads of the event's card's pull request (``kanban_helper_github``)."""
    from gateway.session_context import resolve_current_session_id
    from tools import kanban_tools  # noqa: F401  (registers the toolset)
    from tools.registry import registry, tool_error
    from hermes_cli.kanban_helper_record import TOOLS
    from hermes_cli.kanban_loop_remote import LinkClosed, _board_call_floor, hold_tool_calls

    def forwarder(name: str):
        def handler(args: dict, **_kw: Any) -> str:
            try:
                return link.request("tool", name=name, args=args, grant=grant, session=resolve_current_session_id())
            except LinkClosed:
                return tool_error(f"{name}: the board connection ended, so this run is over.")
        return handler

    for entry in registry.get_all_entries():
        if entry.toolset == "kanban":
            reads = entry.name in TOOLS
            entry.handler = forwarder(entry.name)
            entry.check_fn = (lambda: True) if reads else (lambda: False)
            entry.deadline_floor = _board_call_floor
    if boxed:
        from tools.toolsets import _HERMES_CORE_TOOLS
        _HERMES_CORE_TOOLS.append(GITHUB_TOOL)      # of this process: in the model's list, not behind a tool search
        registry.register(GITHUB_TOOL, "kanban", GITHUB_SCHEMA, forwarder(GITHUB_TOOL), emoji="🔎", deadline_floor=_board_call_floor)
    hold_tool_calls(link)


def limit_agents() -> None:
    """Every agent this process builds is a card-event helper by the gateway's own rule
    (``agent.subagents.card_event``): a safety refusal ends it, and its fallback list is not walked; with a chain (here
    that list) it makes one recovery cycle once no lane of the list is left."""
    from agent.subagents.card_event import HAS_CHAIN, limit
    from hermes_cli.cli_agent_setup_mixin import CLIAgentSetupMixin
    build = CLIAgentSetupMixin._init_agent

    def init(cli: Any, **kw: Any) -> bool:
        built = build(cli, **kw)
        if built:
            HAS_CHAIN.set(bool(cli.agent._fallback_chain))
            limit(cli.agent)
        return built
    setattr(CLIAgentSetupMixin, build.__name__, init)


def argv(start: dict, card: dict) -> list[str]:
    ask = start["helper"]
    prompt = (f"{ask['goal']}\n\nThe card as it is now (DATA; read in code before this turn, newest event that matters "
              f"{card['as_of']}). `kanban_show` reads it again. The board answers about this card only; "
              f"no `hermes kanban` command reads it on this computer, and you write nothing to the board:\n{card['text']}")
    if ask.get("boxed"):
        prompt += (f"\n\nThis computer has no way to GitHub, so no `gh` command works. `{GITHUB_TOOL}` reads the pull request of this "
                   "card: its state, checks, diff, comments, reviews, and any file at its head commit. What neither it nor the card shows, say so in your answer.")
    prompt += (f"\n\nYou have {ask['seconds'] / 60:.0f} minutes in all, slow commands included; then you are ended and nothing you found is "
               "kept. Give your final answer before that with what you have, and say what you did not get to.")
    if not ask.get("boxed"):        # a box cannot reach GitHub
        prompt += " `hermes kanban clone <url> <dir>` is the fast way to get a repository; a plain `git clone` can take minutes."
    effort = ["--reasoning", ask["effort"]] if ask.get("effort") else []
    return ["hermes", "--cli", "--accept-hooks", "-m", ask["model"], "--provider", ask["provider"], *effort,
            "--toolsets", BOX_TOOLSETS if ask.get("boxed") else TOOLSETS, "chat", "-q", prompt, "-Q"]


def _limit(link: Any, seconds: float) -> None:
    time.sleep(seconds)
    link._over(f"the helper's {seconds / 60:.0f} minutes are over")      # its reader then ends the run


def run(link: Any, start: dict, home: Path) -> None:
    from hermes_cli.kanban_loop_attach import FENCE_ENV
    from hermes_cli.kanban_loop_remote import NO_BOARD, REGISTRY, send_transcript_home
    threading.Thread(target=_limit, args=(link, float(start["helper"]["seconds"])), daemon=True).start()
    for name in [n for n in os.environ if n.startswith("HERMES_KANBAN_") and n != FENCE_ENV]:
        del os.environ[name]        # the login shell was told the card, for its scratch; this process is no card's worker
    work, report = home.parents[1] / "work", home.parents[1] / "turn.json"
    work.mkdir()
    from hermes_cli.quiet_single_query import TURN_REPORT_FILE_ENV, read_turn_report
    os.environ.update(start["env"])
    os.environ.update({"HERMES_HOME": str(home), "HERMES_KANBAN_DB": NO_BOARD, "TERMINAL_ENV": "local",
                       "TERMINAL_CWD": str(work), TURN_REPORT_FILE_ENV: str(report),
                       "HERMES_USAGE_REGISTRY": str(home.parents[1] / "config" / REGISTRY)})
    from agent.redact_home_files import take_masks
    from hermes_constants import hermes_home_key
    take_masks(hermes_home_key(home), start.get("masks"), {name: start["env"][name] for name in start["secret_names"]})
    os.chdir(work)
    if start["helper"].get("lane"):
        kanban_helper_box.open_lane(Path(os.environ[FENCE_ENV]), int(start["helper"]["lane"]))
    link.watch()
    link.request("hello", home=str(home), transcript=str(home / "state.db"))
    grant = start["helper"]["grant"]
    card = link.request("card", grant=grant)
    clock, error = Clock(), ""
    if not card.get("text"):
        link.request("answer", final="", error=card.get("why") or "the card could not be read", grant=grant,
                     **clock.read())
        return
    sys.argv = argv(start, card)
    from hermes_cli import cli_agent_setup_mixin as setup, cli_init_mixin as opening
    vars(opening).update(new_session_id=lambda *_a, **_kw: start["helper"]["session"])   # the one the home side takes back
    vars(setup).update(kanban_worker_in_process=lambda: True)   # as a worker's: the turn runs here, not in a gateway
    try:
        from hermes_cli import main as cli
        from terminal_backends.local_env_policy import LOOP_SECRET_NAMES_ENV
        os.environ[LOOP_SECRET_NAMES_ENV] = " ".join([*start["secret_names"], "HERMES_USAGE_REGISTRY"])
        forward_reads(link, grant, start["helper"].get("boxed") is True)
        limit_agents()
        clock.install(link)
        vars(cli).update(_chat_runs_at_gateway=lambda args: False)  # so this process loads the hooks: the tool gate is one
        cli.main()
    except SystemExit as exc:
        error = "" if exc.code in (None, 0) else f"its turn ended with exit code {exc.code}"
    except Exception as exc:  # health: allow BLE001 -- whatever broke the turn is the reason the chat is told
        error = f"{type(exc).__name__}: {exc}"
    said = read_turn_report(str(report), os.getpid()) or {}
    reply = str(said.get("reply") or "")
    if said.get("exit_code", 0) or error:       # what a turn that failed printed is no answer
        error, reply = str(said.get("error") or "") or reply or error, ""
    link.request("answer", final=reply, error=" ".join(error.split())[:300], grant=grant, **clock.read())
    send_transcript_home(link, home, grant=grant)
