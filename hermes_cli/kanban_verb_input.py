"""ONE input convention for the kanban lifecycle verbs (Operator-Surface S2, t_cd1bcea4).

Text:        ``--body TEXT`` / ``--body-file PATH`` ('-' = stdin) on every verb that takes prose.
Structured:  ``--json JSON|@PATH|-`` on every verb that takes a JSON object (complete /
             request-review metadata, request-changes coverage). ``@PATH`` and ``-`` keep the
             shell away from the payload.
Refusals:    ``--why`` prints what would refuse this call and the command that clears it, then
             exits 0 without acting. Every input refusal prints the verb's FULL schema and an
             example (:func:`schema_text`), never one field.
Coverage:    ``request-changes --finding TEXT`` (repeatable) + ``--lens NAME=STATE`` BUILD the
             review_coverage JSON (findings = count, items, review_minutes from the review run's
             clock, head_sha and pr (owner/repo#N) from the card's routed PR, batch_id).
             hermes-home's review_of_record.other_pr reads pr to scope send-backs to their PR.
             The JSON is an output; explicit --json keys override computed defaults.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Optional

from hermes_cli import kanban_review_schema as rs

# verb -> (required fields, optional fields, example). The field names are the ones the
# refusal must name (tests drive every verb with empty/partial input against this table).
VERB_SCHEMAS: dict = {
    "create": (("title",), ("--body|--body-file", "--assignee", "--parent"),
               'hermes kanban create "<title>" --assignee <profile> --body-file - <<\'EOF\' ... EOF'),
    "comment": (("task_id", "body"), ("--author",),
                'hermes kanban comment <task_id> --body "<text>"   (or --body-file PATH|-)'),
    "complete": (("task_id", "summary"), ("--json <metadata object>", "--survivor-pr", "--superseded-by",
                                          "--result"),
                 'hermes kanban complete <task_id> --body "<what was done + evidence>" '
                 '--json \'{"pr_url": "https://github.com/o/r/pull/N"}\''),
    "block": (("task_id",), ("reason (--body|--body-file|positional)", "--kind", "--until"),
              'hermes kanban block <task_id> --body "<the one decision you need>" --kind needs_input'),
    "request-review": (("task_id",), ("summary (--body|--body-file|--summary)", "--json <metadata object>",
                                      "--reviewer"),
                       'hermes kanban request-review <task_id> --body "<what changed, how verified>"'),
    "request-changes": (("task_id", "reason", "coverage") + ("lenses",) + rs.REQUIRED_COVERAGE_FIELDS,
                        ("--operator \"<who: why>\" (waives coverage)",),
                        'hermes kanban request-changes <task_id> --body "<what to change>" '
                        '--finding "<finding 1>" --finding "<finding 2>" --lens all=done'),
}


def schema_text(verb: str) -> str:
    """The verb's whole contract in one block: required, optional, example (+ coverage schema)."""
    required, optional, example = VERB_SCHEMAS[verb]
    text = (f"kanban {verb} input: required {', '.join(required)}; optional {', '.join(optional)}.\n"
            f"  example: {example}")
    if verb == "request-changes":
        text += "\n  " + rs.coverage_schema_text()
    return text


def refuse(verb: str, message: str, rc: int = 2) -> int:
    print(f"kanban {verb}: {message}\n{schema_text(verb)}", file=sys.stderr)
    return rc


STDIN_TOKENS = ("-", "@-")       # the values resolve_json reads stdin for
REASON_MISSING = "reason: missing (positional text, --body or --body-file)"


def _read(path: str) -> str:
    if path == "-":
        return sys.stdin.read()
    return Path(path).expanduser().read_text(encoding="utf-8-sig")


