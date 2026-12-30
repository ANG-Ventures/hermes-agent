"""Per-board kanban storage backend setting: ``kanban.backend.boards.<slug>`` (store slice 1, S1-B).

The setting is a BOARD property and is read only from the board owner's file,
``kanban_home()/config.yaml`` (the file shared by every profile using the board), never from a
profile's own config, a default-wide entry or an env var. Shape::

    kanban:
      backend:
        boards:
          <slug>: hermes

Only built backends are values: ``hermes`` (today's SQLite board) and ``linear``. ``linear`` is
effective only when the same file also has ``kanban.linear.boards.<slug>`` with a non-empty
``team_id``, ``workspace_id`` and ``namespace`` (:func:`linear_enrollment`); without it the board
resolves to ``hermes`` with status ``linear_unconfigured``. Whether the board FILE is
capture-enrolled is decided by ``kanban_linear_out.linear_gate``, the one place a verb asks. Anything else -- a missing
entry, a malformed or wrong-typed section, an unknown or unbuilt value, a default-wide entry
(``backend: <value>`` or ``backend.default``), a profile-only entry or an unreadable file --
resolves to ``hermes`` and is reported in ``BackendSetting.status``; nothing is raised, logged,
written or sent.

For new enrollments, ``kanban.linear.boards.<slug>.enrollment_profile: large`` opts into the
bounded larger cohort. It requires ``real_text: {approved_ref: "<message id>"}`` and ``send: deferred``.
Without the opt-in the stock limits apply. The profile is not a Linear quota guarantee.
``enrollment_profile: compact`` (t_eb9d3edf) is the large profile with the same prerequisites plus the compact ci2
comment index on the wire (kanban_linear_comment_index). The format is fixed at enrollment and stored on the board;
config that later disagrees with it refuses every bind, it never re-formats existing records.
``enrollment_profile: split`` (t_e4777f23) is the large profile, same prerequisites, for a board past the compact caps:
the ci3 index puts one card's comment index in several attachments (kanban_linear_split_index). Also fixed at enrollment.

A verb path imports this module only after its own config pre-check saw a board written
``linear``; on every other board the verbs run with no resolver work.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Optional

from hermes_cli.kanban_linear_checkpoint import AS_OF as AS_OF_KEY, KEY as CHECKPOINT_KEY, TEXTS as WITHHELD_TEXTS_KEY
from hermes_cli.kanban_linear_checkpoint import MASKED as MASKED_TEXTS_KEY
from hermes_cli.kanban_linear_switch import as_seen

DEFAULT_BACKEND = "hermes"
LINEAR = "linear"
BUILT_BACKENDS: tuple[str, ...] = (DEFAULT_BACKEND, LINEAR)
LINEAR_KEYS = ("team_id", "workspace_id", "namespace")

# status values
SET = "set"                                # named entry with a built value
MISSING = "missing"                        # no entry for this board
PROFILE_ONLY = "profile_only"              # only the active profile's own config writes kanban.backend
DISALLOWED_DEFAULT = "disallowed_default"  # a default-wide entry (scalar backend, backend.default)
MALFORMED = "malformed"                    # backend is not a mapping, or has a key other than boards
WRONG_TYPE = "wrong_type"                  # boards is not a mapping, or the board's value is not a string
UNKNOWN = "unknown"                        # a string that is not a built backend (incl. case variants)
INVALID_BOARD = "invalid_board"            # the board slug itself does not normalise
UNREADABLE = "unreadable"                  # the board owner's config.yaml cannot be parsed
LINEAR_UNCONFIGURED = "linear_unconfigured"  # linear, but no complete kanban.linear.boards.<slug>

_ALLOWED_KEYS = frozenset({"boards"})
_DEFAULT_WIDE_KEYS = frozenset({"default"})


@dataclass(frozen=True)
class BackendSetting:
    board: str
    backend: str               # effective backend: always one of BUILT_BACKENDS
    status: str
    requested: Any = None      # the value as written for this board, when there is one
    linear: Optional[dict] = None  # kanban.linear.boards.<slug> (LINEAR_KEYS) when backend == linear


def _entry(section: Any, board: str) -> tuple[str, Any]:
    """Classify the board owner's ``kanban`` section for ``board`` -> ``(status, requested)``."""
    if not isinstance(section, dict) or "backend" not in section:
        return MISSING, None
    backend = section["backend"]
    if isinstance(backend, str):
        return DISALLOWED_DEFAULT, backend
    if not isinstance(backend, dict):
        return MALFORMED, backend
    extra = {str(key) for key in backend} - _ALLOWED_KEYS
    if extra - _DEFAULT_WIDE_KEYS:
        return MALFORMED, None
    if extra:  # a default-wide entry fails closed even beside a named one
        return DISALLOWED_DEFAULT, backend.get("default")
    if "boards" not in backend:
        return MISSING, None
    boards = backend["boards"]
    if not isinstance(boards, dict):
        return WRONG_TYPE, boards
    if board not in boards:
        return MISSING, None
    value = boards[board]
    if not isinstance(value, str):
        return WRONG_TYPE, value
    if value not in BUILT_BACKENDS:
        return UNKNOWN, value
    return SET, value


