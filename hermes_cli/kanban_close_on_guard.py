"""Refuse a kanban comment whose ``close-on`` token is not a valid release line (t_ebc8eb87).

Incident 2026-10-17 (t_d712b9ff): an ACK comment said "Bare `close-on: merged` posted
above"; the review-merge-pass read that prose as a new, unprovable gate and re-dispatched a
merged card's worker. hermes-home#4812 tried to refuse such bodies in a pre_tool_call hook
that parses the SHELL COMMAND, and a command-text parser cannot see the stored body
(``$GATE``, ``printf``, heredocs on other fds, line continuations). This check runs where the
body is exact: ``kanban_db.add_comment``, which the CLI ``comment`` verb, the
``kanban_comment`` tool, the dashboard and every other writer share.

Rule: every line carrying the ``close-on`` token must be a ``close_on.LINE_RE`` line whose
gate ``close_on.parse_release`` accepts. The grammar is the fleet's, loaded by file path from
``<fleet root>/scripts/lib/close_on.py``; nothing here re-implements it. When that library
(or ``our_authors.py``, the automation-marker set) cannot be loaded, the comment is ALLOWED
and the failure logged once: the closer stays fail-closed, this is only the early warning.

Exempt: automation authors (:data:`MACHINE_AUTHORS`) and bodies that lead with an automation
marker (``our_authors.is_machine``; the merge pass posts as ``default`` behind
``[review-merge-pass]``), so the closer's own comments are never refused.
Operator off-switch: ``<fleet root>/state/close-on-comment-policy-off`` (the hook's file).
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import re
from pathlib import Path
from types import ModuleType
from typing import Optional

from hermes_cli.kanban_identity import is_machine_author

logger = logging.getLogger(__name__)

TOKEN_RE = re.compile(r"close-on", re.I)
# Kernel writers plus the fleet automation that posts under its own author name.
MACHINE_AUTHORS = frozenset({
    "dispatcher", "kanban-dispatcher", "kanban", "kanban-pr-gate", "kanban-overlap-gate",
    "kanban-orphan-menu", "review-merge-pass", "kanban-review-merge-pass", "fleetreview-route",
    "prism-holds", "review-failsafe", "close-on-convert", "boomerang-wake",
})
REFUSAL_HINT = "post the bare line on its own; say release line in prose"

_LIB_CACHE: dict[str, tuple[int, ModuleType]] = {}
_WARNED: set[str] = set()


class CloseOnLineRefused(ValueError):
    """The comment body carries a ``close-on`` token outside a valid release line."""


def _fleet_root() -> Path:
    from hermes_constants import get_default_hermes_root

    return get_default_hermes_root()


def _warn_once(key: str, msg: str) -> None:
    if key not in _WARNED:
        _WARNED.add(key)
        logger.warning("close-on comment guard disabled (allowing): %s", msg)


def _load(name: str) -> Optional[ModuleType]:
    """``<fleet root>/scripts/lib/<name>.py`` by path, cached on mtime; None when unreadable."""
    path = _fleet_root() / "scripts" / "lib" / f"{name}.py"
    try:
        mtime = path.stat().st_mtime_ns
        hit = _LIB_CACHE.get(str(path))
        if hit and hit[0] == mtime:
            return hit[1]
        spec = importlib.util.spec_from_file_location(f"_kanban_guard_{name}", path)
        if spec is None or spec.loader is None:
            raise ImportError(f"no loader for {path}")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    except Exception as exc:  # noqa: BLE001 -- any load failure fails open, by contract
        _warn_once(str(path), f"{path}: {exc}")
        return None
    _LIB_CACHE[str(path)] = (mtime, mod)
    return mod


def violations(body: str, lib: ModuleType) -> list[tuple[str, str]]:
    """``[(line, why)]`` for every token-carrying line that is not a valid release line."""
    out = []
    # ``\n`` only, the fleet grammar's one line boundary (``LINE_RE`` is ``re.M`` with a
    # ``[^\n]*`` gate). ``splitlines()`` also splits on \v, \f, \x1c-\x1e, \x85, U+2028/9,
    # which would pass ``close-on: merged\vprose`` as a valid line plus prose.
    for line in str(body or "").split("\n"):
        if not TOKEN_RE.search(line):
            continue
        m = lib.LINE_RE.match(line)
        if m and lib.parse_release(m.group("gate")) is not None:
            continue
        out.append((line.strip()[:160], "malformed close-on line" if m else "close-on token in prose"))
    return out


def without_followup_answers(conn, task_id: Optional[str], body: str) -> str:
    """``body`` without its lines that answer a recorded follow-up of the card (t_c2cebe14).

    ``kanban complete`` wants each follow-up repeated word for word, so a follow-up that quotes the token could never
    be answered. The fleet's ``close_on.without_answers`` decides, and its release readers skip the same lines: what
    passes here is never read as a gate. A fleet library without that function exempts nothing."""
    if task_id is None or not TOKEN_RE.search(body or ""):
        return body
    strip = getattr(_load("close_on"), "without_answers", None)
    if strip is None:
        return body
    try:
        return strip(conn, task_id, body)
    except Exception:  # unreadable: judge the whole body, as before
        logger.warning("follow-up answers of %s not read", task_id, exc_info=True)
        return body


def check_comment(author: str, body: str, conn=None, answers_on: Optional[str] = None) -> None:
    """Raise :class:`CloseOnLineRefused` when ``body`` would be read as a bad close gate. ``answers_on``: the card whose
    answered follow-up lines are not judged. Who wrote it (person or automation) is read from the whole body."""
    if not TOKEN_RE.search(body or ""):
        return
    a = str(author or "").strip().lower()
    if a.startswith("unverified:"):
        a = a.split(":", 1)[1].strip()
    if is_machine_author(a):
        return
    root = _fleet_root()
    if os.path.exists(root / "state" / "close-on-comment-policy-off"):
        return
    authors, lib = _load("our_authors"), _load("close_on")
    if authors is None or lib is None:
        return
    if authors.is_machine(body):
        return
    bad = violations(without_followup_answers(conn, answers_on, body), lib)
    if bad:
        lines = "; ".join(f"{why}: {line!r}" for line, why in bad[:4])
        raise CloseOnLineRefused(
            f"comment refused, the review-merge-pass would read it as a new close gate ({lines}). "
            f"{REFUSAL_HINT}. Valid: `close-on: merged`, `close-on: <cron-id> <text>`, "
            "`close-on: <ISO-8601 with offset> <text>`, or a close-on predicate / `manual:` gate."
        )


# Fallback when the fleet grammar cannot be loaded: the same shape as close_on.LINE_RE. The
# conditional append fails CLOSED, so it needs a line matcher even when the guard above fails open.
_LINE_RE_FALLBACK = re.compile(
    r"^[ \t]*(?:[-*][ \t]+)?[*_`]*close-on[*_`]*[ \t]*:[*_`]*[ \t]*(?P<gate>[^\n]*)$", re.I | re.M)


class ReleaseSuperseded(ValueError):
    """``--if-latest-release <id>``: a newer release-bearing comment exists (or ``<id>`` is unknown)."""


def newer_release_comment(conn, task_id: str, comment_id: int, new_body: str = "", author: str = "",
                          now: Optional[int] = None) -> Optional[str]:
    """Why ``comment_id`` is NOT the card's latest release-bearing comment, or None when it is.

    Release-bearing = a ``close-on:`` line (``close_on.LINE_RE``) in a comment whose author and body pass
    :func:`gate_setter_from` (Prism 70d6e09af5e2: the ONE trust rule, shared with the coverage-gate check). Order is
    the closer's: ``(created_at, id)``. Fails closed: an unknown id, one on another card, or an anchor that is not
    itself release-bearing (Prism 1a7315c3ea79) is a refusal, and so is a newer operator ``review_coverage`` gate
    (Prism 2918b8f9f46e, :func:`_newer_coverage_gate`) unless the whole appended body restates it (Prism
    85d133b843df). Called inside the comment insert's write transaction (Prism 3406ba8bbfd9 / f3498875f176)."""
    row = conn.execute("SELECT task_id, created_at, author, body FROM task_comments WHERE id = ?",
                       (int(comment_id),)).fetchone()
    if row is None or row[0] != task_id:
        return f"comment {comment_id} is not a comment on {task_id}"
    lib, authors, ops = _load("close_on"), _load("our_authors"), _load("operator_identity")
    gate_setter = gate_setter_from(authors, ops)
    if gate_setter is None:
        # Without the automation-marker classifier a [review-merge-pass] comment posted as `default` would read as
        # human and could hide an older operator hold (Prism 1a7315c3ea79); without operator_identity an operator's
        # newer gate is invisible (Prism f9c75767e0e1). The conditional append fails CLOSED.
        return ("our_authors.is_ours / our_authors.is_machine / operator_identity.is_operator cannot be loaded; "
                "refusing the conditional append")
    line_re = getattr(lib, "LINE_RE", None) or _LINE_RE_FALLBACK

    def release_bearing(author_, body) -> bool:
        return gate_setter(author_, body) and bool(
            line_re.search(without_followup_answers(conn, task_id, str(body or ""))))

    if not release_bearing(row[2], row[3]):
        return f"comment {comment_id} ({row[2]}) is not a release-bearing comment"
    at = int(row[1] or 0)
    for cid, author_, body in conn.execute(
            "SELECT id, author, body FROM task_comments WHERE task_id = ? AND id != ? "
            "AND (created_at > ? OR (created_at = ? AND id > ?)) ORDER BY created_at, id",
            (task_id, int(comment_id), at, at, int(comment_id))):
        if release_bearing(author_, body):
            return f"comment {cid} ({author_}) is a newer release-bearing comment than {comment_id}"
    return _newer_coverage_gate(conn, task_id, int(comment_id), lib, authors, line_re, gate_setter,
                                new_body, author, now)


