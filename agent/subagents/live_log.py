"""Live, tail-able transcripts for delegated subagents.

One append-only log per child under ``<hermes_home>/cache/delegation/live/
<delegation_id>/task-<n>.log``, pre-created with a header at dispatch (so
``tail -f`` attaches immediately). Per-session Docker keeps these paths on the host;
other remote terminal backends may mount ``cache/delegation`` read-only, so
every line written here must be credential-redacted. Never raises into the
agent loop; append mode per write (close() is the flush); 7-day retention.
"""

from __future__ import annotations

import json
import logging
import shutil
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional

from agent.subagents import results_folder
from agent.subagents.redaction import mask_numeric_fields, redact_summary, stored_error, with_stored_errors
from utils import atomic_json_write, atomic_write_text

logger = logging.getLogger(__name__)

LIVE_RETENTION_DAYS = 7
_PRUNE_EVERY_S = 3600.0  # a sweep stats every folder: 18,810 of them took a busy gateway 12 s per start (t_a915cd39)
_last_prune: dict[Path, float] = {}  # root -> time.monotonic() of this process's last sweep
_last_prune_lock = threading.Lock()

# Per-line truncation budgets (chars): the .log is a compact operational view;
# the child's SessionDB transcript and summary spill files carry full text.
_ASSISTANT_MAX = 600
_THINKING_MAX = 300
_ARGS_MAX = 220
_RESULT_MAX = 400
_KICKOFF_MAX = 500
# Stream deltas are buffered and flushed as one assistant line when another
# event type arrives (or on completion); capped so a huge reply can't hold memory.
_STREAM_BUFFER_FLUSH_CHARS = 4000
_TIME_FMT = "%Y-%m-%d %H:%M:%S"


def show_transcript_paths() -> bool:
    """Keep host logs for recovery even when the parent's terminal cannot read them."""
    from terminal_backends.terminal_scope import TerminalPolicyUnavailable  # health: allow PLC0415 -- avoid loading terminal backends for host log maintenance
    from terminal_backends.credential_files import to_agent_visible_cache_path  # health: allow PLC0415 -- avoid loading terminal backends for host log maintenance

    try:
        return to_agent_visible_cache_path(str(live_transcript_root())) is not None
    except TerminalPolicyUnavailable:
        return False


def live_transcript_root(home: Optional[Path] = None) -> Path:
    """Root directory for live transcripts (profile-safe, never ~/.hermes).

    Pass ``home`` when the caller holds stable parent-owned profile state
    (e.g. the parent agent's SessionDB path). Ambient ``get_hermes_home()``
    consults a ContextVar that raw ``threading.Thread`` boundaries drop, so
    in a multi-profile process an ambient resolve can land transcripts under
    whatever profile the process-wide ``HERMES_HOME`` names at that moment
    (#91996).
    """
    from hermes_constants import get_hermes_dir
    return get_hermes_dir("cache/delegation", "delegation_cache", home=home) / "live"


@contextmanager
def _best_effort(what: str):
    """Swallow and debug-log any failure: nothing here may reach the agent loop."""
    try:
        yield
    except Exception as exc:
        logger.debug("Live transcript %s failed: %s", what, exc)


def _one_line(text: Any, limit: int) -> str:
    """Collapse to a single line and truncate with an elided-chars note."""
    s = " ".join(str(text or "").split())
    if len(s) > limit:
        s = s[:limit] + f" …(+{len(s) - limit} chars)"
    return s


def _redact(text: str) -> str:
    """Mask credentials (``force=True``: safety boundary, even when the global
    toggle is off); if the redactor is unavailable, withhold rather than leak."""
    if not text:
        return text
    try:
        from agent.redact import redact_sensitive_text
        return redact_sensitive_text(text, force=True) or ""
    except Exception:  # pragma: no cover - core module; never leak on failure
        return "[line withheld: redaction unavailable]"


def _joined(*parts: str) -> str:
    return " ".join(filter(None, parts))