# ------------------------------------------------------------------ inline prose with shell shapes
# hermes-home card t_b67cbb31 (ruling no-prose-exceptions-in-shell-scanners). The fleet's terminal guard hooks
# scan the COMMAND TEXT, and a shell-text scanner cannot carry a prose allowlist: `-> .` inside a comment body
# reads as a redirect into the live tree. So prose with shell shapes does not travel inline. It goes through
# --body-file PATH, which no hook scans. Only a command an agent typed into a shell is refused here (the shape
# the hooks read); a program that passes argv directly never meets a hook and is unaffected.
SHELL_SHAPES = ("->", ">", "|", "$(", "`")
INLINE_PROSE_VERBS = ("comment", "create", "request-changes")


def shell_shapes_in(text: str) -> list:
    """The SHELL_SHAPES `text` contains, in table order."""
    return [s for s in SHELL_SHAPES if s in text]


# The terminal tool runs each command as `bash -c '<wrapper>'`, and the wrapper exports this marker before it
# `eval`s the command text (tools/environments/base_session_env._wrap_command_script). A hermes typed straight
# into that command has the wrapper shell as its parent; one called from a script the command ran does not.
_AGENT_WRAPPER_MARKS = ('HERMES_AGENT="${HERMES_AGENT:-true}"', "eval '")


def _parent_args() -> str:
    ppid = os.getppid()
    try:
        with open(f"/proc/{ppid}/cmdline", "rb") as fh:
            return fh.read().replace(b"\0", b" ").decode("utf-8", "replace")
    except OSError:
        pass
    return subprocess.run(["ps", "-ww", "-o", "args=", "-p", str(ppid)], capture_output=True,
                          text=True, encoding="utf-8", errors="replace", timeout=5).stdout


def _typed_in_agent_shell() -> bool:
    """True when this process is a command an agent typed into its terminal tool (the parent is the tool's
    wrapper shell). Any error answers False: this is a nudge toward --body-file, never a security boundary
    (the hooks are)."""
    if str(os.environ.get("HERMES_AGENT", "")).strip().lower() not in ("1", "true", "yes"):
        return False
    try:
        args = _parent_args()
    except (OSError, subprocess.SubprocessError):
        return False
    return all(m in args for m in _AGENT_WRAPPER_MARKS)


def inline_prose_refusal(verb: str, source: str, text: Optional[str]) -> Optional[str]:
    """The refusal message for inline prose with shell shapes typed in an agent shell, else None."""
    if verb not in INLINE_PROSE_VERBS or source == "--body-file" or not text:
        return None
    found = shell_shapes_in(text)
    if not found or not _typed_in_agent_shell():
        return None
    return (f"prose with shell shapes: use --body-file ({source} contains "
            + ", ".join(f"`{s}`" for s in found)
            + "; the terminal guard hooks read those as shell. Write the text to a file and pass "
              "--body-file PATH)")


def resolve_text(args, verb: str, *, words_attr: Optional[str] = None,
                 alias_attr: Optional[str] = None) -> tuple[Optional[str], Optional[str]]:
    """``(text, error)`` from ``--body`` / ``--body-file`` / positional words / a legacy alias flag.

    Exactly one source may be given; none is ``(None, None)`` (the caller decides if text is
    required). ``alias_attr`` is the verb's historic flag (``--summary``) kept for compat.
    """
    sources = []
    body = getattr(args, "body", None)
    if body is not None:
        sources.append(("--body", body))
    body_file = getattr(args, "body_file", None)
    if body_file is not None:
        try:
            sources.append(("--body-file", _read(body_file)))
        except OSError as exc:
            return None, f"--body-file: {exc}"
    words = getattr(args, words_attr, None) if words_attr else None
    if words:
        sources.append(("positional text", " ".join(words)))
    alias = getattr(args, alias_attr, None) if alias_attr else None
    if alias is not None:
        sources.append((f"--{alias_attr.replace('_', '-')}", alias))
    if len(sources) > 1:
        return None, ("text given twice (" + " and ".join(name for name, _ in sources)
                      + "); pass it ONE way, not both")
    if not sources:
        return None, None
    refusal = inline_prose_refusal(verb, sources[0][0], sources[0][1])
    if refusal:
        return None, refusal
    return sources[0][1].strip(), None