def _profile_writes_backend() -> bool:
    """True when the active profile's OWN config.yaml (not the board owner's) writes kanban.backend."""
    try:
        from hermes_cli import kanban_db as kb
        from hermes_cli.config import get_config_path, read_user_config_raw

        path = get_config_path()
        if path.resolve() == (kb.kanban_home() / "config.yaml").resolve():
            return False
        section = read_user_config_raw(path).get("kanban")
        return isinstance(section, dict) and "backend" in section
    except Exception:
        return False


def _board_owner_kanban_section() -> dict:
    """:func:`owner_section_as_written` as every reader but the switch sees it: a board that ``linear-off`` switched off
    is on ``hermes`` (:mod:`hermes_cli.kanban_linear_switch`), whatever the file says."""
    return as_seen(owner_section_as_written())


def owner_section_as_written() -> dict:
    """The board owner's ``kanban`` section as written (managed overlay applied, NO ``${VAR}``
    expansion: the value is validated literally, the same in every profile). Raises when unparseable."""
    from hermes_cli import kanban_db as kb

    cfg = kb._board_home_config_raw(kb.kanban_home() / "config.yaml")
    if not isinstance(cfg, dict):
        cfg = {}
    try:
        from hermes_cli import managed_scope

        cfg = managed_scope.apply_managed_overlay(cfg)
    except Exception:
        pass
    section = cfg.get("kanban") if isinstance(cfg, dict) else None
    return section if isinstance(section, dict) else {}


_APPROVED_REF = re.compile(r"[0-9]{17,20}")


def real_text_approved(entry: Any) -> bool:
    """True when ``entry`` (one ``kanban.linear.boards.<slug>`` mapping) carries the owner's approval for real card
    text, exactly ``real_text: {approved_ref: "<17-20 digit id>"}`` (the owner's message id). Absent or malformed:
    False, and the board stays on synthetic text only."""
    rt = entry.get("real_text") if isinstance(entry, dict) else None
    return (isinstance(rt, dict) and set(rt) == {"approved_ref"} and isinstance(rt["approved_ref"], str)
            and _APPROVED_REF.fullmatch(rt["approved_ref"]) is not None)


ATTRIBUTION_KEY = "comment_attribution"


def comment_attribution_approved(entry: Any) -> bool:
    """t_d94d416c: True when ``entry`` carries the owner's separate approval to put each included comment's stored
    author label and ``created_at`` in its Linear index entry. Exactly ``comment_attribution: {approved_ref: "<17-20
    digit id>", team_id: <this entry's team_id>, namespace: <this entry's namespace>}``: bound to the enrolled
    destination it names, independent of ``real_text`` (neither implies the other). Absent, malformed or naming another
    destination: False (default off). Restored attribution is informational, never authorization."""
    return _destination_approved(entry, ATTRIBUTION_KEY)


LIVE_PANEL_KEY = "live_panel"