class LiveTranscriptWriter:
    """Append-only event log for ONE subagent task. Best-effort: the first write
    failure flips ``_ok`` off and later calls become debug-logged no-ops."""

    def __init__(self, delegation_id: str, task_index: int, goal: str,
                 context: Optional[str] = None, root: Optional[Path] = None, adopt: bool = False):
        self.delegation_id = delegation_id
        self.task_index = task_index
        self._ok = False
        self._lock = threading.Lock()
        self._stream_buf: list[str] = []
        self._stream_len = 0
        self.path: Optional[Path] = None
        with _best_effort(f"init ({delegation_id} task {task_index})"):
            goal_line = _one_line(goal, _KICKOFF_MAX)
            d = (root if root is not None else live_transcript_root()) / delegation_id
            d.mkdir(parents=True, exist_ok=True)
            path = d / f"task-{task_index}.log"
            if adopt and path.exists():
                self.path, self._ok = path, True
                self.event("start", "the unit's own process took over this transcript")
                return
            path.write_text(
                "=== Hermes subagent live transcript ===\n"
                f"delegation: {delegation_id}   task: {task_index}\n"
                f"goal: {_redact(goal_line)}\n"  # header bypasses event(), so redact here too
                f"started: {time.strftime(_TIME_FMT)}\n"
                f"(append-only; streams while the subagent runs{' — tail -f me' if show_transcript_paths() else ''})\n"
                + "=" * 40 + "\n", encoding="utf-8")
            self.path, self._ok = path, True
            self.event("user", "kickoff: " + goal_line
                       + (f" | context: {_one_line(context, _KICKOFF_MAX)}" if context else ""))

    def event(self, role: str, text: str) -> None:
        """Append one ``HH:MM:SS role | text`` line. Single choke point: every typed
        helper funnels through here so one redaction covers everything."""
        if not self._ok or self.path is None:
            return
        line = f"{time.strftime('%H:%M:%S')} {role:<9}| {_redact(text)}\n"
        try:
            with self._lock, open(self.path, "a", encoding="utf-8") as fh:
                fh.write(line)
        except Exception as exc:
            self._ok = False
            logger.debug("Live transcript write failed (%s): %s", self.path, exc)

    def _line(self, role: str, text: str, limit: int) -> None:
        if t := _one_line(text, limit):
            self.event(role, t)

    def assistant_text(self, text: str) -> None:
        self._line("assistant", text, _ASSISTANT_MAX)

    def thinking(self, text: str) -> None:
        self._line("think", text, _THINKING_MAX)

    def tool_start(self, name: str, args_preview: Any = None) -> None:
        self.flush_stream()
        self.event("tool", f"-> {name or '?'}({_one_line(args_preview, _ARGS_MAX)})")

    def tool_result(self, name: str, result: Any = None,
                    duration: Any = None, is_error: bool = False) -> None:
        status = "ERROR" if is_error else "ok"
        try:
            dur = "" if duration is None else f" {float(duration):.1f}s"
        except (TypeError, ValueError):
            dur = ""
        self.event("result", f"{name or '?'} {status}{dur}: {_one_line(result, _RESULT_MAX)}")

    def marker(self, text: str) -> None:
        """Lifecycle marker: start / final / error / interrupt / budget."""
        self.flush_stream()
        self.event("final", _one_line(text, _ASSISTANT_MAX))

    def add_stream_delta(self, delta: str) -> None:
        """Buffer streamed assistant reply text; flushed as one line."""
        if not delta or not self._ok:
            return
        self._stream_buf.append(delta)
        self._stream_len += len(delta)
        if self._stream_len >= _STREAM_BUFFER_FLUSH_CHARS:
            self.flush_stream()

    def flush_stream(self) -> None:
        if self._stream_buf:
            text, self._stream_buf, self._stream_len = "".join(self._stream_buf), [], 0
            self.assistant_text(text)

    def _on_complete(self, tool_name, preview, args, kwargs):
        dur = kwargs.get("duration_seconds")
        # The error, when the child left no summary.
        summary = stored_error(kwargs.get("summary") or preview)
        self.marker(_joined(
            f"status={kwargs.get('status', '?')}",
            f"duration={dur}s" if dur is not None else "",
            f"summary: {_one_line(summary, _RESULT_MAX)}" if summary else ""))

    # Event demux (the tool_progress_callback surface): handler(self, tool_name, preview, args, kwargs).
    _OBSERVERS = {
        "tool.started": lambda s, n, p, a, kw: s.tool_start(str(n or ""), p if p else a),
        "tool.completed": lambda s, n, p, a, kw: s.tool_result(
            str(n or ""), result=kw.get("result"), duration=kw.get("duration"),
            is_error=bool(kw.get("is_error"))),
        # Fired as cb("_thinking", <text>) — text rides in the tool_name slot.
        "_thinking": lambda s, n, p, a, kw: s.thinking(str(n or p or "")),
        # cb("reasoning.available", "_thinking", <text>, None)
        "reasoning.available": lambda s, n, p, a, kw: s.thinking(str(p or "")),
        "subagent.text": lambda s, n, p, a, kw: s.add_stream_delta(str(p or "")),
        "subagent.start": lambda s, n, p, a, kw: s.event("start", _one_line(p, _KICKOFF_MAX)),
        "subagent.complete": _on_complete}

    def observe(self, event_type: Any, tool_name: Any = None, preview: Any = None,
                args: Any = None, **kwargs: Any) -> None:
        """Map a child tool_progress_callback event onto transcript lines.
        Unknown events are ignored. Never raises (event() swallows I/O)."""
        handler = self._OBSERVERS.get(str(event_type or ""))
        if handler is not None:
            handler(self, tool_name, preview, args, kwargs)

    def finalize(self, entry: dict[str, Any]) -> None:
        """Terminal marker with exit-reason detail subagent.complete lacks."""
        exit_reason = entry.get("exit_reason")
        self.marker(_joined(
            f"end status={entry.get('status', '?')}",
            f"exit_reason={exit_reason}" if exit_reason else "",
            "(iteration budget exhausted)" if exit_reason == "max_iterations" else "",
            f"error: {_one_line(stored_error(entry['error']), _RESULT_MAX)}" if entry.get("error") else ""))