def resolve_json(value: Optional[str], flag: str = "--json") -> tuple[Optional[dict], Optional[str]]:
    """``(object, error)`` from inline JSON, ``@PATH`` or ``-`` (stdin)."""
    if value is None:
        return None, None
    raw = value
    try:
        if value == "-":
            raw = sys.stdin.read()
        elif value.startswith("@"):
            raw = _read(value[1:])
    except OSError as exc:
        return None, f"{flag} {value}: {exc}"
    try:
        obj = json.loads(raw)
    except ValueError as exc:
        pos = getattr(exc, "pos", None)
        near = f" near {raw[max(0, pos - 30):pos + 10]!r}" if isinstance(pos, int) else ""
        return None, (f"{flag} is not valid JSON ({getattr(exc, 'msg', exc)}{near}); "
                      f"pass {flag} @FILE or {flag} - so the shell never rewrites it")
    if not isinstance(obj, dict):
        return None, f"{flag} must be a JSON object, got {type(obj).__name__}"
    return obj, None


def changes_stdin_refusal(args, *, in_slash: bool = False) -> Optional[str]:
    """Why this ``request-changes`` is refused whatever its stdin holds, or None. Asked before stdin is read: a
    caller that leaves it open would otherwise wait for ever for the refusal. Opens no file: ``--body-file`` may be a
    pipe (``<(...)``), which can be read once."""
    body_file, json_input, coverage = (getattr(args, name, None) for name in ("body_file", "json_input", "coverage"))
    readers = [flag for flag, reads in (("--body-file", body_file == "-"), ("--json", json_input in STDIN_TOKENS),
                                        ("--coverage", coverage in STDIN_TOKENS)) if reads]
    if not readers:
        return None
    problems = []
    if in_slash:        # stdin is the gateway's or the slash worker's own pipe
        problems.append(f"{readers[0]} from stdin is not available from /kanban; pass a file")
    if json_input is not None and coverage is not None:
        problems.append("--json and --coverage are the same input; pass one")
    elif len(readers) > 1:
        problems.append(f"{' and '.join(readers)} both name stdin, which can be read once; pass one as a file")
    inline = [name for name, given in (("--body", getattr(args, "body", None) is not None),
                                       ("positional text", bool(args.reason))) if given]
    if body_file is None:
        text, error = resolve_text(args, "", words_attr="reason")   # no verb: the agent-shell check is the caller's
        if error or not text:
            problems.append(error or REASON_MISSING)
    elif inline:
        problems.append(f"text given twice (--body-file and {' and '.join(inline)}); pass it ONE way, not both")
    return "; ".join(problems + _lens_states(getattr(args, "lens", None) or [])[1]) or None


def changes_text(args, *, in_slash: bool) -> tuple[Optional[str], Optional[str]]:
    """:func:`resolve_text` for ``request-changes``. A call refused already drops its ``--json``, so that nothing
    waits for stdin to say so."""
    refusal = changes_stdin_refusal(args, in_slash=in_slash)
    text, error = (None, refusal) if refusal else resolve_text(args, "request-changes", words_attr="reason")
    if refusal or ((error or not text) and getattr(args, "json_input", None) in STDIN_TOKENS):
        args.json_input = None
    return text, error


def names_source(value: Optional[str]) -> bool:
    """Whether :func:`resolve_json` reads ``value`` from a file or stdin, not as the JSON itself."""
    return value is not None and (value in STDIN_TOKENS or value.startswith("@"))


def metadata_object(raw: Optional[str]) -> Optional[dict]:
    """``--metadata`` as an object, None when absent. Raises ``ValueError`` (the caller words the refusal)."""
    if not raw:
        return None
    metadata = json.loads(raw)
    if not isinstance(metadata, dict):
        raise ValueError("must be a JSON object")
    return metadata


