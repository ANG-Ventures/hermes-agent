"""The pre-turn probe (``goals.pre_turn_probe``): one script run that answers "is there anything to do now?"
before the gateway starts a goal turn of its own, so a goal that only waits costs no model turn.

One rule. While the probe answers ``nothing``, the goal is parked and its next turn is the next entry of
``quiet_schedule_minutes`` (30, 30, 58, 58 by default), then every ``max_wait_minutes``. That turn starts
whatever the probe says; the probe is still asked, so that what it found is in the prompt. Work (a real event, an
answer of ``work`` with new items, a turn that changed something and said so) goes back to the first entry. ``unknown`` (a failed, slow or unreadable probe) is always the behaviour without a probe.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field, replace
from typing import Any, Literal, NamedTuple, Optional

from hermes_cli._subprocess_compat import bounded_probe_run, split_command_line
from hermes_cli.config_defaults import DEFAULT_CONFIG
from hermes_cli.goals.status_due import wait_again

# Under ``gateway.`` so each answer lands in gateway.log beside the goal wakes it decides.
logger = logging.getLogger("gateway.goal_probe")

Place = Literal["1", "2", "3", "recheck"]  # after a turn, an expired park, a quiet check-in, a parked goal
RECHECK: Place = "recheck"
_MAX_ITEMS = 20
_MAX_ITEM_CHARS = 200
_FOUND = "\n\nA check just found this to do:\n"
_FOUND_LINES = re.compile(re.escape(_FOUND) + r"- .*(?:\n- .*)*")
# An age in an item ("todo for 2.0 h", "no heartbeat for 80 min"), as a word of its own: never a part of a name.
_AGE = re.compile(r"(?<![^\s(])\d+(?:\.\d+)?\s?(?:s|sec|seconds?|m|min|minutes?|h|hours?|d|days?)(?![\w-])")
# What one goal may set for itself beside its schedule (``GoalState.quiet_schedule_minutes``); the command, its time
# limit and the session list stay with the config.
GOAL_SETTINGS = ("mode", "max_wait_minutes", "recheck_minutes")


@dataclass(frozen=True)
class ProbeAnswer:
    place: Place
    verdict: Literal["work", "nothing", "unknown"] = "unknown"
    items: tuple[str, ...] = ()
    out: tuple[str, ...] = ()

    def prompt_lines(self) -> str:
        """The found items, to append to the prompt of the turn they start ("" when there are none)."""
        if self.verdict != "work" or not self.items:
            return ""
        more = len(self.items) - _MAX_ITEMS
        lines = [f"- {item}" for item in self.items[:_MAX_ITEMS]] + ([f"- and {more} more"] if more > 0 else [])
        return _FOUND + "\n".join(lines)


@dataclass(frozen=True)
class ProbeMemory:
    """What a goal row remembers about its probe. Frozen: wake snapshots compare and restore it whole."""
    step: int = 0                  # timed turns started since work was last found (index into the schedule)
    parked: bool = False           # the current wait is the probe's own, not one the agent or the judge set
    timed: bool = False            # the turn now running is one ``max_turns`` bounds, see ``is_timed``
    seen: str = ""                 # digest of the last ``work`` items a turn was started or continued with
    settings: dict[str, Any] = field(default_factory=dict)  # this goal's own GOAL_SETTINGS

    @classmethod
    def from_dict(cls, data: Any) -> ProbeMemory:
        data = data if isinstance(data, dict) else {}
        settings = data.get("settings")
        return cls(step=int(data.get("step") or 0), parked=data.get("parked") is True,
                   timed=data.get("timed") is True, seen=str(data.get("seen") or ""),
                   settings=settings if isinstance(settings, dict) else {})


class WakeStart(NamedTuple):
    """A turn the gate lets start: text for its prompt, whether it is a turn of the quiet schedule, and
    whether it spends no check-in."""
    text: str = ""
    scheduled: bool = False
    free: bool = False


def _mode(value: Any) -> str:
    """YAML reads a bare ``on``/``off`` as a boolean. Anything unknown is off."""
    if isinstance(value, bool):
        return "on" if value else "off"
    value = str(value or "").strip().lower()
    return value if value in ("shadow", "on") else "off"


def _minutes(value: Any) -> float:
    """Seconds for a positive number of minutes, else 0."""
    try:
        seconds = 0.0 if isinstance(value, bool) else float(value) * 60
    except (TypeError, ValueError):
        return 0.0
    return seconds if 0 < seconds < float("inf") else 0.0


@dataclass(frozen=True)
class PreTurnProbe:
    mode: str
    command: str
    timeout_s: float
    max_wait_s: float
    recheck_s: float
    schedule_s: tuple[float, ...]
    repeats: bool = False  # the last entry of the schedule recurs, in place of ``max_wait_s``

    @classmethod
    def from_config(cls, block: Any, session_id: str) -> Optional[PreTurnProbe]:
        """The probe for this session, or None when it is off or the session is not listed."""
        block = block if isinstance(block, dict) else {}
        mode, sessions = _mode(block.get("mode")), block.get("sessions") or []
        if mode == "off" or (sessions and session_id not in ([sessions] if isinstance(sessions, str) else sessions)):
            return None
        defaults = DEFAULT_CONFIG["goals"]["pre_turn_probe"]
        timeout = _minutes(block.get("timeout_s")) / 60
        base = cls(mode=mode, command=str(block.get("command") or ""), timeout_s=timeout or defaults["timeout_s"],
                   max_wait_s=defaults["max_wait_minutes"] * 60, recheck_s=defaults["recheck_minutes"] * 60,
                   schedule_s=tuple(m * 60 for m in defaults["quiet_schedule_minutes"]))
        return base._with(block)

    def _with(self, block: dict[str, Any]) -> PreTurnProbe:
        schedule = block.get("quiet_schedule_minutes")
        return replace(
            self, max_wait_s=_minutes(block.get("max_wait_minutes")) or self.max_wait_s,
            recheck_s=_minutes(block.get("recheck_minutes")) or self.recheck_s,
            schedule_s=(tuple(s for s in map(_minutes, schedule) if s) if isinstance(schedule, (list, tuple))
                        else self.schedule_s))

    def for_goal(self, state: Any) -> Optional[PreTurnProbe]:
        """This probe with one goal's own settings and schedule on top. A goal cannot turn on what the config has off."""
        settings = state.probe.settings
        mode = _mode(settings["mode"]) if "mode" in settings else self.mode
        if mode == "off":
            return None
        probe = replace(self._with(settings), mode=mode)
        own = tuple(s for s in map(_minutes, state.quiet_schedule_minutes) if s)
        return replace(probe, schedule_s=own, repeats=state.quiet_schedule_repeats) if own else probe

    def wait_s(self, step: int) -> float:
        """How long a goal with nothing to do waits for its next turn."""
        if self.repeats:
            step = min(step, len(self.schedule_s) - 1)
        return min(self.schedule_s[step], self.max_wait_s) if step < len(self.schedule_s) else self.max_wait_s

    def ask(self, session_id: str, place: Place) -> ProbeAnswer:
        """Run the command (blocking: call it off the event loop) and log its answer in one line."""
        started = time.monotonic()
        try:
            answer = self._run(session_id, place)
        except Exception as exc:  # health: allow BLE001 -- any failure is the ``unknown`` answer
            logger.debug("goal probe %s could not run: %s", session_id, exc)
            answer = ProbeAnswer(place)
        logger.info("goal probe %s place=%s verdict=%s items=%d ms=%d acted=%s", session_id, place, answer.verdict,
                    len(answer.items), int((time.monotonic() - started) * 1000), "yes" if self.mode == "on" else "no")
        return answer

    def _run(self, session_id: str, place: Place) -> ProbeAnswer:
        from terminal_backends.local import build_subprocess_env

        argv = [os.path.expanduser(part) for part in split_command_line(self.command)]
        if not argv:
            return ProbeAnswer(place)
        # The child acts for the profile whose scope this call runs in, like the agent's own terminal.
        done = bounded_probe_run([*argv, session_id], timeout=self.timeout_s,
                                 env=build_subprocess_env(strip_launch_profile=True))
        lines = (done.stdout or "").strip().splitlines() if done is not None and done.returncode == 0 else []
        data = json.loads(lines[-1]) if lines else None
        if not isinstance(data, dict) or data.get("verdict") not in ("work", "nothing"):
            return ProbeAnswer(place)
        return ProbeAnswer(place, data["verdict"], _texts(data.get("items")), _texts(data.get("out")))