def wrap_progress_callback(inner_cb, writer: LiveTranscriptWriter):
    """Wrap a child's tool_progress_callback (may be None) so events also land in
    the log; writer failures never propagate. Preserves the ``_flush`` contract."""

    def _cb(event_type, tool_name=None, preview=None, args=None, **kwargs):
        with _best_effort("observe"):
            writer.observe(event_type, tool_name, preview, args, **kwargs)
        if inner_cb is not None:
            inner_cb(event_type, tool_name, preview, args, **kwargs)

    def _flush():
        with _best_effort("flush"):
            writer.flush_stream()
        if callable(getattr(inner_cb, "_flush", None)):
            inner_cb._flush()

    _cb._flush = _flush
    return _cb


def create_live_transcripts(
    task_list: list[dict[str, Any]], context: Optional[str] = None,
    delegation_id: Optional[str] = None, model: Optional[str] = None,
    provider: Optional[str] = None, model_requested: Optional[str] = None,
    home: Optional[Path] = None, adopt: bool = False,
) -> tuple[Optional[str], list[Optional[LiveTranscriptWriter]], list[str]]:
    """One pre-headered writer per task + a manifest.json; prunes stale dirs once an hour.
    Returns ``(delegation_id, writers, paths)``; on any top-level failure
    ``(None, [None]*n, [])`` so delegation proceeds untouched.

    ``home`` pins every transcript and the manifest to one explicit profile
    home instead of an ambient resolve that raw thread boundaries can strip
    of its ContextVar override (#91996). Retention pruning runs against the
    same resolved root, so pinned homes clean their own stale dirs.

    ``adopt``: ``delegation_id`` is this unit's own, given to it by the dispatch that made its folder. The unit
    appends to the logs there and settles that manifest. Without it an existing folder belongs to another call.
    """
    n = len(task_list)
    _prune_hourly(LIVE_RETENTION_DAYS, live_transcript_root(home))  # best-effort; never raises
    _prune_hourly(results_folder.KEEP_DAYS, results_folder.root(home))
    with _best_effort("creation"):
        # Same id shape as async_delegation's so the dir name matches the handle.
        deleg_id = delegation_id or f"deleg_{uuid.uuid4().hex[:8]}"
        root = live_transcript_root(home)
        try:
            (root / deleg_id).mkdir(parents=True, exist_ok=adopt)
        except FileExistsError:
            # The ID stays for the admission check; the files stay with the call that created them.
            return deleg_id, [None] * n, []
        made = [LiveTranscriptWriter(deleg_id, i, str(t.get("goal", "")),
                                     context=t.get("context") or context, root=root, adopt=adopt)
                for i, t in enumerate(task_list)]
        writers: list[Optional[LiveTranscriptWriter]] = [w if w.path is not None else None for w in made]
        paths: list[str] = [str(w.path) for w in made if w.path is not None]
        if not paths:
            return None, [None] * n, []
        _write_manifest(deleg_id, task_list, paths, model=model, provider=provider,
                        model_requested=model_requested, home=home)
        return deleg_id, writers, paths
    return None, [None] * n, []