def _operator_session_for(created_by: Optional[str]) -> Optional[str]:
    """The live operator session that ``--home operator`` means for a REMOTE operator agent, or None.

    An ``operator_agent`` with no ``assignee_label`` in config/actors.json (Agora) runs on another host: it
    types ``create`` over ssh, so no session of its own exists here and ``operator:apollo`` wakes nobody
    (t_b86b213c). Its cards go to the chat of the session config/pipeline-owner.json names: the session the
    gateway routes that chat to now (``/resume`` moves it to a transcript with no parent link), else the
    named one. None (every other creator, no config, nothing live, unreadable state.db) keeps the pseudo-home."""
    from gateway.kanban_home_route import SessionLookupError, read_routed_session_id, read_session_row
    from hermes_cli import kanban_actors, kanban_db as kb

    actor = kanban_actors.resolve(created_by)
    if actor.kind != "operator_agent" or actor.assignee_label is not None:
        return None
    try:
        owner = json.loads((kb.kanban_home() / "config" / "pipeline-owner.json").read_text(encoding="utf-8-sig"))
        named = read_session_row(str(owner.get("session") or "").strip()) if isinstance(owner, dict) else None
        if named is None:
            return None
        routed = read_routed_session_id(named["session_key"])
        rows = [read_session_row(routed) if routed else None, named]
    except (OSError, ValueError, SessionLookupError):
        return None
    return next((r["id"] for r in rows if r and r["ended_at"] is None and not r["archived"]), None)


def apply_home_flags(args) -> Optional[str]:
    """Fold ``create``'s ``--unhomed`` / ``--home`` into ``args.session``; returns the refusal, or None."""
    from hermes_cli import kanban_db as kb

    named = getattr(args, "session", None) is not None
    home = (getattr(args, "home", None) or "").strip()
    if getattr(args, "unhomed", False):
        if named or home:
            return "kanban: --unhomed is exclusive with --session/--home"
        args.session = "none"
    elif home:
        if named:
            return "kanban: --home and --session are mutually exclusive"
        if home == "operator":
            home = _operator_session_for(getattr(args, "created_by", None)) or kb.OPERATOR_HOME_SESSION
        elif not kb.is_operator_home(home):
            return f"kanban: --home: expected 'operator' or 'operator:<name>', got {home!r}"
        args.session = home
    return None


# ------------------------------------------------------------------ coverage builder
def _lens_states(specs: list) -> tuple[dict, list]:
    lenses: dict = {}
    errors: list = []
    for spec in specs or []:
        name, sep, state = str(spec).partition("=")
        name, state = name.strip(), state.strip()
        if not sep or not name or not state:
            errors.append(f"--lens {spec!r}: want NAME=STATE (e.g. contract=done, all=done, "
                          f"mutation='n/a: docs-only change')")
            continue
        if name == "all":
            lenses.update({lens: state for lens in rs.REQUIRED_REVIEW_LENSES if lens not in lenses})
        else:
            lenses[name] = state
    return lenses, errors