def live_panel_approved(entry: Any) -> bool:
    """t_3fe03113: True when ``entry`` carries the owner's separate approval to show each card's worker, host, PR links
    and block reason on its Linear issue (``kanban_linear_panel``). ``live_panel``, in :func:`comment_attribution_approved`'s
    exact form, and only on a ``real_text`` board. Absent, malformed or naming another destination: False (default off)."""
    return real_text_approved(entry) and _destination_approved(entry, LIVE_PANEL_KEY)


def approved_keys(entry: Any) -> set:
    """The keys of ``entry`` that carry one of the two approvals above, for the exact-keys check of a first enrollment."""
    return {k for k, ok in ((ATTRIBUTION_KEY, comment_attribution_approved), (LIVE_PANEL_KEY, live_panel_approved)) if ok(entry)}


def _destination_approved(entry: Any, key: str) -> bool:
    ok = entry.get(key) if isinstance(entry, dict) else None
    return (isinstance(ok, dict) and set(ok) == {"approved_ref", "team_id", "namespace"}
            and isinstance(ok["approved_ref"], str) and _APPROVED_REF.fullmatch(ok["approved_ref"]) is not None
            and all(isinstance(entry.get(k), str) and entry[k] and ok[k] == entry[k] for k in ("team_id", "namespace")))


SEND_INLINE, SEND_DEFERRED = "inline", "deferred"
SEND_MODES = (SEND_INLINE, SEND_DEFERRED)


def send_deferred(entry: Any) -> bool:
    """B2: True when ``entry`` (one ``kanban.linear.boards.<slug>`` mapping) writes exactly ``send: deferred``: a verb
    on that board captures its revision as pending and returns, and ``linear-sync`` and the claim door send it.
    Absent, ``inline`` or any other value: False, today's inline flush (``linear-sync`` refuses an unknown value
    when it enrols)."""
    return isinstance(entry, dict) and entry.get("send") == SEND_DEFERRED


ENROLLMENT_PROFILE_KEY = "enrollment_profile"
LARGE_ENROLLMENT = "large"
COMPACT_ENROLLMENT = "compact"   # t_eb9d3edf: large + the ci2 comment index; opt-in, new enrollments only
SPLIT_ENROLLMENT = "split"   # t_e4777f23: large + the ci3 comment index; opt-in, new enrollments only
_PROFILES = (LARGE_ENROLLMENT, COMPACT_ENROLLMENT, SPLIT_ENROLLMENT)


def _switch(entry: Any, key: str) -> bool:
    """Only an explicit board-owner boolean true opts in."""
    if not isinstance(entry, dict) or key not in entry:
        return False
    if type(entry[key]) is not bool:
        raise ValueError(f"{key} must be a boolean")
    return entry[key]


def recovery_checkpoint(entry: Any) -> bool:
    return _switch(entry, CHECKPOINT_KEY)


def withheld_texts(entry: Any) -> bool:
    """t_21816ec3: the recovery checkpoint may name the texts the send filter refuses. Turn it on only when every process
    that writes the board runs code that knows the field: older code refuses every write to the board."""
    return _switch(entry, WITHHELD_TEXTS_KEY)


def checkpoint_as_of(entry: Any) -> bool:
    """t_721ce4c3: the recovery checkpoint says what Linear held at the last poll and names the cards with newer
    changes, so a board that is written all the time has one. Turn it on as :func:`withheld_texts`: older code refuses
    every write to the board."""
    return _switch(entry, AS_OF_KEY)


PERSON_EDITS_KEY = "person_edits"


def person_edits(entry: Any) -> bool:
    """t_5ec46d74: a title or description that only a person changed in Linear goes into the card, and a held card says so on
    its issue (``kanban_linear_person``). Off: as before the key. Not on a board with masked texts or any enrollment profile
    (t_9ff7880c, t_f5ea1a40): what a person changes beside a mark, or while a split receipt of ours is open, cannot always
    be told apart from our own text, and every profile can leave such a receipt. Nor on one that ever had masks: its first
    ``linear-sync`` looks for their marks in Linear, which cannot be asked here (``kanban_linear_person.prove``). Nor on one
    that takes in people's issues, not even with an empty list (t_f96b8f73), or has a card of one (``refusal`` there)."""
    on = _switch(entry, PERSON_EDITS_KEY)
    for key in (MASKED_TEXTS_KEY, ENROLLMENT_PROFILE_KEY, INTAKE_KEY, INTAKE_SCOPE_KEY, MORATORIUM_INTAKE_KEY):
        if on and entry.get(key) not in (None, False):
            raise ValueError(f"{PERSON_EDITS_KEY}_not_with:{key}: a board with {key}: {str(entry[key]).lower()} cannot have "
                             f"{PERSON_EDITS_KEY}; remove {PERSON_EDITS_KEY} from its entry")
    return on