def _manifest_path(delegation_id: str, home: Optional[Path] = None) -> Path:
    return live_transcript_root(home) / delegation_id / "manifest.json"


@contextmanager
def _locked_manifest(delegation_id: str, home: Optional[Path]):
    """Its path, locked from the read to the write: a unit and the parent that settles it are separate processes."""
    from tools.skill_usage import skill_file_lock  # health: allow PLC0415 -- the skills catalog, needed only at a write

    mp = _manifest_path(delegation_id, home)
    if not mp.exists():  # the lock would create its folder
        raise FileNotFoundError(mp)
    with skill_file_lock(mp.with_suffix(".lock")):
        yield mp


def _write_manifest(delegation_id: str, task_list: list[dict[str, Any]],
                    paths: list[str], model: Optional[str] = None,
                    provider: Optional[str] = None, model_requested: Optional[str] = None,
                    home: Optional[Path] = None) -> None:
    with _best_effort("manifest write"):
        mp = _manifest_path(delegation_id, home)
        if model_requested is None and mp.exists():
            # A detached/recovered child re-writes the manifest its dispatch made; keep the retired id it recorded.
            with _best_effort("manifest read"):
                model_requested = json.loads(mp.read_text(encoding="utf-8-sig")).get("model_requested")
        atomic_json_write(mp, {
            "delegation_id": delegation_id, "started": time.strftime(_TIME_FMT),
            "task_count": len(task_list), "model": model, "provider": provider,
            **({"model_requested": model_requested} if model_requested else {}),
            "tasks": [{
                "index": i,
                # Same mounted dir as the .log files, so the goal needs the same redaction.
                "goal": _redact(str(t.get("goal", ""))[:500]),
                "log": paths[i] if i < len(paths) else None,
                "status": "running"} for i, t in enumerate(task_list)]})


def _write_result(directory: Path, entry: dict[str, Any], answer: Optional[str], keep: bool) -> str:
    """The finished task's answer in full, readable before its completion message is delivered; returns the path.
    ``keep``: a file that is already there stays."""
    path = directory / f"task-{entry['task_index']}.result.md"
    if keep and path.exists():
        return str(path)
    head = [f"{key}: {entry[key]}" for key in ("status", "exit_reason", "error") if entry.get(key) is not None]
    if entry.get("schema_valid") is False:  # a pass is not repeated: it was given to the parent's copy, not this one
        head.append("schema_valid: False")
    if answer is None:  # never went through the parent's budget: the entry holds the whole text
        answer = redact_summary(entry.get("summary"), "schema_valid" in entry, True)
    # Redacted like the .log files, which share this mounted dir. ``answer`` is redacted already, and a second pass
    # over the whole text can break a structured answer. Masking its numeric credentials cannot.
    # Atomic: a file that exists is a whole answer, also when its writer was killed. An existing one keeps its mode,
    # which the mounted reader needs.
    atomic_write_text(path, "\n".join([_redact("\n".join([*head, *results_folder.lines(entry)])), "",
                                       mask_numeric_fields(str(answer or "(no summary)")), ""]), preserve_mode=True)
    return str(path)