def _texts(values: Any) -> tuple[str, ...]:
    """Each entry as one bounded line."""
    if not isinstance(values, list):
        return ()
    texts = (v if isinstance(v, str) else json.dumps(v, ensure_ascii=False) for v in values)
    return tuple(t for t in (" ".join(text.split())[:_MAX_ITEM_CHARS] for text in texts) if t)


def checked_settings(settings: dict[str, Any]) -> dict[str, Any]:
    """One goal's settings, or ValueError naming the first bad one."""
    for name, value in settings.items():
        if name not in GOAL_SETTINGS:
            raise ValueError(f"unknown probe setting {name!r}: use one of {', '.join(GOAL_SETTINGS)}")
        if name == "mode":
            good = value in ("off", "shadow", "on")
        else:
            good = bool(_minutes(value))
        if not good:
            raise ValueError(f"bad value for {name}: {value!r}")
    return dict(settings)


def found_work(state: Any, answer: ProbeAnswer) -> bool:
    """Note a ``work`` answer on the goal. True when it is news: these items did not already get a turn. Only news
    goes back to the start of the schedule or wakes a parked goal, so an item the agent leaves alone cannot start
    a turn at every recheck. An age that grew is not news."""
    items = {_AGE.sub("<age>", item) for item in answer.items}
    digest = hashlib.sha256(json.dumps(sorted(items)).encode()).hexdigest()[:16]
    if digest == state.probe.seen:
        return False
    state.probe = replace(state.probe, step=0, seen=digest)
    return True