PERSON_COMMENTS_KEY = "person_comments"


def person_comments(entry: Any) -> bool:
    """t_f5ea1a40: a comment that a person edited or deleted in Linear is noted on the card, and one of ours that they
    edited gets its text back. ``kanban_linear_person.decide`` and ``still_due`` ask for this key. It is allowed only beside
    ``person_edits``."""
    on = _switch(entry, PERSON_COMMENTS_KEY)
    if on and not _switch(entry, PERSON_EDITS_KEY):
        raise ValueError(f"{PERSON_COMMENTS_KEY} requires {PERSON_EDITS_KEY}: true")
    return on


PARTS_KEY = "comment_parts"


def comment_parts(entry: Any) -> bool:
    """t_aa79af1e: a card with more comments than its Linear issue takes gets a sub-issue for the next ones, and so on
    (kanban_linear_parts). Only the split index can say which. The switch is about new parts: those that exist are read
    and written all the same. Turn it on only when every process that writes the board runs code that knows them."""
    if _switch(entry, PARTS_KEY) and entry.get(ENROLLMENT_PROFILE_KEY) != SPLIT_ENROLLMENT:
        raise ValueError(f"{PARTS_KEY} requires {ENROLLMENT_PROFILE_KEY}: {SPLIT_ENROLLMENT}")
    return _switch(entry, PARTS_KEY)


REENROL_KEY = "reenrol_continues"


def reenrol_continues(entry: Any) -> bool:
    """t_3d8f660f: enrolling a board file that was enrolled before goes on with everything the earlier enrollment put in
    Linear: a card closed meanwhile stays in scope, so its issue is closed too, and a link removed meanwhile is removed
    there. A comment with a Linear id that is no longer on the board refuses the enrolment by name (t_48f28107).
    Without the switch those cards and links keep the state they had, no checkpoint is certified, and ``linear-sync``
    names the cards. Read when the enrollment is made; it changes nothing on an enrolled board. With ``person_moves``
    on as well, a kept closed card whose issue a listed person moved back to Ready while the board was off is reopened
    by the first sync: that is the person's move, applied by the dashboard's rules like any other."""
    return _switch(entry, REENROL_KEY)


DRIFT_CHECK_KEY = "drift_check"


def drift_check(entry: Any) -> bool:
    """t_45676716: ``linear-sync`` looks for issues and comments of ours that somebody deleted, trashed, archived or moved
    in Linear, and repairs or holds them (:mod:`hermes_cli.kanban_linear_drift`). Off: nothing is asked or written for
    it; a card held while it was on stays held until it is on again."""
    return _switch(entry, DRIFT_CHECK_KEY)


def masked_texts(entry: Any) -> bool:
    """t_1e895c38: a text only a secret pattern refuses is sent up to the first matching line, with a mark for the rest
    (:mod:`hermes_cli.kanban_linear_mask`). Turn it on as :func:`withheld_texts`: older code refuses every write to the
    board, and takes a masked text in Linear for a person's edit."""
    return _switch(entry, MASKED_TEXTS_KEY)


# t_d904a88a: ``history_links: true`` shows links to finished cards that are not in Linear as attachments,
# ``history_outcome: true`` adds their result text, ``history_base`` is the dashboard they open. Handed on as written:
# only linear-sync reads them (kanban_linear_history), and a wrong value there is a printed line, never a refused board.
HISTORY_LINKS_KEY, HISTORY_OUTCOME_KEY, HISTORY_BASE_KEY = "history_links", "history_outcome", "history_base"
HISTORY_KEYS = (HISTORY_LINKS_KEY, HISTORY_OUTCOME_KEY, HISTORY_BASE_KEY)