def update_manifest_statuses(delegation_id: Optional[str],
                             results: list[dict[str, Any]],
                             home: Optional[Path] = None, *, completed: bool = True,
                             answers: Optional[dict[int, str]] = None, keep_results: bool = False) -> None:
    """Best-effort per-task status update once the batch has aggregated (``completed=False``: tasks settled
    before the batch ran, e.g. ones their backend refused, while the rest still run). A task that ended also gets
    its result file, named by the manifest's ``result``. ``answers``: whole answers by task index, for entries whose
    summary was cut to the parent's budget. ``keep_results``: a result file that is already there is not replaced."""
    if not delegation_id:
        return
    with _best_effort("manifest update"), _locked_manifest(delegation_id, home) as mp:
        manifest = json.loads(mp.read_text(encoding="utf-8-sig"))
        by_index = {r.get("task_index"): with_stored_errors(r) for r in results if isinstance(r, dict)}
        for task in manifest.get("tasks", []):
            r = by_index.get(task.get("index"))
            if r is not None:
                task["status"] = r.get("status", task.get("status"))
                if task["status"] != "timed_out_running":  # that child still works; its late completion settles it
                    with _best_effort("result write"):  # the status is written with or without it
                        task["result"] = _write_result(mp.parent, r, (answers or {}).get(task["index"]), keep_results)
                task.pop("error", None)  # a stopped unit that still finished replaces the stop with its own outcome
                if r.get("error"):
                    task["error"] = _one_line(_redact(str(r["error"])), _KICKOFF_MAX)
                if r.get("exit_reason"):
                    task["exit_reason"] = r["exit_reason"]
                if r.get("model"):
                    task["model"] = r["model"]
        # The dispatch-time model is only the delegation.model override (None when children inherit the parent's).
        if not manifest.get("model"):
            manifest["model"] = next((t["model"] for t in manifest.get("tasks", []) if t.get("model")), None)
        if completed:
            manifest["completed"] = time.strftime(_TIME_FMT)
        atomic_json_write(mp, manifest)


def settle_unfinished(delegation_id: str, status: Any, error: Any, home: Optional[Path], *,
                      results: Any = None, summary: Any = None) -> None:
    """A background unit's registry record ended: tasks its manifest still has at ``running`` end with it.

    A unit that finishes normally wrote its own manifest, so this finds nothing to do. One that crashed, was killed
    or failed before its children ran did not. ``results``: per-task outcomes the record does have."""
    # Locked over the update below too: a unit that finishes meanwhile writes after it, and its own outcome stays.
    with _best_effort("manifest settle"), _locked_manifest(delegation_id, home) as mp:
        known = {r.get("task_index"): r for r in results or [] if isinstance(r, dict) and r.get("status")}
        rest = {"status": "failed" if status == "error" else str(status), "error": error, "summary": summary}
        entries = [known.get(t["index"]) or {**rest, "task_index": t["index"]}
                   for t in json.loads(mp.read_text(encoding="utf-8-sig"))["tasks"] if t["status"] == "running"]
        if entries:
            # A unit killed after it wrote an answer and before the manifest named it leaves both: the answer stays.
            update_manifest_statuses(delegation_id, entries, home=home, keep_results=True)


def _prune_hourly(max_age_days: int, root: Path) -> None:
    """:func:`prune_stale_live_dirs`, at most once an hour per root in this process."""
    now = time.monotonic()
    with _last_prune_lock:  # claimed before the sweep: starts that arrive together do not all sweep
        last = _last_prune.get(root)
        if last is not None and now - last < _PRUNE_EVERY_S:
            return
        _last_prune[root] = now
    prune_stale_live_dirs(max_age_days, root=root)


def prune_stale_live_dirs(max_age_days: int = LIVE_RETENTION_DAYS, root: Optional[Path] = None) -> int:
    """Remove live/<delegation_id> dirs older than the retention window. Best-effort.

    ``root`` defaults to the ambient resolve; callers that pin transcripts to an
    explicit home pass the same root so the prune sweeps where the writes actually
    land (stale dirs under other profiles' roots stay those profiles' business).
    """
    removed = 0
    with _best_effort("pruning"):
        root_dir = root if root is not None else live_transcript_root()
        if not root_dir.is_dir():
            return 0
        cutoff = time.time() - max_age_days * 86400
        for child in root_dir.iterdir():
            try:
                if child.is_dir() and child.stat().st_mtime < cutoff:
                    shutil.rmtree(child, ignore_errors=True)
                    removed += 1
            except OSError:
                continue
    return removed
