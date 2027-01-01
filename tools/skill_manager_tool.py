#!/usr/bin/env python3
"""Skill Manager Tool — agent-managed skill creation & editing.

Skills are the agent's procedural memory (narrow "how to do X"; MEMORY.md/USER.md are
broad, declarative). New skills land in ~/.hermes/skills/ (or ``skills.create_dir``);
existing skills (bundled, hub, user) are modified in place. Layout:
``<skills>/[category/]<skill>/SKILL.md`` + optional ``references/ templates/ scripts/ assets/``.
"""

from hermes_cli.skill_catalog import provenance

import contextvars as _ctxvars
import hashlib
import json
from contextlib import ExitStack, nullcontext, suppress
import logging
import os
import re
import shutil
import threading
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import hermes_yaml as yaml

from utils import atomic_write_text, is_truthy_value
from hermes_constants import get_default_hermes_root, get_hermes_home
from hermes_cli.config import cfg_get
from agent import skill_utils
from agent.skill_utils import (
    extract_skill_description,
    get_skill_desc_limit,
    is_excluded_skill_path,
    is_skill_description_truncated_for_prompt,
    iter_skill_index_files,
    parse_frontmatter as _parse_frontmatter,
    SKILL_PROMPT_DESC_LIMIT)
from tools.skill_manager_guards import (
    _background_review_delete_guard, _background_review_preflight, _background_review_read_before_write_guard,
    _background_review_write_guard, _containing_skills_root, _curator_consolidation_delete_guard,
    _curator_remove_file_carry_guard, _entry_point_remove_guard, _is_path_redirect, _pinned_guard,
    _validate_delete_target, _is_background_review, _refusal as _err)
from tools.skill_manager_batch import (
    _PATCH_EITHER_OR, _PATCH_NEEDS_NEW_STRING, _PATCH_NEEDS_OLD_STRING, _op_shape_error,
    _provider_changed, _provider_claim, _skill_manage_batch)
from tools.skill_manager_scan import (
    _background_origin, _introduced_findings, _replaying_background_write, _scan_baseline)
from tools.skills_guard import scan_skill, should_allow_install, format_scan_report
from tools.skills_tool import _declared_skill_name, _skills_dir
from tools.skill_name_index import table_for
from tools.skill_usage import _held_locks, skill_file_lock
from utils.files import file_signature

logger = logging.getLogger(__name__)

# Root of the shared-skills lookup only (_shared_skills_root); the profile's own dir is _skills_dir().
HERMES_HOME = get_hermes_home()


def _guard_agent_created_enabled() -> bool:
    """skills.guard_agent_created (default False): opt-in — terminal() runs the same code ungated."""
    try:
        from hermes_cli.config import load_config
        return is_truthy_value(cfg_get(load_config(), "skills", "guard_agent_created"), default=False)
    except Exception:
        return False


def _scan_required() -> bool:
    """Opt-in for foreground writes, always on for the background-review fork: the fork's whitelist
    is memory+skills, so the terminal() rationale for the opt-in does not apply to it."""
    return _guard_agent_created_enabled() or _background_origin()


def _security_scan_skill(skill_dir: Path, baseline: Optional[Counter] = None,
                         files: Optional[list[Path]] = None) -> Optional[str]:
    """Post-write scan; error string if blocked, else None. An "ask" verdict
    (dangerous findings) is surfaced as an error so the agent can retry without them.
    With a *baseline* (taken over *files*), only findings absent from it count."""
    if not _scan_required():
        return None
    try:
        result = scan_skill(skill_dir, source="agent-created", files=files)
        if baseline is not None:
            result = _introduced_findings(skill_dir, result, baseline)
        allowed, reason = should_allow_install(result)
        if allowed is None:
            logger.warning("Agent-created skill blocked (dangerous findings): %s", reason)
        if allowed is not True:
            return f"Security scan blocked this skill ({reason}):\n{format_scan_report(result)}"
    except Exception as e:  # a required scan that cannot finish must not allow the write
        logger.warning("Security scan failed for %s: %s", skill_dir, e, exc_info=True)
        return f"Security scan could not complete, so this skill was blocked: {e}"
    return None


def _skill_lock_path(name: str) -> Path:
    """Per-skill lock file under ``<skills>/.locks/`` (same idiom as the usage ledger's
    ``.usage.json.lock``), never inside the skill dir so delete/recreate cannot unlink it under a
    waiting writer. Keyed by a digest of the basename so ``foo`` and ``category/foo`` share one
    lock and no name can hit a filesystem limit (callers validate the basename first)."""
    digest = hashlib.sha256(Path(name).name.encode("utf-8", "surrogatepass")).hexdigest()
    return _skills_dir() / ".locks" / f"{digest}.lock"


def _skill_target_lock_path(name: str) -> Optional[Path]:
    """Lock keyed on an existing skill dir's real path under the shared Hermes root, so profiles
    whose skills roots symlink one shared skill serialize on it. None for a not-yet-created skill."""
    try:
        found = _find_write_target(name)  # an unmounted shared-library skill serializes across profiles too
        real = os.path.normcase(os.path.realpath(found["path"])) if found else None
    except (OSError, ValueError):
        return None
    if real is None:
        return None
    digest = hashlib.sha256(real.encode("utf-8", "surrogatepass")).hexdigest()
    return get_default_hermes_root() / "skills" / ".locks" / "targets" / f"{digest}.lock"


def _skill_mutation_lock(name: str):
    """Exclusive lock held across one skill's whole read-modify-write; thread-re-entrant."""
    return _skill_mutation_locks([name])


def _skill_mutation_locks(names):
    """Every lock of an atomic batch: name locks, then resolved-target locks, each in one stable
    path order (deadlock-free across batches). A re-entered name lock means an outer frame (the
    batch) already holds this skill's target lock, so it is not looked up again.

    The full walk that finds the targets runs here, under the name locks; the call's memo keeps it for
    the ledger and the handler. Nothing looked up before the lock is reused under it. When a target
    changed or moved while this call waited for its lock, the names are looked up again; if that gives
    a skill whose lock is not held, the target locks are released and taken anew."""
    held = getattr(_held_locks, "paths", set())
    name_locks = {n: _skill_lock_path(n) for n in names}
    fresh = [n for n, p in name_locks.items() if p not in held]
    memo = _open_memo()
    with ExitStack() as stack:
        for lock_path in sorted(set(name_locks.values())):
            stack.enter_context(skill_file_lock(lock_path))
        if fresh and memo is not None:
            memo.clear()
            memo.walk_only = True
            stack.callback(setattr, memo, "walk_only", False)

        def find_targets():
            return {t for n in fresh if (t := _skill_target_lock_path(n))}

        targets = find_targets()
        while True:
            before = _memo_signatures(memo)
            with ExitStack() as target_locks:
                for lock_path in sorted(targets):
                    target_locks.enter_context(skill_file_lock(lock_path))
                # A skill in an unmounted shared group is in no memo answer: compare the targets as well.
                if memo is not None and (_memo_signatures(memo) != before or find_targets() != targets):
                    memo.clear()
                    if not (found := find_targets()) <= targets:
                        targets = found
                        continue
                stack.push(target_locks.pop_all())
                return stack.pop_all()


def _remove_file_carry_fence():
    """Skills-root-wide lock for background curator remove_file (no-op in the foreground)."""
    if not _is_background_review():
        return nullcontext()
    return skill_file_lock(_skills_dir() / ".locks" / "remove-file-carry.lock")


MAX_NAME_LENGTH = 64
MAX_DESCRIPTION_LENGTH = 1024
MAX_SKILL_CONTENT_CHARS = 100_000   # ~36k tokens at 2.75 chars/token
MAX_SKILL_FILE_BYTES = 1_048_576    # 1 MiB per supporting file
VALID_NAME_RE = re.compile(r'^[a-z0-9][a-z0-9._-]*$')  # filesystem-safe, URL-friendly
# sites/: browser-access site cards (sites/<domain>/SITE.md) that agents update after a browser task.
# The exec-tier refusal is by path tier, not by subdir, so this adds no code-write path.
ALLOWED_SUBDIRS = {"references", "templates", "scripts", "assets", "sites"}  # for write_file/remove_file/patch
_FRONTMATTER_END_RE = re.compile(r'\n---\s*\n')
_NAME_RULE = "Use lowercase letters, numbers, hyphens, dots, and underscores."


# --- Validation helpers -------------------------------------------------------

def _check_identifier(value: str, label: str, invalid: str) -> Optional[str]:
    if len(value) > MAX_NAME_LENGTH:
        return f"{label} exceeds {MAX_NAME_LENGTH} characters."
    # fullmatch, not match: `$` accepts a trailing newline (fork AC10, "foo\n" is not a name).
    return None if VALID_NAME_RE.fullmatch(value) else invalid


def _validate_name(name: str) -> Optional[str]:
    if not name:
        return "Skill name is required."
    return _check_identifier(
        name, "Skill name", f"Invalid skill name '{name}'. {_NAME_RULE} Must start with a letter or digit.")


def _validate_category(category: Optional[str]) -> Optional[str]:
    if category is None or (isinstance(category, str) and not category.strip()):
        return None
    if not isinstance(category, str):
        return "Category must be a string."
    category = category.strip()
    invalid = (f"Invalid category '{category}'. {_NAME_RULE} "
               "Categories must be a single directory name.")
    if "/" in category or "\\" in category:
        return invalid
    return _check_identifier(category, "Category", invalid)