def large_enrollment(entry: Any) -> bool:
    """Validate the board owner's explicit opt-in; never fall back to stock on a malformed opt-in."""
    if not isinstance(entry, dict) or ENROLLMENT_PROFILE_KEY not in entry:
        return False
    profile = entry[ENROLLMENT_PROFILE_KEY]
    if profile not in _PROFILES:
        raise ValueError(f"{ENROLLMENT_PROFILE_KEY} must be exactly {LARGE_ENROLLMENT!r}, {COMPACT_ENROLLMENT!r} or "
                         f"{SPLIT_ENROLLMENT!r}")
    if not real_text_approved(entry) or not send_deferred(entry):
        raise ValueError(f"{ENROLLMENT_PROFILE_KEY}: {profile} requires approved real_text and send: deferred")
    return True


def compact_enrollment(entry: Any) -> bool:
    """t_eb9d3edf: True only for a valid ``enrollment_profile: compact`` (every large prerequisite holds)."""
    return large_enrollment(entry) and entry[ENROLLMENT_PROFILE_KEY] == COMPACT_ENROLLMENT


def check_switches(entry: Any) -> None:
    """ValueError for a malformed switch of a board's entry, before ``linear-sync`` opens the board."""
    for check in (large_enrollment, recovery_checkpoint, withheld_texts, checkpoint_as_of, reenrol_continues,
                  drift_check, masked_texts, comment_parts, person_edits, person_comments):
        check(entry)


def linear_board_entry(section: dict, board: str) -> Any:
    linear = section.get("linear")
    boards = linear.get("boards") if isinstance(linear, dict) else None
    return boards.get(board) if isinstance(boards, dict) else None


INTAKE_KEY = "intake_creators"
_LINEAR_USER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")


def _linear_users(entry: Any, key: str) -> Optional[tuple]:
    value = entry.get(key) if isinstance(entry, dict) else None
    if not isinstance(value, list) or not all(isinstance(v, str) and _LINEAR_USER.fullmatch(v) for v in value):
        return None
    return tuple(sorted(set(value)))


PERSON_MOVES_KEY = "person_moves"


def person_moves(entry: Any) -> Optional[tuple]:
    """t_4ddd96ba: ``kanban.linear.boards.<slug>.person_moves``, the Linear user ids whose status moves in Linear
    ``linear-sync`` applies through the dashboard's rules, as a sorted tuple. Present (possibly empty): every other move
    is answered with a comment and undone in Linear. Absent: None, a move is held as before. Malformed: None too, and
    ``linear-sync`` refuses to run (:func:`person_lists_refusal`)."""
    return _linear_users(entry, PERSON_MOVES_KEY)


PERSON_RELATIONS_KEY = "person_relations"


def person_relations(entry: Any) -> Optional[tuple]:
    """t_51c4e13b: ``kanban.linear.boards.<slug>.person_relations``, the Linear user ids whose 'blocked by' relations
    ``linear-sync`` takes over as kanban links, as a sorted tuple. Present (possibly empty): every other such relation
    is answered with a comment and removed in Linear. Absent: None, relations are only read before a claim. Malformed:
    None too, and ``linear-sync`` refuses to run (:func:`person_lists_refusal`)."""
    return _linear_users(entry, PERSON_RELATIONS_KEY)


def person_lists_refusal(board: str) -> str:
    """Why ``person_moves`` or ``person_relations`` in the board owner's config for ``board`` cannot be used, led by the
    key; '' = absent or usable."""
    entry = linear_board_entry(_board_owner_kanban_section(), board)
    for key in (PERSON_MOVES_KEY, PERSON_RELATIONS_KEY) if isinstance(entry, dict) else ():
        if key in entry and _linear_users(entry, key) is None:
            return f"{key} must be a list of Linear user ids"
        # the send filter of a synthetic-text board keeps every answer local: the person would never be told why
        if key in entry and not real_text_approved(entry):
            return f"{key} requires an approved real_text"
    return ""