def gate_setter_from(authors, ops):
    """THE predicate for "who may set a card's gate" -> ``gate_setter(author, body) -> bool``, or None when a piece
    of it cannot be loaded. It is the merge pass's land_pr_release write-boundary rule (hermes-home#6559, Prism
    f9c75767e0e1): ``our_authors.is_ours``, ``human:*``, Argus, the close-on conversion, or
    ``operator_identity.is_operator``; a body that leads with an automation marker (``our_authors.is_machine``) is
    never a gate, whoever posted it. Both the newer-release scan and the coverage-gate check route through it
    (Prism 70d6e09af5e2), so they cannot disagree about a conversion's gate."""
    is_ours, is_machine = getattr(authors, "is_ours", None), getattr(authors, "is_machine", None)
    is_operator = getattr(ops, "is_operator", None)
    if is_ours is None or is_machine is None or is_operator is None:
        return None

    def gate_setter(author, body) -> bool:
        a = str(author or "").strip().lower()
        trusted = bool(is_ours(a)) or a.startswith("human:") or a in _GATE_TRUSTED or bool(is_operator(a))
        return trusted and not is_machine(body)

    return gate_setter


_GATE_TRUSTED = ("argus", "close-on-convert")
_COVERAGE_SRC_RE = re.compile(r"review_coverage comment (\d+) ")