def _validate_frontmatter(content: str) -> Optional[str]:
    """Validate frontmatter (name + description) and a non-empty body."""
    if not content.strip():
        return "Content cannot be empty."
    content = content.lstrip("\ufeff")  # tolerate a Windows UTF-8 BOM
    if not content.startswith("---"):
        return "SKILL.md must start with YAML frontmatter (---). See existing skills for format."
    end_match = _FRONTMATTER_END_RE.search(content[3:])
    if not end_match:
        return "SKILL.md frontmatter is not closed. Ensure you have a closing '---' line."
    try:
        parsed = yaml.safe_load(content[3:end_match.start() + 3])
    except yaml.YAMLError as e:
        return f"YAML frontmatter parse error: {e}"
    if not isinstance(parsed, dict):
        return "Frontmatter must be a YAML mapping (key: value pairs)."
    for field in ("name", "description"):
        if field not in parsed:
            return f"Frontmatter must include '{field}' field."
    desc = str(parsed["description"])
    if len(desc) > MAX_DESCRIPTION_LENGTH:
        return f"Description exceeds {MAX_DESCRIPTION_LENGTH} characters."
    if not content[end_match.end() + 3:].strip():
        return "SKILL.md must have content after the frontmatter (instructions, procedures, etc.)."
    return None


def _description_budget_error(content: str, before: Optional[str] = None) -> Optional[str]:
    """A description written by this call (a create, or an edit/patch that changes it from the one in
    ``before``) must fit get_skill_desc_limit(), the width the skill index shows. An unchanged legacy
    over-limit description stays editable: a body patch must not be blocked by an old frontmatter."""
    desc = _description_of(content) or ""
    limit = get_skill_desc_limit()
    if len(desc) <= limit or (before is not None and desc == _description_of(before)):
        return None
    return (
        f"Description is {len(desc)} chars; a skill description must fit the "
        f"{limit}-char skill index (one sentence, trigger first, ends with a "
        f"period, without repeating the category name). The index clips anything longer. "
        f"Move detail into the skill body.")


def _validate_content_size(content: str, label: str = "SKILL.md") -> Optional[str]:
    if len(content) > MAX_SKILL_CONTENT_CHARS:
        return (
            f"{label} content is {len(content):,} characters (limit: {MAX_SKILL_CONTENT_CHARS:,}). "
            f"Consider splitting into a smaller SKILL.md with supporting files in references/ "
            f"or templates/.")
    return None


def _description_of(content: Optional[str]) -> Optional[str]:
    """Normalized frontmatter description of a SKILL.md text; None when absent or unparseable."""
    with suppress(Exception):
        return str(_parse_frontmatter(content or "")[0]["description"]).strip().strip("'\"")
    return None


def _description_preview(content: str) -> str:
    """First 120 chars of the frontmatter description; '' on any failure."""
    with suppress(Exception):
        fm_end = _FRONTMATTER_END_RE.search(content[3:])
        if fm_end:
            return str(yaml.safe_load(content[3:fm_end.start() + 3]).get("description", ""))[:120]
    return ""


class SkillCreateError(ValueError):
    """Raised when a skill create cannot resolve a valid destination directory.

    Carries an actionable message (e.g. the valid shared-group list) that the
    caller surfaces verbatim to the agent so it can retry with a real group.
    """


def _shared_skills_root() -> Path:
    """The git-backed shared-skills tree (top-level Hermes root, profile-safe).

    The shared tree lives at the ROOT Hermes home (``<root>/skills-shared``) and is shared by
    every profile — it is NOT per-profile. A specialist gateway runs with
    ``HERMES_HOME=<root>/profiles/<name>``, so a home-relative resolution pointed at a
    nonexistent ``profiles/<name>/skills-shared`` and every create from a non-default profile
    hard-errored ("category 'X' is not a shared group … (none found)"). Root derivation mirrors
    ``hermes_constants.get_default_hermes_root``'s profile rule applied to the module ``HERMES_HOME``
    (so the established test seam — patching the module global — keeps working): when the
    home's immediate parent dir is named ``profiles``, the root is the grandparent. Fail-open:
    any error falls back to the home-relative path (never crash a create over root discovery).
    """
    try:
        home = HERMES_HOME
        if home.parent.name == "profiles":
            return home.parent.parent / "skills-shared"
        return home / "skills-shared"
    except Exception:
        return HERMES_HOME / "skills-shared"


def _valid_shared_groups() -> list[str]:
    """Live subdirs of skills-shared/ that are real groups (self-maintaining: reads the directory;
    reuses the index's EXCLUDED_SKILL_DIRS so a dir the indexer ignores can never be a group)."""
    shared = _shared_skills_root()
    if not shared.is_dir():
        return []
    try:
        from agent.skill_utils import EXCLUDED_SKILL_DIRS
        excluded = set(EXCLUDED_SKILL_DIRS)
    except Exception:
        excluded = {".git", ".archive", ".hub", "__pycache__"}
    groups = []
    try:
        for d in shared.iterdir():
            if not d.is_dir() or d.name.startswith(".") or d.name in excluded:
                continue
            groups.append(d.name)
    except OSError:
        return []
    return sorted(groups)


def _author_to_shared_setting() -> Optional[bool]:
    """``skills.author_to_shared`` from config: True/False when set, None when unset
    (caller auto-detects). Behavioral setting → config.yaml (never an env var)."""
    try:
        from hermes_cli.config import load_config
        raw = cfg_get(load_config(), "skills", "author_to_shared")
        if raw is None:
            return None
        return is_truthy_value(raw, default=False)
    except Exception:
        return None


def _shared_authoring_enabled() -> bool:
    """Author new skills into skills-shared/ by default? Explicit config wins; otherwise enabled
    iff a skills-shared tree exists (a vanilla Hermes user has none → legacy-local, upstream-safe)."""
    setting = _author_to_shared_setting()
    if setting is not None:
        return setting
    return _shared_skills_root().is_dir()


def _invalid_group_msg(category: Optional[str], groups: list[str]) -> str:
    grouplist = ", ".join(groups) if groups else "(none found under skills-shared/)"
    if not category:
        return (
            "A shared group is required when authoring into the git-backed "
            f"skills-shared/ tree. Pass category=<group>, one of: {grouplist}. "
            "See the skill-hygiene skill for which group a skill belongs in, or "
            "pass local=true to author a single-agent skill into the local tree."
        )
    return (
        f"category '{category}' is not a shared group. Pick one of: {grouplist}. "
        "See the skill-hygiene skill for which group a skill belongs in, or pass "
        "local=true to author a single-agent skill into the local tree."
    )


def _resolve_skill_dir(name: str, category: str = None, *, local: bool = False) -> Path:
    """New-skill dir. Two modes (fork #122/#717):

    * shared (default when a skills-shared/ tree exists and not ``local``): the git-backed
      ``<root>/skills-shared/<group>/<name>/``; ``category`` is REQUIRED and validated against
      the live group set (raises :class:`SkillCreateError` listing the valid groups otherwise).
    * legacy local (``local=True``, or no skills-shared/ tree): ``SKILLS_DIR/<category>/<name>/``,
      honoring upstream's ``skills.create_dir`` when configured.

    ``name`` is already validated by ``_validate_name`` before this is called.
    """
    if local or not _shared_authoring_enabled():
        base = _skills_dir()
        try:
            from agent.skill_utils import get_skill_create_dir
            base = get_skill_create_dir() or base
        except Exception:
            logger.debug("skills.create_dir lookup failed", exc_info=True)
        return base / (category or "") / name
    groups = _valid_shared_groups()
    if not category or category not in groups:
        raise SkillCreateError(_invalid_group_msg(category, groups))
    return _shared_skills_root() / category / name


def _is_within(path: Path, root: Path) -> bool:
    """True if ``path`` is inside ``root`` (best-effort, no resolve required)."""
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _active_profile_name() -> str:
    """Best-effort active profile name for the local-skill allowlist key ('default' for the
    top-level tree)."""
    try:
        from agent.file_safety import _resolve_active_profile_name
        return _resolve_active_profile_name() or "default"
    except Exception:
        return "default"


def _record_create_metric(name: str, category: Optional[str], *, shared: bool) -> None:
    """Best-effort success-path observability for skill creates (``skill_usage.
    record_create_destination``): 'prevention works' stays distinguishable from 'nobody created
    skills', and a creeping local-create bypass is visible. Never breaks the create."""
    try:
        from tools import skill_usage
        recorder = getattr(skill_usage, "record_create_destination", None)
        if callable(recorder):
            recorder(name, category=category, shared=shared, profile=_active_profile_name())
    except Exception:
        logger.debug("create-destination metric failed for %s", name, exc_info=True)


def _find_existing_skill_anywhere(name: str) -> Optional[dict[str, Any]]:
    """Existence check for CREATE — scans the WHOLE shared tree, not just subscribed groups (#717).

    ``_find_skill``'s scan set answers "which skill would I load" and is deliberately narrow; it
    is the WRONG set for "does this name already exist": a create into an UNSUBSCRIBED shared
    group is invisible to it, so a second create of the same name succeeded silently (measured:
    13 of 27 shared groups / 94 skills were blind). Returns ``{"path": Path}`` or None.
    """
    existing = _find_skill(name)
    if existing:
        return existing
    shared_root = _shared_skills_root()
    try:
        if not shared_root.is_dir():
            return None
    except OSError:
        return None
    try:
        from agent.skill_utils import is_excluded_skill_path
    except Exception:  # pragma: no cover - import guard
        return None
    for group in _valid_shared_groups():
        try:
            candidate = shared_root / group / name / "SKILL.md"
            if candidate.is_file() and not is_excluded_skill_path(candidate):
                return {"path": candidate.parent}
        except OSError:
            continue
    return None