def intake_creators(entry: Any) -> Optional[tuple]:
    """t_4cc00b6b: ``kanban.linear.boards.<slug>.intake_creators``, the Linear user ids whose issues ``linear-sync``
    admits to ``triage``, as a sorted tuple. Present (a list of user-id strings, possibly empty) turns native intake
    on: every issue a person creates in the team becomes one card, staged unless its creator is listed. Absent or
    malformed: None, native intake off (``linear-sync`` refuses a malformed list when it enrols)."""
    return _linear_users(entry, INTAKE_KEY)


INTAKE_SCOPE_KEY, DEDICATED_TEAM = "intake_scope", "dedicated-team"


def intake_scope_hold(board: str, entry: Any, section: Any = None) -> Optional[str]:
    """t_4cc00b6b: why an issue a person created in ``entry``'s team cannot be scoped to ``board`` (an unmarked issue
    names no board): the entry does not write exactly ``intake_scope: dedicated-team``, or another
    ``kanban.linear.boards`` entry of the board owner's config names the same team. None: the team is proven this
    board's. ``section``: the owner's ``kanban`` section (read here when None); unreadable is a hold."""
    if not isinstance(entry, dict) or entry.get(INTAKE_SCOPE_KEY) != DEDICATED_TEAM:
        return f"scope_unproven: set kanban.linear.boards.{board}.{INTAKE_SCOPE_KEY}: {DEDICATED_TEAM}"
    try:
        section = _board_owner_kanban_section() if section is None else section
    except Exception:
        return "scope_unproven: the board owner's config is unreadable"
    linear = section.get("linear") if isinstance(section, dict) else None
    boards = linear.get("boards") if isinstance(linear, dict) else None
    others = sorted(str(slug) for slug, e in (boards or {}).items()
                    if slug != board and isinstance(e, dict) and e.get("team_id") == entry.get("team_id"))
    return f"team_shared: team also configured for board(s) {', '.join(others)}" if others else None


MORATORIUM_INTAKE_KEY = "moratorium_intake"
_MORATORIUM_INTAKE_PINS = ("workspace_id", "team_id", "namespace", "board", "creator")


def moratorium_intake_creator(board: str, entry: Any, section: Any = None) -> Optional[str]:
    """t_b4f6da79 (Ace Q6 A, Discord 1584637301349416984): the ONE Linear user id whose verified-human native issues
    on ``board`` may mint while the mint moratorium refuses ``linear-intake``. Default off (None). On only when
    ``kanban.linear.boards.<board>.moratorium_intake`` is a separate approval of exactly ``workspace_id``,
    ``team_id``, ``namespace``, ``board`` and ``creator`` (strings), every pin equal to this entry and slug, the
    entry's ``intake_creators`` is exactly ``[creator]`` and the team is proven dedicated to this board
    (:func:`intake_scope_hold` None). Anything else: None, no exception. Read from the board owner's config only."""
    appr = entry.get(MORATORIUM_INTAKE_KEY) if isinstance(entry, dict) else None
    if not isinstance(appr, dict) or set(appr) != set(_MORATORIUM_INTAKE_PINS):
        return None
    if not all(isinstance(appr[k], str) and appr[k] for k in _MORATORIUM_INTAKE_PINS):
        return None
    if appr["board"] != board or any(appr[k] != entry.get(k) for k in ("workspace_id", "team_id", "namespace")):
        return None
    if not _LINEAR_USER.fullmatch(appr["creator"]) or intake_creators(entry) != (appr["creator"],):
        return None
    return appr["creator"] if intake_scope_hold(board, entry, section) is None else None