def _routed_pr_head(conn, task_id: str) -> tuple[Optional[str], Optional[str]]:
    """``(head_sha, pr)`` of the card's routed/declared PR; ``(None, None)`` when it has none,
    ``(None, pr)`` when it has one whose head could not be read."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_open_pr import extract_pr_refs, recorded_pr_refs, split_fleet

    refs = []
    for run in reversed(kb.list_runs(conn, task_id)):
        # recorded_pr_refs: every key a run persists its own PR under, incl. a legacy
        # routed run's auto_routed_open_prs (Prism d9a21feebf71).
        refs = split_fleet(extract_pr_refs(*recorded_pr_refs(run.metadata)))[0]
        if refs:
            break
    if not refs:
        return None, None
    ref = refs[0]
    pr = f"{ref.repo}#{ref.number}"
    from hermes_cli import kanban_handback_head as hh

    reader = hh._default_reader()
    data = reader(ref.repo, ref.number) if reader else None
    head = (data or {}).get("head")
    return (head if isinstance(head, str) and head else None), pr


def _review_minutes(conn, task_id: str) -> int:
    """Minutes since the active review run opened (0 when none is open: the parked send-back
    opens it in the same call)."""
    from hermes_cli import kanban_db as kb

    task = kb.get_task(conn, task_id)
    if task is None or task.status != "running" or task.current_run_id is None:
        return 0
    run = kb.get_run(conn, task.current_run_id)
    if run is None or not run.started_at:
        return 0
    return max(0, min(kb._REVIEW_MINUTES_MAX, int((time.time() - run.started_at) // 60)))


def build_coverage(conn, task_id: str, *, findings: list, lens_specs: list,
                   overrides: Optional[dict]) -> tuple[Optional[str], Optional[str]]:
    """``(coverage_json, error)``: the flat form, computed defaults, ``--json`` keys win."""
    lenses, errors = _lens_states(lens_specs)
    overrides = dict(overrides or {})
    record: dict = {}
    if lenses or "lenses" not in overrides:
        record["lenses"] = lenses
    items = [str(f).strip() for f in findings or [] if str(f).strip()]
    if items:
        record["findings"], record["items"] = len(items), items
    if "head_sha" not in overrides or "pr" not in overrides:
        head, pr = _routed_pr_head(conn, task_id)
        if pr is not None and "pr" not in overrides:
            record["pr"] = pr
        if "head_sha" not in overrides:
            if head:
                record["head_sha"] = head
            elif pr is None:
                record["head_sha"] = "n/a: card routes no PR"
            else:
                errors.append(f"head_sha: could not read the head of {pr} (gh REST); "
                              f"pass --json '{{\"head_sha\": \"<sha>\"}}'")
    if "review_minutes" not in overrides:
        record["review_minutes"] = _review_minutes(conn, task_id)
    record.setdefault("batch_id", "n/a: request-changes flat form, no delegate_task batch")
    if isinstance(overrides.get("lenses"), dict) and lenses:
        overrides["lenses"] = {**overrides["lenses"], **lenses}
    record.update(overrides)
    if errors:
        return None, "; ".join(errors)
    return json.dumps(record, ensure_ascii=False), None


# ------------------------------------------------------------------ --why
def why_report(conn, verb: str, task_id: Optional[str], problems: list) -> str:
    """One paragraph: card state, every input problem, what clears it. Read-only."""
    from hermes_cli import kanban_db as kb

    lines = []
    allowed = {
        "complete": ("running", "ready", "blocked", "review"),
        "block": ("running", "ready"),
        "request-review": ("running", "ready"),
        "request-changes": ("review", "running"),
        "comment": None,
    }.get(verb)
    if task_id:
        task = kb.get_task(conn, task_id)
        if task is None:
            lines.append(f"{task_id}: unknown id on this board (wrong --board?)")
        else:
            lines.append(f"{task_id}: status={task.status} assignee={task.assignee or '-'} "
                         f"claim={'held' if task.claim_lock else 'none'}")
            if allowed is not None and task.status not in allowed:
                lines.append(f"blocked: {verb} needs status in {', '.join(allowed)}")
            if verb == "complete":
                open_parents = kb.unsatisfied_parents(conn, task_id)
                if open_parents:
                    lines.append("blocked: open parents " + ", ".join(f"{p} ({s})" for p, s in open_parents)
                                 + "; clear with: hermes kanban unlink <parent> " + task_id
                                 + " (or finish the parent)")
            if verb == "request-changes" and task.status == "review":
                lines.append("note: parked in review; the send-back opens the review run in the same "
                             "call (your session, or --operator \"<who: why>\" / --takeover REASON)")
    for problem in problems:
        lines.append(f"input: {problem}")
    if not problems and not any(line.startswith("blocked:") for line in lines):
        lines.append("ok: no refusal predicted from card state and input (the write path re-checks "
                     "ownership, receipts and PR gates)")
    lines.append(schema_text(verb))
    return "\n".join(lines)