# Ops that may reach a skill in a shared group this profile does not mount. Not delete, not
# create (create already scans every group), and nothing about which skills a profile LOADS.
_LIBRARY_WRITE_ACTIONS = frozenset({"edit", "patch", "write_file", "remove_file"})


def find_library_skill(name: str) -> tuple[Optional[Path], Optional[str]]:
    """Look ``name`` up in the WHOLE shared library (``skills-shared/<group>/<name>/``), mounted
    or not -> ``(skill_dir, None)`` | ``(None, error)`` when ambiguous | ``(None, None)``.

    The fallback for ops on a skill the profile's own dirs do not hold: skills-shared is a
    library, not a loadout. A bare name with matches in more than one group refuses and lists
    each ``<group>/<name>``; that qualified form names exactly one."""
    shared = _shared_skills_root()
    try:
        if not shared.is_dir():
            return None, None
    except OSError:
        return None, None
    parts = name.replace("\\", "/").split("/")
    bare = parts[-1]
    if len(parts) > 2 or _validate_name(bare):
        return None, None
    # `_`-prefixed dirs (_bindings, _registry) are tree plumbing, not skill groups.
    groups = [g for g in _valid_shared_groups()
              if not g.startswith("_") and (len(parts) == 1 or g == parts[0])]
    from agent.skill_utils import is_excluded_skill_path
    shared_r = shared.resolve()
    hits = []
    for group in groups:
        skill_md = shared / group / bare / "SKILL.md"
        with suppress(OSError, ValueError):
            # resolve(): a symlinked package or SKILL.md must not lead out of the library.
            if (skill_md.is_file() and not is_excluded_skill_path(skill_md)
                    and skill_md.resolve().is_relative_to(shared_r)
                    and skill_md.parent.resolve().is_relative_to(shared_r)):
                hits.append((group, skill_md.parent))
    if len(hits) > 1:
        qualified = ", ".join(f"'{g}/{bare}'" for g, _ in hits)
        return None, (f"Skill '{name}' is in {len(hits)} shared groups: {qualified}. Refusing to "
                      "guess; pass the qualified name '<group>/<name>'.")
    return (hits[0][1], None) if hits else (None, None)


def _find_write_target(name: str) -> Optional[dict[str, Any]]:
    """``_find_skill``, then an unambiguous shared-library hit: the skill a library-reaching op
    would write (batch snapshot/rollback and the audit ledger must see the same dir)."""
    if existing := _find_skill(name):
        return existing
    if _is_background_review():  # same rule as _locate_for_write: the fork never touches an unmounted package
        return None
    skill_dir, _ambiguous = find_library_skill(name)
    return {"path": skill_dir} if skill_dir is not None else None


def _iter_skill_dirs(root: Path):
    """Skill dirs under *root* using the index's own walk so symlinked skills stay editable."""
    for skill_md in iter_skill_index_files(root, "SKILL.md"):
        if not is_excluded_skill_path(skill_md):
            yield skill_md.parent


def _read_frontmatter_name(skill_md: Path) -> Optional[str]:
    """Read a SKILL.md's frontmatter ``name:`` — the name skills_list displays.

    Fail-quiet on unreadable files: the fallback lookup in ``_find_skill``
    must never break the directory-name match, and an unreadable SKILL.md
    simply has no second name to offer. The value is truncated with the
    same ``MAX_NAME_LENGTH`` budget skills_list applies when displaying it.
    An unchanged file is not read again (skill_view's own memo).
    """
    name = _declared_skill_name(skill_md)
    return name[:MAX_NAME_LENGTH] if isinstance(name, str) else None


def _discover_skill(name: str, walked: Optional[dict[Path, list[Path]]] = None) -> Optional[dict[str, Any]]:
    """Find a skill (local skills dir, then skills.external_dirs) -> ``{"path": Path}`` | None.

    Accepts the bare dir name (``axolotl``; matches category-nested skills too) and the
    categorized relative path (``mlops/axolotl``) — the two forms skill_view resolves. The
    categorized form matches RELATIVE to the local root only (relative_to raises for external dirs).

    As a last resort the frontmatter ``name:`` is matched too, so the name ``skills list``
    and the dashboard display (frontmatter name wins over the directory name there)
    resolves everywhere instead of failing with a misleading "not found in active
    profile" error when the two names diverge. Directory-name matches keep priority —
    a frontmatter match is only considered after the whole scan found no
    directory/categorized match, so one skill's frontmatter cannot shadow another
    skill's directory. A display name held by two or more distinct skills resolves to
    nothing: like skill_view's same-tier collision refusal, refusing to guess beats
    silently mutating the wrong skill; the directory name still resolves.

    *walked* (skills dir -> its skill dirs) is read, and filled, instead of walking a dir twice."""
    from agent.skill_utils import get_all_skills_dirs
    local_root = None
    if "/" in name or "\\" in name:
        try:
            local_root = _skills_dir().resolve()
        except OSError:
            logger.debug(
                "skills dir resolve failed; categorized lookups fall back to the unresolved path",
                exc_info=True)
            local_root = _skills_dir()
    display_matches: list[Path] = []
    seen_display: set = set()
    for skills_dir in get_all_skills_dirs():
        if not skills_dir.exists():
            continue
        is_local = False
        if local_root is not None:
            try:
                is_local = skills_dir.resolve() == local_root
            except OSError:
                is_local = skills_dir == local_root
        if walked is None:
            skill_dirs = _iter_skill_dirs(skills_dir)
        elif (skill_dirs := walked.get(skills_dir)) is None:
            skill_dirs = walked[skills_dir] = list(_iter_skill_dirs(skills_dir))
        for skill_dir in skill_dirs:
            if skill_dir.name == name:
                return {"path": skill_dir}
            if local_root is not None and (
                (is_local and skill_dir.relative_to(skills_dir).as_posix() == name)
                or ((resolved := skill_dir.resolve()).is_relative_to(local_root)
                    and resolved.relative_to(local_root).as_posix() == name)  # POSIX form
            ):
                return {"path": skill_dir}
            if _read_frontmatter_name(skill_dir / "SKILL.md") == name:
                key = skill_dir / "SKILL.md"
                with suppress(Exception):
                    key = key.resolve()
                if key not in seen_display:
                    seen_display.add(key)
                    display_matches.append(skill_dir)
    if len(display_matches) == 1:
        return {"path": display_matches[0]}
    if display_matches:
        logger.warning(
            "Skill display name '%s' is ambiguous (%d skills claim it: %s) — refusing to guess; "
            "resolve it by directory name instead",
            name, len(display_matches), "; ".join(str(p) for p in display_matches))
    return None


class _OperationMemo(dict):
    """name -> discovery answer for ONE public skill_manage call, owned by the calling thread, and the
    folder walk behind those answers (``walked``), so a second name costs no second walk."""
    __slots__ = ("closed", "guessed", "thread", "walk_only", "walked")

    def __init__(self):
        super().__init__()
        self.thread, self.closed = threading.get_ident(), False
        self.walk_only = False  # the skill locks are held, or a guess was refused: no more table answers
        self.guessed = False  # the name table answered something before the lock
        self.walked: dict[Path, list[Path]] = {}

    def clear(self):
        super().clear()
        self.walked.clear()


# A context copied into another thread carries the memo object along;
# the owner/closed check keeps it from answering there or after its call has returned.
_SKILL_OPERATION_MEMO = _ctxvars.ContextVar("skill_operation_memo", default=None)


def _open_memo() -> Optional[_OperationMemo]:
    """The memo of the skill_manage call running on this thread, if any."""
    memo = _SKILL_OPERATION_MEMO.get()
    return None if memo is None or memo.closed or memo.thread != threading.get_ident() else memo


def _memo_signatures(memo: Optional[_OperationMemo]) -> dict:
    """What identifies the SKILL.md behind each remembered answer right now."""
    def signature(found):
        with suppress(OSError):
            return file_signature(os.stat(found["path"] / "SKILL.md"))
        return None
    return {name: signature(found) for name, found in (memo or {}).items() if found}


def _find_skill(name: str) -> Optional[dict[str, Any]]:
    """``_discover_skill`` with a per-call memo: one public skill_manage call resolves a name in
    preflight, ledger capture and the handler. The memo is emptied on entering the
    per-skill mutation lock (so nothing taken before the lock is reused under it), after the
    handler (a mutation can change which copy wins for ANY name)
    and never outlives the call, so no answer is reused across calls, threads or sessions.

    Before the lock the skill name table may answer (the preflight, repeated under the lock); once the
    lock is held only a full walk does. A batch op's name stays the dir that walk found for it."""
    memo = _open_memo()
    if memo is None:
        return _discover_skill(name)
    pinned = (_BATCH_SKILL_DIRS.get() or {}).get(name)
    if pinned is not None and (pinned / "SKILL.md").is_file():
        return {"path": pinned}
    if name not in memo:
        if not memo.walk_only and (guess := _table_guess(name)) is not None:
            memo.guessed = True
            return {"path": guess}
        memo[name] = _discover_skill(name, memo.walked)
    return memo[name]


def _table_guess(name: str) -> Optional[Path]:
    """The dir the name table gives for a bare *name*; None when it cannot tell."""
    table = None if "/" in name else table_for(name, skill_utils.get_all_skills_dirs())
    return table.directory(name) if table is not None else None