def _linear_entry(section: dict, board: str, *, strict: bool = False) -> Optional[dict]:
    entry = linear_board_entry(section, board)
    try:
        large = large_enrollment(entry)
        checkpoint = recovery_checkpoint(entry)
        texts = withheld_texts(entry)
        as_of = checkpoint_as_of(entry)
        continues = reenrol_continues(entry)
        drift = drift_check(entry)
        masked = masked_texts(entry)
        merges, follows = person_edits(entry), person_comments(entry)
        parts = comment_parts(entry)
    except ValueError:
        if strict:
            raise
        return None
    if not isinstance(entry, dict) or not all(isinstance(entry.get(k), str) and entry[k] for k in LINEAR_KEYS):
        return None
    creators, movers, relators = intake_creators(entry), person_moves(entry), person_relations(entry)
    pinned = moratorium_intake_creator(board, entry, section) if creators is not None else None
    if (MORATORIUM_INTAKE_KEY in entry and pinned is None
            and moratorium_intake_creator(board, entry, {}) is not None):
        # Valid local pins, but another board shares the team. Sync bound records only.
        creators = None
    elif MORATORIUM_INTAKE_KEY in entry and pinned is None:
        # Never downgrade an invalid human-only policy to ordinary native intake.
        if strict:
            raise ValueError("moratorium_intake must pin the dedicated board and its sole creator")
        return None
    return ({k: entry[k] for k in LINEAR_KEYS} | ({"real_text": True} if real_text_approved(entry) else {})
            | ({"send": SEND_DEFERRED} if send_deferred(entry) else {})
            | ({ATTRIBUTION_KEY: True} if comment_attribution_approved(entry) else {})
            | ({LIVE_PANEL_KEY: True} if live_panel_approved(entry) else {})
            | ({CHECKPOINT_KEY: True} if checkpoint else {})
            | ({WITHHELD_TEXTS_KEY: True} if texts else {})
            | ({AS_OF_KEY: True} if as_of else {})
            | ({PARTS_KEY: True} if parts else {})
            | ({REENROL_KEY: True} if continues else {})
            | ({DRIFT_CHECK_KEY: True} if drift else {})
            | ({MASKED_TEXTS_KEY: True} if masked else {})
            | {k: entry[k] for k in HISTORY_KEYS if k in entry}
            | ({PERSON_EDITS_KEY: True} if merges else {})
            | ({PERSON_COMMENTS_KEY: True} if follows else {})
            | ({ENROLLMENT_PROFILE_KEY: entry[ENROLLMENT_PROFILE_KEY]} if large else {})
            | ({INTAKE_KEY: creators} if creators is not None else {})
            | ({PERSON_MOVES_KEY: movers} if movers is not None else {})
            | ({PERSON_RELATIONS_KEY: relators} if relators is not None else {})
            | ({MORATORIUM_INTAKE_KEY: pinned} if MORATORIUM_INTAKE_KEY in entry else {})
            | ({INTAKE_SCOPE_KEY: DEDICATED_TEAM} if entry.get(INTAKE_SCOPE_KEY) == DEDICATED_TEAM else {}))


def linear_enrollment(board: Optional[str], *, strict: bool = False) -> Optional[dict]:
    """``kanban.linear.boards.<board>`` when the board's effective backend is ``linear``, else None. Invalid opt-ins raise only with ``strict``;
    skips :func:`resolve_backend`'s profile-file diagnosis (a verb or tick calls this)."""
    from hermes_cli import kanban_db as kb

    try:
        slug = kb._normalize_board_slug(board) or kb.DEFAULT_BOARD
        section = _board_owner_kanban_section()
    except Exception:
        return None
    return _linear_entry(section, slug, strict=strict) if _entry(section, slug) == (SET, LINEAR) else None


def resolve_backend(board: Optional[str]) -> BackendSetting:
    """Resolve ``kanban.backend.boards.<board>`` from the board owner's config; never raises."""
    from hermes_cli import kanban_db as kb

    try:
        slug = kb._normalize_board_slug(board) or kb.DEFAULT_BOARD
    except ValueError:
        return BackendSetting(str(board), DEFAULT_BACKEND, INVALID_BOARD)
    try:
        section = _board_owner_kanban_section()
    except Exception:
        return BackendSetting(slug, DEFAULT_BACKEND, UNREADABLE)
    status, requested = _entry(section, slug)
    if status == MISSING and _profile_writes_backend():
        status = PROFILE_ONLY
    linear = _linear_entry(section, slug) if status == SET and requested == LINEAR else None
    if status == SET and requested == LINEAR and linear is None:
        status = LINEAR_UNCONFIGURED
    backend = requested if status == SET else DEFAULT_BACKEND
    return BackendSetting(slug, backend, status, requested, linear)