def found_lines(prompt: str) -> str:
    """The found items in an already written prompt, for the prompt that replaces it ("" when it has none)."""
    found = _FOUND_LINES.findall(prompt)
    return found[-1] if found else ""


def forget_work(state: Any) -> bool:
    """After an answer of ``nothing`` the handled items are news if they come back. True when the goal changed."""
    changed = bool(state.probe.seen)
    state.probe = replace(state.probe, seen="")
    return changed


def next_step(state: Any) -> None:
    state.probe = replace(state.probe, step=state.probe.step + 1)


def quiet_park(state: Any, now: float, until: float, reason: Optional[str]) -> None:
    """Wait for an event until ``until``, when a turn starts whatever the probe says."""
    state.clear_wait()
    state.waiting_until, state.waiting_since, state.waiting_reason = until, now, reason
    state.probe = replace(state.probe, parked=True)


def is_timed(wait: Optional[dict[str, Any]], answer: Optional[ProbeAnswer]) -> bool:
    """Whether the turn that takes ``wait`` off counts against ``max_turns`` even if it says nothing and parks the
    goal itself. Without an answer a wait the agent set is as without a probe."""
    return wait is not None and bool(
        wait["scheduled"] or (wait["waiting_until"] and answer is not None and answer.verdict != "unknown"))


def rest_again(state: Any, wait: dict[str, Any], now: float, probe: Optional[PreTurnProbe]) -> None:
    """After a silent turn: the wait its wake took off goes back, or the next entry of the quiet schedule for a
    scheduled turn (nothing when the probe no longer acts). A wait taken off ``early``, by a recheck, goes back as it
    was: same deadline, and still the probe's own if it was."""
    if wait.get("early"):
        wait_again(state, wait, wait["waiting_since"])
        state.probe = replace(state.probe, parked=bool(wait.get("scheduled")))
    elif not wait.get("scheduled"):
        wait_again(state, wait, now)
    elif probe is not None and probe.mode == "on":
        quiet_park(state, now, now + probe.wait_s(state.probe.step), wait["waiting_reason"] or "nothing new at the last check")