def _drop_table_guess() -> bool:
    """True when the name table answered something in this call; from now on only the full walk does.
    ``guessed`` stays set, so skill_manage still repeats the preflight once it holds the locks."""
    memo = _open_memo()
    if memo is None or not memo.guessed:
        return False
    memo.walk_only = True
    return True


def _clear_skill_memo() -> None:
    if (memo := _SKILL_OPERATION_MEMO.get()) is not None:
        memo.clear()


def _find_skill_in_other_profiles(name: str) -> list[tuple[str, Path]]:
    """``(profile, skill_dir)`` pairs for OTHER profiles holding ``name`` (so the not-found
    error can explain a wrong-profile mistake). Fail-quiet."""
    matches: list[tuple[str, Path]] = []
    try:
        from hermes_constants import get_default_hermes_root
        root = get_default_hermes_root()
    except Exception:
        return matches
    _active = _skills_dir()
    active_dir = _active.resolve() if _active.exists() else _active
    # Every profile's skills dir EXCEPT the active one (already searched). A candidate whose
    # path cannot be resolved is skipped (not a fatal error); is_dir() checks stay unguarded.
    candidates: list[tuple[str, Path]] = []
    with suppress(OSError, RuntimeError):
        if (root / "skills").resolve() != active_dir:
            candidates.append(("default", root / "skills"))
    if (root / "profiles").is_dir():
        with suppress(OSError):
            for entry in (root / "profiles").iterdir():
                if not entry.is_dir():
                    continue
                try:
                    if (entry / "skills").resolve() == active_dir:
                        continue
                except (OSError, RuntimeError):
                    continue
                candidates.append((entry.name, entry / "skills"))
    for profile_name, skills_dir in candidates:
        if not skills_dir.is_dir():
            continue
        with suppress(OSError):
            hit = next((d for d in _iter_skill_dirs(skills_dir) if d.name == name), None)
            if hit is not None:
                matches.append((profile_name, hit))  # one match per profile is enough
    return matches


def _skill_not_found_error(name: str, suffix: str = "") -> str:
    """Not-found error naming other profiles that hold the skill, plus ``suffix``."""
    from agent.file_safety import _resolve_active_profile_name
    base = f"Skill '{name}' not found in active profile '{_resolve_active_profile_name()}'."
    others = _find_skill_in_other_profiles(name)
    if len(others) == 1:
        other_profile, other_path = others[0]
        base += (
            f" A skill by that name exists in profile '{other_profile}' ({other_path}). To edit "
            f"it, switch profiles (`hermes -p {other_profile}`) or edit the file directly "
            f"(file tools / terminal).")
    elif others:
        names = ", ".join(f"'{p}'" for p, _ in others)
        base += (
            f" Skills by that name exist in other profiles: {names}. Switch profiles (`hermes -p "
            f"<name>`) to edit there, or edit the files directly (file tools / terminal).")
    else:
        base += " Use skills_list() to see available skills."
    return base + suffix


def _validate_file_path(file_path: str, *, writing: bool = True) -> Optional[str]:
    """Validate a write_file/remove_file path: under an allowed subdir, no escape. A write never lands the
    catalog marker's name anywhere in the skill (``provenance._is_catalog_marker``, the hub strip's own
    predicate): only a catalog provider writes that file. ``remove_file`` may still clear one that arrived
    by hand (a plugin tree copied under ``templates/``), which is an ordinary file below the skill root."""
    from utils.path_safety import has_traversal_component
    if not file_path:
        return "file_path is required."
    parts = Path(file_path).parts
    # Traversal first, so the SKILL.md exception is unreachable by a traversal-laden path.
    if has_traversal_component(file_path):
        return "Path traversal ('..') is not allowed."
    if writing and provenance._is_catalog_marker(file_path):
        return (f"'{provenance.MARKER}' is the skill catalog marker; only a catalog provider writes it, so no "
                f"path part may carry that name. Got: '{file_path}'")
    # SKILL.md lives at the skill root; accept 'SKILL.md' and '<skill>/SKILL.md'.
    if parts and parts[-1] == "SKILL.md" and len(parts) in (1, 2):
        return None
    if not parts or parts[0] not in ALLOWED_SUBDIRS:
        allowed = ", ".join(sorted(ALLOWED_SUBDIRS))
        return f"File must be under one of: {allowed}. Got: '{file_path}'"
    if len(parts) < 2:
        return f"Provide a file path, not just a directory. Example: '{parts[0]}/myfile.md'"
    return None


def _resolve_supporting_file(skill_dir: Path, file_path: str, *, writing: bool = True):
    """Validate ``file_path`` and resolve it inside ``skill_dir``
    -> ``(target, None)`` | ``(None, error_dict)``."""
    from utils.path_safety import validate_within_dir
    target = skill_dir / (file_path or "")
    err = _validate_file_path(file_path, writing=writing) or validate_within_dir(target, skill_dir)
    return (None, _err(err)) if err else (target, None)


def _is_entry_point(skill_dir: Path, target: Path) -> bool:
    """True when ``target`` is a skill entry point: the skill's own SKILL.md, or ``<child>/SKILL.md`` that
    discovery indexes as a nested skill. ``references/SKILL.md`` (under an allowed subdir) is a supporting file."""
    if target.name != "SKILL.md":
        return False
    try:
        rel = target.resolve().relative_to(skill_dir.resolve())
    except (OSError, ValueError):
        return True  # cannot place it inside the skill: treat as an entry point (refuse, never unlink)
    return len(rel.parts) == 1 or rel.parts[0] not in ALLOWED_SUBDIRS


def _locate_for_write(name: str, action: str, not_found_suffix: str = ""):
    """Find the skill; run the background-review delete guard (delete) or the fork's write guard
    (everything else) -> ``(skill_dir, None)`` | ``(None, error_dict)``."""
    pins = _BATCH_SKILL_DIRS.get()
    pinned = pins.get(name) if pins is not None else None
    if pinned is not None and (pinned / "SKILL.md").is_file():
        # Inside a batch: the dir resolved once at batch start, never a fresh name lookup.
        existing = {"path": pinned}
    else:
        existing = _locate_by_name(name, action)
        if isinstance(existing, dict) and "error" in existing:
            return None, existing
        if existing and pins is not None and name in pins:
            # The name now resolves to a dir it did not name at batch start (an earlier op
            # removed a twin's SKILL.md): that dir was never snapshotted, so refuse.
            return None, _err(f"Skill '{name}' now resolves to '{existing['path']}', not the skill "
                              "it named when this batch started; pass the qualified name "
                              "'<group>/<name>'.")
    if not existing:
        return None, _err(_skill_not_found_error(name, not_found_suffix))
    skill_dir = existing["path"]
    guard = (_background_review_delete_guard(name, skill_dir) if action == "delete"
             else _background_review_write_guard(name, skill_dir, action))
    return (None, guard) if guard else (skill_dir, None)


# Set by a skill_manage batch while its ops run: name -> the dir resolved for it at batch start
# (None: it named no single skill then). _locate_for_write writes only into these dirs.
_BATCH_SKILL_DIRS = _ctxvars.ContextVar("skill_batch_dirs", default=None)


def _locate_by_name(name: str, action: str):
    """The name lookup: ``{"path": dir}`` | None | an ambiguity error dict."""
    existing = _find_skill(name)
    # The autonomous curator keeps its existing scope: no library fallback in the review fork.
    if not existing and action in _LIBRARY_WRITE_ACTIONS and not _is_background_review():
        library_dir, ambiguous = find_library_skill(name)
        if ambiguous:
            return _err(ambiguous)
        existing = {"path": library_dir} if library_dir is not None else None
    return existing