def _body_gates(body, line_re) -> list[str]:
    """Every gate the body states: each ``close-on:`` line and each ``review_coverage`` record's ``close_on`` (a HOLD
    record without one counts as a gate no restate can match), whitespace-normalised."""
    out = [" ".join(m.group("gate").split()) for m in line_re.finditer(str(body or ""))]
    for line in str(body or "").splitlines():
        s = line.strip()
        if not s.startswith("review_coverage:"):
            continue
        try:
            rec = json.loads(s.split(":", 1)[1].strip())
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(" ".join(str(rec.get("close_on") or "(review_coverage without close_on)").split()))
    return out


def _restates(conn, task_id, gate_raw, latest, authors, gate_setter, line_re, new_body, author, now) -> bool:
    """Prism 85d133b843df: the appended body restates ``gate_raw`` only when (a) its author may set a gate and every
    gate it states, close-on lines and review_coverage records alike, is that gate, and (b) with the comment inserted,
    the card's effective gate by ``close_on.latest()`` is still that gate. (b) runs the closer's own reader on a
    tentative insert under a savepoint, rolled back before returning, so the whole body is judged, not one line."""
    gates = _body_gates(new_body, line_re)
    want = " ".join(str(gate_raw or "").split())
    if not gates or any(g != want for g in gates) or not gate_setter(author, new_body):
        return False
    sp = "hermes_if_latest_release_probe"
    conn.execute(f"SAVEPOINT {sp}")
    try:
        from hermes_cli.kanban_actors import stamp_comment

        cur = conn.execute("INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                           (task_id, str(author or "").strip(), str(new_body or "").strip(), now))
        stamp_comment(conn, cur.lastrowid, author=str(author or "").strip())
        st = latest(conn, task_id, trusted=lambda a: gate_setter(a, ""), is_machine=authors.is_machine)
    finally:
        conn.execute(f"ROLLBACK TO {sp}")
        conn.execute(f"RELEASE {sp}")
    return bool(st) and " ".join(str(st.get("raw") or "").split()) == want


def _newer_coverage_gate(conn, task_id, comment_id, lib, authors, line_re, gate_setter, new_body, author,
                         now) -> Optional[str]:
    """Prism 2918b8f9f46e: an operator ``review_coverage`` record carrying ``close_on`` (or a HOLD verdict without
    one) is a gate ``close_on.release()`` never reads. When ``close_on.latest()``, read with :func:`gate_setter_from`,
    names such a record as the card's current gate (newest wins, so it is not older than the anchor), the append
    would supersede it: refuse, unless the appended body restates that gate (:func:`_restates`). Fails closed when
    ``close_on.latest`` is unavailable or raises."""
    latest = getattr(lib, "latest", None)
    if latest is None:
        return "close_on.latest cannot be loaded; refusing the conditional append"
    trusted = lambda a: gate_setter(a, "")  # noqa: E731 -- the author half; latest() applies is_machine itself
    try:
        st = latest(conn, task_id, trusted=trusted, is_machine=authors.is_machine)
    except Exception as exc:  # noqa: BLE001 -- an unreadable gate is a refusal, never a pass
        return f"the card's latest close gate cannot be read ({exc}); refusing the conditional append"
    m = _COVERAGE_SRC_RE.match(str((st or {}).get("source") or ""))
    if not m or int(m.group(1)) == comment_id:
        return None
    cid = int(m.group(1))
    try:
        if _restates(conn, task_id, st.get("raw"), latest, authors, gate_setter, line_re, new_body, author,
                     int(now if now is not None else (st.get("at") or 0))):
            return None
    except Exception as exc:  # noqa: BLE001 -- an unverifiable restate is a refusal
        return f"the appended body's effective gate cannot be read ({exc}); refusing the conditional append"
    return (f"comment {cid} is a newer operator review_coverage gate `{str(st.get('raw'))[:120]}` than {comment_id}")


class ApproveStampRefused(ValueError):
    """An operator APPROVE ``review_coverage`` stamp written by something other than THE writer."""


# Single-writer contract for operator APPROVE stamps (t_f2eb71b3). The pre_tool_call hook
# (hermes-home hooks/close_on_comment_policy.py, rule approve-stamp-writer) only sees agent tool
# INPUT; on 2026-10-27 12:10 a stamp built with json.dumps inside a script file and posted through
# the CLI (comment 153767 on t_e215d33f) never showed it a literal. This is the same rule at the
# write itself, which the CLI verb, the kanban_comment tool and the dashboard all reach.
#
# This is a CONTRACT TRIPWIRE, not an authentication boundary (Prism c20514bbf30a). The marker is a
# plain env var, and a caller that sets it on purpose passes. The callers it constrains are operator
# sessions, and they already hold the operator token, so no secret the writer holds would be one those
# sessions lack. What it stops is the observed failure: an operator session (or a lander) hand-building
# a stamp without the release decision, by habit or a copied script. Setting the marker by hand is a
# deliberate bypass, visible in the script text. Authorization of who may post as an operator stays
# with the operator-token check on `--author`.
APPROVE_WRITER_ENV = "OPERATOR_APPROVE_WRITER"
APPROVE_STAMP_OFF = ("state", "approve-stamp-guard-off")   # the hook's marker, under the fleet root
APPROVE_WRITER_CMD = ("python3 scripts/lib/operator_approve.py --card <c> --head <40hex> --pr <owner/repo#N> "
                      "--by apollo/operator --caught <nothing|what your read caught> [--hold|--refresh]")


def _approve_records(body: str):
    """``review_coverage: {json}`` records in ``body``, in review_of_record.parse()'s line shape
    (``splitlines`` + ``strip``, json after the first ``:``)."""
    for line in str(body or "").splitlines():
        s = line.strip()
        if not s.startswith("review_coverage:"):
            continue
        try:
            rec = json.loads(s.split(":", 1)[1].strip())
        except ValueError:
            continue
        if isinstance(rec, dict):
            yield rec


def _is_operator_author(author: str, ops: Optional[ModuleType]) -> bool:
    """The posting identity is an operator: the kernel's operator labels, or the fleet's
    ``operator_identity.is_human_operator`` when it loads. ``unverified:<name>`` is judged as ``<name>``
    (the hook does the same with the session profile): an operator session whose ancestry the CLI could
    not prove is still the operator writing a stamp by hand."""
    from hermes_cli.kanban_identity import is_operator_label

    a = str(author or "").strip().lower()
    if a.startswith("unverified:"):
        a = a.split(":", 1)[1].strip()
    if not a:
        return False
    if is_operator_label(a):
        return True
    fn = getattr(ops, "is_human_operator", None)
    if fn is not None:
        try:
            return bool(fn(a))
        except Exception:  # noqa: BLE001 -- the kernel labels above already decided the common case
            return False
    return False


def is_operator_approve_stamp(author: str, body: str) -> bool:
    """True when ``author`` is an operator and ``body`` carries a ``review_coverage`` record whose verdict
    review_of_record.is_approve reads as APPROVE/APPROVED. A comment review_of_record.parse() reads as a
    prose send-back quoting records (``operator_identity.prose_overrides_records``) is not a stamp."""
    if "review_coverage" not in str(body or ""):
        return False
    if not any(str(r.get("verdict", "")).strip().lower() in ("approve", "approved") for r in _approve_records(body)):
        return False
    ops = _load("operator_identity")
    if not _is_operator_author(author, ops):
        return False
    overrides = getattr(ops, "prose_overrides_records", None)
    if overrides is not None:
        try:
            if overrides(body):
                return False
        except Exception:  # noqa: BLE001 -- unreadable: treat as the record it carries
            pass
    return True


def check_approve_stamp(author: str, body: str) -> None:
    """Raise :class:`ApproveStampRefused` for an operator APPROVE stamp posted without the writer's
    ``OPERATOR_APPROVE_WRITER=1``. Off-switch: ``<fleet root>/state/approve-stamp-guard-off``.
    A tripwire on the writer contract, not an auth check: see the note above ``APPROVE_WRITER_ENV``."""
    if os.environ.get(APPROVE_WRITER_ENV) == "1":
        return
    if not is_operator_approve_stamp(author, body):
        return
    if os.path.exists(_fleet_root().joinpath(*APPROVE_STAMP_OFF)):
        return
    raise ApproveStampRefused(
        "comment refused (approve-stamp-writer, t_f2eb71b3): an operator APPROVE review_coverage stamp "
        f"is written only by the one writer, which also writes the release decision under the per-card lock: "
        f"{APPROVE_WRITER_CMD}. A script that builds the record itself and calls `hermes kanban comment` "
        "is refused here, at the write; nothing was posted."
    )


def refusal(author: str, body: str) -> Optional[str]:
    """:func:`check_comment` for writers that return ``(ok, reason)``: the message, or None."""
    try:
        check_comment(author, body)
    except CloseOnLineRefused as exc:
        return str(exc)
    return None


# ── deadman hold (t_238f3f04, t_5a5e36db) ─────────────────────────────────────────────────────────────
# The home review deadman reads a hold with this exact pattern on ANY line (review_deadman_core._HOLD_RE) and
# honours it only when operator_identity.comment_can_hold(author, body). A hold any other author stores printed
# "Comment added"/ok and held nothing: refused here, in add_comment, so the CLI, the kanban_comment tool and a
# worker run share one check.
HOLD_RE = re.compile(r"^\s*deadman:\s*hold\s+(\S+)", re.I | re.M)


class HoldAuthorRefused(ValueError):
    """A ``deadman: hold <ISO>`` line under an author the deadman does not honour."""


def _kernel_can_hold(author: str) -> bool:
    """The deadman's author rule when the fleet library is absent: an operator label, never ``unverified:``,
    a subagent or a bot (operator_identity.is_operator, MACHINE_SUFFIXES)."""
    from hermes_cli.kanban_identity import UNVERIFIED_AUTHOR_PREFIX, is_operator_label

    a = str(author or "").strip().lower()
    if a.startswith(UNVERIFIED_AUTHOR_PREFIX) or a.endswith(("(subagent)", "[bot]")):
        return False
    return is_operator_label(a)


def comment_can_hold(author: str, body: str) -> bool:
    """THE fleet's rule for whose comment can hold (``operator_identity.comment_can_hold``: an operator's own words, no
    automation), or the kernel's author rule when the fleet library is absent or raises."""
    fn = getattr(_load("operator_identity"), "comment_can_hold", None)
    try:
        return bool(fn(author, body)) if fn is not None else _kernel_can_hold(author)
    except Exception:  # health: allow BLE001 -- fleet code of any version; the kernel rule still answers
        return _kernel_can_hold(author)


def check_hold_author(task_id: str, author: str, body: str) -> None:
    """Raise :class:`HoldAuthorRefused` when ``body`` carries a hold line ``author`` cannot hold with.

    A kernel/automation author (:data:`MACHINE_AUTHORS`) is never refused: its body quotes free text (a
    boomerang-wake summary, a dispatcher reason), the deadman ignores that author by name, and refusing it
    would drop the whole comment, sometimes after the write it records (t_5b3065cf). Stored and logged."""
    if not HOLD_RE.search(body or ""):
        return
    label = str(author or "").strip().lower()
    if not label.startswith("unverified:") and is_machine_author(label):
        logger.info("kanban comment by %s on %s quotes a deadman hold line; stored, holds nothing",
                    str(author).strip(), task_id)
        return
    if comment_can_hold(author, body):
        return
    is_op = getattr(_load("operator_identity"), "is_operator", None)
    try:
        author_ok = bool(is_op(author)) if is_op is not None else False
    except Exception:  # noqa: BLE001 -- unreadable: fall back to the author message
        author_ok = False
    if author_ok:
        # The author can hold; the body is what the deadman reads as automation (t_5b3065cf).
        raise HoldAuthorRefused(
            f"`deadman: hold` in a comment the deadman reads as automation (it leads with a marker such as "
            f"[review-merge-pass], or carries a machine review_coverage record) holds nothing, even from "
            f"{str(author).strip()}; post the hold line alone in its own comment, no marker; not posted"
        )
    from hermes_cli import kanban_db as kb

    token_file = str(kb.operator_token_path()).replace(str(Path.home()), "~", 1)
    raise HoldAuthorRefused(
        f"`deadman: hold` from {str(author).strip()} holds nothing; post it as the operator: "
        f"{kb.OPERATOR_TOKEN_ENV}=$(cat {token_file}) hermes kanban comment "
        f"{task_id} --author apollo '<body>'; not posted"
    )