def ask_after_turn(state: Any, session_id: str, probe: PreTurnProbe) -> ProbeAnswer:
    """Ask before a continuation is queued, and park the goal when there is nothing to do."""
    answer = probe.ask(session_id, "1")
    if answer.verdict == "work":
        found_work(state, answer)
    elif answer.verdict == "nothing":
        forget_work(state)
        now = time.time()
        quiet_park(state, now, now + probe.wait_s(state.probe.step), nothing_reason(answer))
    return answer


def ends_wait(state: Any, probe: Optional[PreTurnProbe]) -> bool:
    """Whether the goal's wait is the probe's to look at and to end, also with the idle check-ins off: its own park,
    or while it acts any wait but one on the owner."""
    waits = state.waiting_until or state.waiting_on_pid is not None or state.waiting_on_session is not None
    return state.probe.parked or bool(
        waits and state.waiting_on_owner is None and probe is not None and probe.mode == "on")


def recheck_due(state: Any, now: float, probe: PreTurnProbe) -> bool:
    """A wait that still holds has lasted long enough to look again. The caller spaces the looks after the first."""
    holds = state.waiting_on_pid is not None or state.waiting_on_session is not None or now < state.waiting_until
    return probe.mode == "on" and holds and now - state.waiting_since >= probe.recheck_s


class Gate(NamedTuple):
    start: Optional[WakeStart]  # None: start no turn
    ask: bool = False           # the probe's answer is needed (``shadow`` starts the turn without it)


def gate_wake(
    state: Any, place: Place, since: float, now: float, probe: Optional[PreTurnProbe], answer: Optional[ProbeAnswer],
) -> Gate:
    """Whether a check-in or an expired park of a goal quiet since ``since`` starts its turn. Parks the goal when it
    does not and no answer is missing."""
    own = state.probe.parked
    if probe is not None and probe.mode == "on" and (answer is None or answer.place != place):
        return Gate(None, ask=True)
    if own or state.waiting_on_events:  # a maximum wait ran out: this turn starts whatever the probe says
        news = answer is not None and answer.verdict == "work" and found_work(state, answer)
        if answer is not None and answer.verdict == "nothing":
            forget_work(state)
        if own and not news:
            next_step(state)
        text = answer.prompt_lines() if answer is not None else ""
        return Gate(WakeStart(text, scheduled=own, free=own), ask=probe is not None and answer is None)
    if probe is None or answer is None:  # no probe, or ``shadow``
        return Gate(WakeStart(), ask=probe is not None)
    if answer.verdict == "unknown":
        return Gate(WakeStart())
    if answer.verdict == "work":
        return Gate(WakeStart(answer.prompt_lines(), free=found_work(state, answer)))
    forget_work(state)
    due = since + probe.wait_s(state.probe.step)
    if now >= due:
        next_step(state)
        return Gate(WakeStart(scheduled=True, free=True))
    quiet_park(state, now, due, state.waiting_reason or nothing_reason(answer))
    return Gate(None)


def nothing_reason(answer: ProbeAnswer) -> str:
    out = ", ".join(answer.out[:5]) + (f" and {len(answer.out) - 5} more" if len(answer.out) > 5 else "")
    return f"nothing to do until an event; out: {out}" if out else "nothing to do until an event"


def note_turn(state: Any, *, event: bool, changed: bool, now: float) -> bool:
    """A turn that said something ended. One that did work (``changed``), or that a real ``event`` started, starts the
    schedule over, also when it parked the goal itself. A message, a handback or a finished job is also what a probe's
    park waits for: it lifts the park, so the goal is judged again. True when the goal changed."""
    timed, state.probe = state.probe.timed, replace(state.probe, timed=False)
    lifts = event and state.probe.parked
    if not lifts and not (state.probe.step and (event or changed)):
        return timed
    if lifts:
        state.clear_wait()
        # A read-only turn leaves last_turn_at alone: without this its check-in could already be due.
        state.last_idle_wake_at = now
    state.probe = replace(state.probe, step=0)
    return True