def _load_tier_module(root: Path):
    """The Hermes root's tier reader (``<root>/scripts/lib/autocommit_tier.py``), or None when absent
    (the caller decides what absence means); a present-but-broken module raises."""
    import importlib.util
    path = root / "scripts" / "lib" / "autocommit_tier.py"
    if not path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("_hermes_autocommit_tier", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _exec_tier_refusal(skill_dir: Path, target: Path, action: str) -> Optional[dict[str, Any]]:
    """Refuse a write/delete of an exec-tier file inside the live shared skills tree.

    Exec tier = the root's ``scripts/lib/autocommit-tier.json`` globs (read through its one reader),
    matched against the path relative to the Hermes root and relative to the skill (so a skill's own
    ``scripts/**`` counts). No op argument escapes it: such a change goes through a worktree + PR."""
    shared = _shared_skills_root()
    try:
        shared_r, target_r = shared.resolve(), target.resolve()
    except OSError:
        shared_r, target_r = shared, target
    # Both the REQUESTED path and its resolved destination are classified: a contained symlink
    # (scripts/x.sh -> ../references/x.md) must not launder an exec-named path into prose.
    pairs = [(t, s) for t, s in ((target, shared), (target_r, shared_r)) if _is_within(t, s)]
    if not pairs:
        return None
    root = shared.parent  # unresolved: a symlinked skills-shared/ still reads the root's table
    rel_root = f"{shared.name}/{pairs[0][0].relative_to(pairs[0][1]).as_posix()}"
    if _is_within(target, shared) and not _is_within(target_r, shared_r):
        # A write through it lands on whatever the link points at (a live exec file outside the tree).
        logger.warning("LIVE-EDIT refused skill_manage %s %s: symlink escapes to %s", action, rel_root,
                       target_r)
        return _err(f"skill_manage refuses {action} on '{rel_root}': the symlink escapes the skills tree "
                    f"(resolves to {target_r}). Edit the real file in a worktree of its repo and open a PR.")
    try:
        tier = _load_tier_module(root)
        if tier is None:
            if not shared.is_dir():  # true vanilla install: no shared tree, no tier table
                return None
            logger.warning("LIVE-EDIT refused skill_manage %s %s: tier reader missing under %s",
                           action, rel_root, root)
            return _err(f"skill_manage refuses {action} on '{rel_root}': tier reader missing "
                        f"({root / 'scripts' / 'lib' / 'autocommit_tier.py'}); fix the deploy or use a "
                        "worktree + PR.")
        rules = tier.load()
        cands = {f"{shared.name}/{t.relative_to(s).as_posix()}" for t, s in pairs}
        root_r = root.resolve()
        if _is_within(target_r, root_r):  # the resolved path, as the ROOT's table names it
            cands.add(target_r.relative_to(root_r).as_posix())
        for t, sd in ((target, skill_dir), (target_r, skill_dir.resolve())):
            if _is_within(t, sd):
                cands.add(t.relative_to(sd).as_posix())
        is_exec = any(tier.tier(p, rules) == "exec" for p in cands)
    except Exception as e:  # a broken tier table never waves code through (the reader's own rule)
        return _err(f"skill_manage refuses {action} on {target}: the exec-tier table under {root} is "
                    f"unreadable ({type(e).__name__}: {e}); fix the table, or make the change in a "
                    "worktree + PR.")
    if not is_exec:
        return None
    logger.warning("LIVE-EDIT refused skill_manage %s %s", action, rel_root)
    return _err(
        f"skill_manage refuses {action} on '{rel_root}': it is an exec-tier (code) file inside the live "
        "skills-shared/ tree, and code never reaches the live tree through a tool write. Exits: make the "
        "change in a worktree of the repo and open a PR; for an edit already sitting on the live tree, "
        f"run `autocommit-hermes-home.sh drain-pr --code {rel_root}`. No skill_manage argument "
        "(local included) bypasses this.")


def _guarded_write(name: str, skill_dir: Path, target: Path, action: str, label: str,
                   content: str) -> Optional[dict[str, Any]]:
    """Read-before-write guard (existing targets only), the description budget for the root SKILL.md
    (whichever action and file_path reach it), atomic write, then the security scan; a blocked scan
    restores the original (or unlinks a new file). Error dict or None."""
    if refusal := _exec_tier_refusal(skill_dir, target, action):
        return refusal
    original = None
    if target.exists():
        if read_guard := _background_review_read_before_write_guard(name, target, action, label):
            return read_guard
        original = target.read_text(encoding="utf-8-sig")
    if target == skill_dir / "SKILL.md" and (err := _description_budget_error(content, before=original)):
        return _err(err)
    scope, baseline, scan_error = _scan_baseline(skill_dir, target)
    if scan_error:
        return _err(scan_error)
    from hermes_constants import mkdir_under_hermes_home
    try:
        with skill_file_lock(provenance.lock_path()):
            provenance.refuse(skill_dir, target, name=name if action == 'create' else None)
            mkdir_under_hermes_home(target.parent)
            claim = _provider_claim(skill_dir)
            atomic_write_text(target, content, preserve_mode=True, create_mode=0o644)
    except provenance.CatalogError as exc:
        return _err(str(exc))
    scan_error = _security_scan_skill(skill_dir, baseline, scope)
    if not scan_error:
        return None
    try:
        with skill_file_lock(provenance.lock_path()):
            # Edit permission on a new provider publication cannot authorize restoring old bytes.
            if _provider_changed(claim, skill_dir):
                return _err(f"{scan_error}\nSkipped restore: provider ownership changed during the scan.")
            provenance.refuse(skill_dir, target)
            if original is not None:
                atomic_write_text(target, original, preserve_mode=True)
            else:  # a dangling symlink's write created its destination: remove that, keep the link
                target.resolve().unlink(missing_ok=True)
    except provenance.CatalogError as exc:
        # Preserve the new owner’s files and let the batch undo its earlier operations.
        return _err(str(exc))
    return _err(scan_error)


def _add_description_prompt_preview(result: dict[str, Any], content: str) -> dict[str, Any]:
    fm, _ = _parse_frontmatter(content)
    limit = get_skill_desc_limit()
    if is_skill_description_truncated_for_prompt(fm, limit=limit):
        result["system_prompt_preview"] = (
            f"System prompt will show: \"{extract_skill_description(fm, limit=limit)}\" — shorten the "
            f"description to {limit} chars so the index shows all of it.")
    return result


def _attach_lint_findings(result: dict[str, Any], skill_md: Path, before: Optional[str] = None) -> None:
    """Attach ADVISORY authoring findings (hard rejects already ran in _validate_frontmatter).
    With ``before`` (the pre-write content) only rules the write INTRODUCED are attached, so a
    patch reports the line it crossed rather than re-listing the skill's standing findings."""
    try:
        from tools.skill_linter import lint_content, lint_skill  # local import: optional path
        findings = lint_skill(skill_md)
        if before is not None:
            standing = {f.rule for f in lint_content(before, skill_dir=skill_md.parent)}
            findings = [f for f in findings if f.rule not in standing]
    except Exception:
        findings = None
    if not findings:
        return
    result["lint_warnings"] = [
        {"severity": f.severity, "rule": f.rule, "message": f.message} for f in findings]
    result["lint_hint"] = (
        "The write succeeded. These are advisory authoring-convention findings (not blockers) "
        "— fix them with skill_manage(action='patch') to match Hermes skill standards.")


# The prose lane that carries a skills-shared/ edit to hermes-skills main (hermes-home); its --check grades one
# file against the local origin ref with no fetch, lock or state (~0.2-0.4 s on the Studio, t_0fc9949e).
_LANE_SCRIPT = ("scripts", "skills-prose-lane.py")


def _attach_lane_check(result: dict[str, Any], target: Path) -> dict[str, Any]:
    """ADVISORY: for a write under skills-shared/, attach the line the root's skills-prose-lane --check prints when
    the lane will REFUSE the file (portability, load-notation, skill-bindings, refpath, ...), so the author fixes it
    now instead of the lane holding it on disk. No script, a check that cannot run, or a pass: nothing attached."""
    shared = _shared_skills_root()
    script = shared.parent.joinpath(*_LANE_SCRIPT)
    if not _is_within(target, shared) or not script.is_file():
        return result
    import subprocess
    import sys
    try:
        r = subprocess.run([sys.executable, str(script), "--home", str(shared.parent), "--clone", str(shared),
                            "--check", str(target)], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=20,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as e:
        logger.debug("skills-prose-lane --check not run for %s: %s", target, e)
        return result
    if r.returncode == 1 and r.stdout.strip():
        result["lane_warning"] = r.stdout.strip().splitlines()[-1]
        result["lane_hint"] = ("The write succeeded, but the skills prose lane will not push this file to "
                               "hermes-skills main until the reason above is fixed; it stays on this disk only.")
    elif r.returncode not in (0, 1):
        logger.debug("skills-prose-lane --check rc %s for %s: %s", r.returncode, target, r.stderr[-300:])
    return result


def _clip(text: str, n: int, ellipsis: str) -> str:
    return text[:n] + (ellipsis if len(text) > n else "")


# --- Core actions -------------------------------------------------------------

def _create_skill(name: str, content: str, category: str | None = None, *, local: bool = False,
                  justification: Optional[str] = None) -> dict[str, Any]:
    """Create a new user skill. By default (when a git-backed skills-shared/ tree exists) authors
    into skills-shared/<group>/ so the skill is backed up and fleet-shareable; ``local=True`` for a
    genuine single-agent skill in the gitignored local tree. Validation runs BEFORE mkdir, so a
    frontmatter/size failure can never leave an orphan directory behind on either tree.
    A near-duplicate of an existing skill is refused unless ``justification`` says why it is distinct
    (tools/skill_manager_neardup.py)."""
    if err := (_validate_name(name) or _validate_category(category)
               or _validate_frontmatter(content) or _validate_content_size(content)):
        return _err(err)
    # Name collisions across all directories AND every shared group (subscribed or not).
    if existing := _find_existing_skill_anywhere(name):
        return _err(f"A skill named '{name}' already exists at {existing['path']}.")
    from tools import skill_manager_neardup as _neardup
    with _neardup.create_lock(_shared_skills_root()):   # compare + write under one lock (adbf7b9e2588)
        return _create_skill_locked(name, content, category, local=local, justification=justification,
                                    _neardup=_neardup)


def _create_skill_locked(name: str, content: str, category: str = None, *, local: bool, justification,
                         _neardup) -> dict[str, Any]:
    refusal, payload, content, neardup_row = _neardup.check_create(
        name, content, justification, shared_root=_shared_skills_root(), profile=_active_profile_name())
    if refusal:
        return _err(refusal, **payload)
    # The justification rewrote the frontmatter: the written bytes must pass the same checks.
    if neardup_row and (err := _validate_frontmatter(content) or _validate_content_size(content)):
        return _err(err)
    # A bad/missing group in shared mode fails loud here, BEFORE any directory is created.
    try:
        skill_dir = _resolve_skill_dir(name, category, local=local)
    except SkillCreateError as e:
        return _err(str(e))
    authored_shared = _is_within(skill_dir, _shared_skills_root())
    from hermes_constants import mkdir_under_hermes_home
    mkdir_under_hermes_home(skill_dir.parent)
    try:
        skill_dir.mkdir(exist_ok=False)
    except FileExistsError:
        # mkdir raised EEXIST for a file, symlink (live or dangling) or dir alike; only an EMPTY
        # real directory (leftover of an earlier create whose SKILL.md write failed) may be used.
        # Anything else — or anything unstat-able/unlistable — is someone else's: never adopt.
        try:
            usable = (not _is_path_redirect(skill_dir) and skill_dir.is_dir()
                      and not any(skill_dir.iterdir()))
        except OSError:  # permissions / ACL
            usable = False
        if not usable:
            return _err(f"Cannot create skill '{name}': {skill_dir} already exists (not an empty "
                        "directory, or unreadable). Choose another name, or move/remove that path and retry.")
    skill_md = skill_dir / "SKILL.md"
    if guard := _guarded_write(name, skill_dir, skill_md, "create", "SKILL.md", content):
        with suppress(OSError):  # rmdir, not rmtree: only an empty dir goes, anything foreign stays
            skill_dir.rmdir()
        return guard
    # Display relative to whichever root it landed in; absolute under skills.create_dir.
    root = _shared_skills_root() if authored_shared else _skills_dir()
    display = skill_dir.relative_to(root) if skill_dir.is_relative_to(root) else skill_dir
    _record_create_metric(name, category, shared=authored_shared)
    _neardup.record_justified(neardup_row, _shared_skills_root())
    result = {
        "success": True, "message": f"Skill '{name}' created.", "path": str(display),
        "skill_md": str(skill_md), "_change": {"description": _description_preview(content)},
        "authored_to": "shared" if authored_shared else "local",
        **({"category": category} if category else {}),
        "hint": "To add reference files, templates, or scripts, use "
                f"skill_manage(action='write_file', name='{name}', file_path='references/example.md', "
                "file_content='...')"}
    if authored_shared:
        result["message"] = f"Skill '{name}' created in skills-shared/{category}/ (git-backed, fleet-shared)."
    else:
        # Local tree is gitignored: warn so a permanent local skill is a positive, auditable act
        # (allowlist it) rather than a silent leak.
        result["warning"] = (
            "Authored to the gitignored local skills tree (single-copy-on-disk, NOT backed up). If this "
            f"is a permanent single-agent skill, add '{_active_profile_name()}/{name}' to "
            "skills-shared/general/skill-hygiene/local-skills-allowlist.txt with a reason, or the "
            "local-skill-leak guard will flag it on its next run."
        )
    _attach_lint_findings(_add_description_prompt_preview(result, content), skill_md)
    return _attach_lane_check(result, skill_md)


def _edit_skill(name: str, content: str) -> dict[str, Any]:
    """Replace the SKILL.md of any existing skill (full rewrite)."""
    if err := _validate_frontmatter(content) or _validate_content_size(content):
        return _err(err)
    skill_dir, guard = _locate_for_write(name, "edit")
    # SKILL.md always exists here (_find_skill requires it), so a blocked scan restores it.
    if guard := guard or _guarded_write(name, skill_dir, skill_dir / "SKILL.md", "edit", "SKILL.md", content):
        return guard
    result = {
        "success": True, "message": f"Skill '{name}' updated (full rewrite).",
        "path": str(skill_dir), "_change": {"description": _description_preview(content)}}
    return _attach_lane_check(_add_description_prompt_preview(result, content), skill_dir / "SKILL.md")


def _patch_skill(name: str, old_string: str, new_string: str, file_path: str | None = None,
                 replace_all: bool = False) -> dict[str, Any]:
    """Targeted find-and-replace in SKILL.md (default) or a supporting file; unique match unless replace_all."""
    if not old_string:
        return _err(_PATCH_NEEDS_OLD_STRING)
    if new_string is None:
        return _err(_PATCH_NEEDS_NEW_STRING)
    # No old_string == new_string guard here: fuzzy_find_and_replace rejects that with a
    # richer error (file_preview) this layer cannot produce.
    skill_dir, guard = _locate_for_write(name, "patch")
    if guard:
        return guard
    target_label = file_path or "SKILL.md"
    if file_path:
        target, err = _resolve_supporting_file(skill_dir, file_path)
        if err:
            return err
    else:
        target = skill_dir / "SKILL.md"
    if not target.exists():
        return _err(f"File not found: {target.relative_to(skill_dir)}")
    if read_guard := _background_review_read_before_write_guard(name, target, "patch", target_label):
        return read_guard
    content = target.read_text(encoding="utf-8-sig")

    # Use the same fuzzy matching engine as the file patch tool.
    from tools.builtin.files.fuzzy import fuzzy_find_and_replace
    correction_notes = []
    new_content, match_count, _strategy, match_error = fuzzy_find_and_replace(
        content, old_string, new_string, replace_all, correction_notes=correction_notes)
    if match_error:
        with suppress(Exception):
            from tools.builtin.files.fuzzy import format_no_match_hint
            match_error += format_no_match_hint(match_error, match_count, old_string, content)
        return _err(match_error) | {"file_preview": _clip(content, 500, "...")}
    if err := _validate_content_size(new_content, label=target_label):
        return _err(err)
    if _is_entry_point(skill_dir, target) and (err := _validate_frontmatter(new_content)):
        return _err(f"Patch would break SKILL.md structure: {err}")
    if guard := _guarded_write(name, skill_dir, target, "patch", target_label, new_content):
        return guard
    result = {
        "success": True,
        "message": f"Patched {target_label} in skill '{name}' ({match_count} replacement{'s' if match_count > 1 else ''}).",
        "_change": {"old": _clip(old_string, 200, "…"), "new": _clip(new_string, 200, "…")}}
    if correction_notes:
        result["note"] = "\n".join(correction_notes)
    # SKILL.md grows by patches, not by creates: surface findings on the patch that crosses a line
    # (oversized-body, incident-log-shape) — a clean patch attaches nothing and stays quiet.
    if not file_path:
        _attach_lint_findings(result, target, before=content)
    return _attach_lane_check(result, target)


def _delete_skill(name: str, absorbed_into: Optional[str] = None) -> dict[str, Any]:
    """Delete a skill. ``absorbed_into``: None = undeclared (legacy, accepted); "" = explicit prune;
    "<skill>" = absorbed into that umbrella, which must exist (so the model can't claim one)."""
    skill_dir, guard = _locate_for_write(name, "delete")
    if guard := guard or _curator_consolidation_delete_guard(name, absorbed_into):
        return guard
    if pinned_err := _pinned_guard(name):
        return _err(pinned_err)
    absorbed_target = absorbed_into.strip() if isinstance(absorbed_into, str) else ""
    if absorbed_target:
        if absorbed_target == name:
            return _err(f"absorbed_into='{absorbed_target}' cannot equal the skill being deleted.")
        if not _find_skill(absorbed_target):
            return _err(f"absorbed_into='{absorbed_target}' does not exist. "
                        f"Create or patch the umbrella skill first, then retry the delete.")
    skills_root = _containing_skills_root(skill_dir)
    if unsafe := _validate_delete_target(skill_dir):  # defense-in-depth before rmtree
        return _err(unsafe)
    # Curator consolidations must be RECOVERABLE (`hermes curator restore`): archive instead
    # of rmtree. Foreground deletes keep hard-delete semantics.
    absorbed_note = f" Content absorbed into '{absorbed_target}'." if absorbed_target else ""
    if _is_background_review():
        try:
            from tools.skill_usage import archive_skill
            ok, archive_msg = archive_skill(name)
        except Exception as e:
            return _err(f"failed to archive '{name}': {e}")
        if not ok:
            return _err(archive_msg)
        return {"success": True,
                "message": f"Skill '{name}' archived ({archive_msg}).{absorbed_note}",
                "_archived": True}
    try:
        with skill_file_lock(provenance.lock_path()):
            provenance.refuse(skill_dir)
            shutil.rmtree(skill_dir)
            _rmdir_if_empty(skill_dir.parent, skills_root)  # empty category dir, never the root
    except provenance.CatalogError as exc:
        return _err(str(exc))
    return {"success": True, "message": f"Skill '{name}' deleted.{absorbed_note}"}


def _rmdir_if_empty(parent: Path, stop: Path) -> None:
    if parent != stop and parent.exists() and not any(parent.iterdir()):
        parent.rmdir()


def _write_file(name: str, file_path: str, file_content: str) -> dict[str, Any]:
    """Add or overwrite a supporting file within any skill directory."""
    if err := _validate_file_path(file_path):
        return _err(err)
    if not file_content and file_content != "":
        return _err("file_content is required.")
    if (content_bytes := len(file_content.encode("utf-8"))) > MAX_SKILL_FILE_BYTES:
        return _err(f"File content is {content_bytes:,} bytes (limit: {MAX_SKILL_FILE_BYTES:,} "
                    f"bytes / 1 MiB). Consider splitting into smaller files.")
    if err := _validate_content_size(file_content, label=file_path):
        return _err(err)
    skill_dir, guard = _locate_for_write(name, "write_file", " Create it first with action='create'.")
    if guard:
        return guard
    target, err = _resolve_supporting_file(skill_dir, file_path)
    if err:
        return err
    # file_path=SKILL.md overwrites the entry point: hold it to the same structure check as edit.
    if _is_entry_point(skill_dir, target) and (verr := _validate_frontmatter(file_content)):
        return _err(f"write_file would break SKILL.md structure: {verr}")
    if guard := _guarded_write(name, skill_dir, target, "write_file", file_path, file_content):
        return guard
    result = {"success": True, "message": f"File '{file_path}' written to skill '{name}'.", "path": str(target)}
    # references/ is where per-session hoarding shows up; surface the sprawl finding on the write
    # that crosses the line so the review fork sees it in the same turn.
    if file_path.startswith("references/") and (skill_dir / "SKILL.md").exists():
        _attach_lint_findings(result, skill_dir / "SKILL.md")
    return _attach_lane_check(result, target)


def _remove_file(name: str, file_path: str) -> dict[str, Any]:
    """Remove a supporting file from any skill directory."""
    if err := _validate_file_path(file_path, writing=False):
        return _err(err)
    skill_dir, guard = _locate_for_write(name, "remove_file")
    if guard:
        return guard
    target, err = _resolve_supporting_file(skill_dir, file_path, writing=False)
    if err:
        return err
    if refusal := _exec_tier_refusal(skill_dir, target, "remove_file"):
        return refusal
    if not target.exists():  # list what IS there so the model can pick the right path
        available = [str(f.relative_to(skill_dir)) for subdir in ALLOWED_SUBDIRS
                     if (skill_dir / subdir).exists() for f in (skill_dir / subdir).rglob("*") if f.is_file()]
        return _err(f"File '{file_path}' not found in skill '{name}'.", available_files=available or None)
    if guard := _entry_point_remove_guard(name, skill_dir, target):
        return guard
    if read_guard := _background_review_read_before_write_guard(name, target, "remove_file", file_path):
        return read_guard
    # One fence across ALL skills for background removes, held from the carry check through the
    # unlink: two reviews removing identical copies must not each count the other's as the carrier.
    with _remove_file_carry_fence():
        if carry_guard := _curator_remove_file_carry_guard(name, skill_dir, target, file_path):
            return carry_guard
        try:
            with skill_file_lock(provenance.lock_path()):
                provenance.refuse(skill_dir, target)
                target.unlink()
                _rmdir_if_empty(target.parent, skill_dir)
        except provenance.CatalogError as exc:
            return _err(str(exc))
    return {"success": True, "message": f"File '{file_path}' removed from skill '{name}'."}


# --- Main entry point ---------------------------------------------------------

# Set while replaying an approved staged skill write so skill_manage() does not re-gate it.
_skill_gate_bypass: _ctxvars.ContextVar[bool] = _ctxvars.ContextVar(
    "skill_gate_bypass", default=False)


def _run_write_gate(build_staging):
    """Shared write gate: None to proceed, else a JSON tool result (blocked/staged).
    ``build_staging(wa) -> (payload, gist)`` runs only when staging. Fails open if
    write_approval cannot be imported."""
    try:
        from approval import write_approval as wa
    except Exception:
        return None  # fail open
    decision = wa.evaluate_gate(wa.SKILLS)
    if decision.allow:
        return None
    if decision.blocked:
        return tool_error(decision.message, success=False)
    payload, gist = build_staging(wa)
    record = wa.stage_write(wa.SKILLS, payload, summary=gist, origin=wa.current_origin())
    return json.dumps({"success": True, "staged": True, "pending_id": record["id"],
                       "gist": gist, "message": decision.message}, ensure_ascii=False)


def _apply_skill_write_gate(action, name, **payload_kwargs):
    """Flat-shape gate: stage the full kwargs so approval can replay them; bypassed during replay."""
    if action not in _ACTION_HANDLERS or _skill_gate_bypass.get():
        return None
    def _staging(wa):
        payload = {"action": action, "name": name,
                   **{k: v for k, v in payload_kwargs.items() if v is not None}}
        gist_kw = {k: payload_kwargs.get(k) or ""
                   for k in ("content", "file_path", "old_string", "new_string")}
        return payload, wa.skill_gist(action, name, **gist_kw)
    return _run_write_gate(_staging)


_FLAT_OP_KEYS = ("content", "category", "file_path", "file_content", "old_string", "new_string",
                 "absorbed_into", "local", "justification", "operations")


def _skill_manage_from(payload: dict[str, Any], **extra) -> str:
    """Call ``skill_manage`` with the flat-shape fields (and absorbed_into/operations) of ``payload``."""
    return skill_manage(
        action=payload.get("action", ""), name=payload.get("name", ""),
        replace_all=payload.get("replace_all", False),
        **{k: payload.get(k) for k in _FLAT_OP_KEYS}, **extra)


def apply_skill_pending(payload: dict[str, Any], origin: str = "foreground") -> str:
    """Replay a staged skill write, bypassing the gate (the /skills approve handler). A write the
    background-review fork staged keeps its mandatory scan; only the scan, not the fork's other
    guards, follows it, since the approving user has not skill_view'd the target."""
    from tools.skill_provenance import BACKGROUND_REVIEW
    token = _skill_gate_bypass.set(True)
    bg_token = _replaying_background_write.set(origin == BACKGROUND_REVIEW)
    try:
        return _skill_manage_from(payload)
    finally:
        _replaying_background_write.reset(bg_token)
        _skill_gate_bypass.reset(token)


def _act_patch(a):
    """Two shapes: old_string/new_string = targeted replacement (validated in _patch_skill so the
    tool and the helper give the same guidance); content alone = full rewrite (the old 'edit')."""
    if a["content"] and (a["old_string"] or a["new_string"] is not None):
        return tool_error(_PATCH_EITHER_OR, success=False)
    if a["content"]:
        return _edit_skill(a["name"], a["content"])
    return _patch_skill(a["name"], a["old_string"], a["new_string"], a["file_path"], a["replace_all"])


# action -> handler(args dict) returning a result dict, or a tool_error JSON string for
# argument-shape errors. "edit" is a legacy alias for a full rewrite (not in the schema).
_ACTION_HANDLERS = {
    "create": lambda a: _create_skill(a["name"], a["content"], a["category"], local=bool(a.get("local")),
                                      justification=a.get("justification")),
    "edit": lambda a: _edit_skill(a["name"], a["content"]),
    "patch": _act_patch,
    "delete": lambda a: _delete_skill(a["name"], absorbed_into=a["absorbed_into"]),
    "write_file": lambda a: _write_file(a["name"], a["file_path"], a["file_content"]),
    "remove_file": lambda a: _remove_file(a["name"], a["file_path"])}


def _skill_after(action, name, result, before: Optional[Path]) -> Optional[Path]:
    """The dir *name* holds after a successful *action*. The op wrote into a known dir; only a removed
    entry point (or a delete) leaves the question open, and then the folders are walked again."""
    written = Path(result["skill_md"]).parent if action == "create" else before
    if action != "delete" and written is not None and (written / "SKILL.md").is_file():
        return written
    found = _find_write_target(name) if action in _LIBRARY_WRITE_ACTIONS else _find_skill(name)
    return found["path"] if found else None


def _record_success(action, name, result, *, file_path, absorbed_into, task_id,
                    session_id, ledger_before, skill_dir=None) -> None:
    """Best-effort post-mutation side effects (never break the tool): ledger, prompt-cache
    clear, curator telemetry (which fires ``on_skill_lifecycle`` for plugins)."""
    with suppress(Exception):
        from tools import skill_ledger as _ledger
        # delete: consolidation vs prune, and whether the recoverable archive handled it
        _evidence = ({"absorbed_into": absorbed_into, "archived": bool(result.get("_archived"))}
                     if action == "delete" else {})
        _evidence.update({k: v for k, v in (("session_id", session_id), ("file_path", file_path)) if v})
        _ledger.record_mutation(
            action, name, before=ledger_before if ledger_before is not None else [],
            after_root=_skill_after(action, name, result, skill_dir), evidence=_evidence)
    with suppress(Exception):
        from agent.prompt_builder import clear_skills_system_prompt_cache
        clear_skills_system_prompt_cache(
            clear_snapshot=True, written=Path(result["skill_md"]).parent if action == "create" else skill_dir)
    # Curator telemetry: only the background review fork marks a skill agent-created
    # (foreground creates belong to the user). A recoverable curator archive keeps its
    # record as STATE_ARCHIVED (`hermes curator status`/`restore`); only a hard delete forgets.
    with suppress(Exception):
        from tools.skill_usage import bump_patch, forget, record_created
        # During the curator consolidation pass, a verified consolidation must be RECOVERABLE: archival into
        # ~/.hermes/skills/.archive/ is documented as the maximum destructive action the curator may take,
        # and `hermes curator restore` promises the skill can be brought back. Route through the recoverable
        # archive primitive instead of permanent rmtree so a misjudged consolidation can be undone (#29912).
        # Foreground, user-directed deletes keep their existing hard-delete semantics.
        from tools.skill_provenance import is_background_review
        if action == "create":
            record_created(name, agent_created=is_background_review(),
                           task_id=task_id, session_id=session_id)
        elif action in {"patch", "edit", "write_file", "remove_file"}:
            bump_patch(name, action=action, task_id=task_id, session_id=session_id)
        elif action == "delete" and not result.get("_archived"):
            forget(name)


def _per_call_skill_memo(fn):
    from functools import wraps

    @wraps(fn)
    def bound(*args, **kwargs):
        if _open_memo() is not None:
            return fn(*args, **kwargs)  # an op of the batch that owns the memo
        memo = _OperationMemo()
        token = _SKILL_OPERATION_MEMO.set(memo)
        try:
            return fn(*args, **kwargs)
        finally:
            memo.closed = True
            memo.clear()
            _SKILL_OPERATION_MEMO.reset(token)
    return bound


@_per_call_skill_memo
def skill_manage(
    action: str, name: str, content: str | None = None, category: str | None = None, file_path: str | None = None,
    file_content: str | None = None, old_string: str | None = None, new_string: str | None = None,
    replace_all: bool = False, absorbed_into: str | None = None, local: bool = False, task_id: str | None = None,
    session_id: str | None = None, operations=None, justification: str | None = None) -> str:
    """Dispatch to the action handler -> JSON string. ``operations`` (atomic batch shape,
    see _skill_manage_batch) overrides the flat fields."""
    if operations is not None:
        return _skill_manage_batch(
            operations, default_name=name or None, task_id=task_id, session_id=session_id)
    if (preflight := _background_review_preflight(action, name)) is not None:
        return json.dumps(preflight, ensure_ascii=False)
    # Approval gate: skills are too large to review inline, so they always stage regardless
    # of origin; bypassed when replaying an approved staged write.
    args = dict(content=content, category=category, file_path=file_path, file_content=file_content,
                old_string=old_string, new_string=new_string, replace_all=replace_all,
                absorbed_into=absorbed_into, local=True if local else None,
                justification=justification)
    if (gate_result := _apply_skill_write_gate(action, name, **args)) is not None:
        return gate_result
    if (shape_err := _op_shape_error(action, args)) is not None:
        return tool_error(shape_err, success=False)
    # Validate before the lock is keyed on the name, so a rejected name never touches .locks/
    # (create takes a bare name; the other actions also accept ``category/name``).
    if (name_err := _validate_name(name if action == "create" or not name else Path(name).name)) is not None:
        return json.dumps(_err(name_err), ensure_ascii=False)
    # A mutation is read-modify-write even when its action eventually delegates
    # to a helper: guards, ledger capture, patch matching, validation, rollback,
    # and the atomic replacement all belong to the same ownership window.
    with _skill_mutation_lock(name):
        # The preflight read the name table: ask again now that the walk has settled which skill this is.
        memo = _open_memo()
        if memo is not None and memo.guessed:
            memo.guessed = False
            if (preflight := _background_review_preflight(action, name)) is not None:
                return json.dumps(preflight, ensure_ascii=False)
        # Ledger pre-capture: telemetry, not a gate — failures must NEVER block the mutation. delete
        # destroys the whole package (consolidation may have re-homed support files first), so
        # complete it from the newest curator backup or a restore is hollow.
        # Audit ledger (tracker #79686 P3): capture the pre-mutation state of the skill directory so every
        # mutation — any actor — lands in the append-only JSONL ledger with before/after blobs.
        _ledger_before = _pre = None
        with suppress(Exception):
            from tools import skill_ledger as _ledger
            _pre = _find_write_target(name) if action in _LIBRARY_WRITE_ACTIONS else _find_skill(name)
            _ledger_before = _ledger.capture_before(
                _pre["path"] if _pre else None, complete_package=(action == "delete"), skill=name)
        handler = _ACTION_HANDLERS.get(action, lambda a: _err(
            f"Unknown action '{action}'. Use: create, edit, patch, delete, write_file, remove_file"))
        result = handler({"name": name, **args})
        _clear_skill_memo()  # the handler may have mutated: post-capture rediscovers
        if isinstance(result, str):
            return result  # tool_error JSON for argument-shape problems (patch)
        if result.get("success"):
            _record_success(
                action, name, result, file_path=file_path, absorbed_into=absorbed_into,
                task_id=task_id, session_id=session_id, ledger_before=_ledger_before,
                skill_dir=_pre["path"] if _pre else None)
    return json.dumps(result, ensure_ascii=False)


# --- OpenAI Function-Calling Schema -------------------------------------------

def _skill_manage_description(desc_limit: int = SKILL_PROMPT_DESC_LIMIT) -> str:
    return (
        "Create, update or delete skills: your procedural memory for recurring "
        "tasks. The operations apply atomically — any failure rolls "
        "every touched skill back. Ops: create (when a "
        "shared skills tree exists it lands in "
        "the profile home's skills-shared/<category>/ directory by default — "
        "git-backed + shared across agents, so `category` must be a real "
        "shared group; pass local=true for a single-agent skill in the "
        "profile's skills directory or configured skills.create_dir; create must precede that skill's other "
        "ops), patch (targeted old_string/new_string fix — preferred), "
        "write_file/remove_file (supporting files), delete (sole "
        "op only). Existing skills are modified wherever they live. "
        f"Description: max {desc_limit} chars, 'Use when <trigger>. <behavior>.', never "
        "the category name (the index shows it). Write lessons, not logs: "
        "imperative rule + why, no PR numbers/dates/incident narration, one "
        "rule per lesson, references/ named by topic (extend before adding). "
        "skill_view() shows format conventions."
    )


def _skill_manage_schema_overrides() -> dict | None:
    """The description's char budget follows the active profile's skills.index_desc_limit. The default
    width keeps the static schema bytes, so an unconfigured install's tools[] never changes."""
    limit = get_skill_desc_limit()
    return None if limit == SKILL_PROMPT_DESC_LIMIT else {"description": _skill_manage_description(limit)}


_NAME = {"type": "string"}
_OLD_STRING = {"type": "string",
               "description": "Text to find (same matching semantics as the patch tool)."}
_NEW_STRING = {"type": "string", "description": "Replacement; empty string deletes the match."}
_FILE_PATH = {
    "type": "string",
    "description": (
        "Path RELATIVE to the skill's own directory, e.g. 'references/api.md' — no leading "
        "slash, never absolute; first segment references/, templates/, scripts/, assets/ or sites/."
    ),
}  # stated once (write_file); patch/remove_file point at it


def _op_schema(action: str, props: dict, required: tuple) -> dict:
    """One self-contained per-action op shape. ``additionalProperties: false`` is what lets a
    grammar-constrained backend refuse another action's text slot outright."""
    return {"type": "object", "additionalProperties": False,
            "properties": {"name": _NAME, "action": {"type": "string", "enum": [action]}, **props},
            "required": ["name", "action", *required]}


SKILL_MANAGE_SCHEMA = {
    "name": "skill_manage",
    # ONE advertised call shape (memory-tool pattern): the call IS an operations
    # array. The legacy flat shape (top-level action/name/content/...) is still
    # ACCEPTED for old transcripts and staged-write replay, but not advertised.
    "description": _skill_manage_description(),
    "parameters": {
        "type": "object",
        "properties": {
            "operations": {
                "type": "array",
                "description": (
                    "Ordered ops (a single edit is a list of one); each names its target skill (lowercase, hyphens/underscores, "
                    "max 64 chars). Each action is its own shape; another action's text slot is invalid."
                ),
                # Per-action branches, not one flat union: with one object holding content /
                # new_string / file_content side by side, a 27B model that just used write_file
                # kept emitting file_content on create and the whole batch rolled back (#112677).
                "items": {"anyOf": [
                    _op_schema("create", {
                        "content": {"type": "string",
                                    "description": "Full SKILL.md text (YAML frontmatter + markdown body)."},
                        "category": {"type": "string",
                                     "description": (
                                         "The skill's group/domain (e.g. 'devops'). When authoring into the "
                                         "shared tree (the default when one exists) this MUST be a real shared "
                                         "group (skills-shared/<group>/); with local=true it is an optional "
                                         "local subdirectory.")},
                        "local": {"type": "boolean",
                                  "description": (
                                      "Default false: when a shared skills tree exists, new skills are "
                                      "authored into skills-shared/<category>/ (git-backed, shared across "
                                      "agents). Set true ONLY for a genuine single-agent skill in the local "
                                      "(gitignored, not-backed-up) tree.")},
                        "justification": {"type": "string",
                                          "description": (
                                              "Only after a create was refused as a near-duplicate: why this "
                                              "skill is distinct from the listed matches. Recorded in its "
                                              "frontmatter under distinct_from.")},
                    }, ("content",)),
                    _op_schema("patch", {
                        "old_string": _OLD_STRING, "new_string": _NEW_STRING,
                        "replace_all": {"type": "boolean",
                                        "description": "Replace all occurrences.", "default": False},
                        "file_path": {"type": "string",
                                      "description": "Optional supporting file (write_file's shape); default SKILL.md."},
                    }, ("old_string", "new_string")),
                    _op_schema("patch", {
                        "content": {"type": "string",
                                    "description": "Full SKILL.md rewrite (REPLACES the whole file; last resort — read it via skill_view() first)."},
                    }, ("content",)),
                    _op_schema("write_file", {
                        "file_path": _FILE_PATH,
                        "file_content": {"type": "string", "description": "Full text of the supporting file."},
                    }, ("file_path", "file_content")),
                    _op_schema("remove_file", {
                        "file_path": {"type": "string", "description": "Supporting file (write_file's shape)."},
                    }, ("file_path",)),
                    # `absorbed_into` stays in the delete shape: with additionalProperties:false a
                    # grammar-constrained backend would otherwise strip it and the curator's
                    # consolidation delete guard would fail-close every consolidation.
                    _op_schema("delete", {
                        "absorbed_into": {"type": "string",
                                          "description": "Curator consolidation only: umbrella skill "
                                                         "that absorbed this one (must exist)."},
                    }, ()),
                ]},
            },
            # Also accepted, never advertised: the legacy flat single-op fields.
        },
        "required": ["operations"],
    },
}


# --- Registry ---
from tools.registry import registry, tool_error

registry.register(
    name="skill_manage", toolset="skills", schema=SKILL_MANAGE_SCHEMA, emoji="📝",
    dynamic_schema_overrides=_skill_manage_schema_overrides,
    handler=lambda args, **kw: _skill_manage_from(
        args, task_id=kw.get("task_id"), session_id=kw.get("session_id")),
    # The flat single-op shape old transcripts replay, and the batch's top-level default name.
    compat_args=("action", "name", "content", "category", "file_path", "file_content", "old_string",
                 "new_string", "replace_all", "absorbed_into", "local", "justification"))
