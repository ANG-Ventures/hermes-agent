"""Backup and import commands for hermes CLI."""

import fnmatch
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from contextlib import contextmanager, suppress
from datetime import datetime, timezone, UTC
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from hermes_constants import (
    LOCAL_RUNTIME_ROOT_DIRS, _get_platform_default_hermes_home, get_default_hermes_root, get_hermes_home,
    archived_tombstone_name, display_hermes_home, named_profile_is_live, restoring_profile_homes,
)
from persistence.core.admin import AdminUnsupported
from persistence_assembly import open_store_admin, profile_scope, store_exists
from sqlite_support import RETIRED_GENERATION_DIR_SUFFIX, is_zeroed_sqlite_file

from agent.provider_media import GENERATED_SUBDIR
from hermes_cli.archive_safe import archive_parts_or_empty, normalize_archive_parts
from hermes_cli.backup_atomic import (
    INCOMPLETE_ZIP_SUFFIX, _ZIP_MEMBER_READ_ERRORS, _atomic_output_path, _find_corrupt_members, kept_incomplete,
    KEPT_INCOMPLETE_NAME, manual_backup_destination, publish_private_tree, salvage_path)
from hermes_cli.backup_integrity import verify_sqlite_integrity
from hermes_cli.backup_sqlite import (
    _SAFE_COPY_BASE_BUDGET_S, _SAFE_COPY_BUDGET_PER_GB_S, _SAFE_COPY_STALL_DEADLINE_S, _safe_copy_budget_s, _safe_copy_db)
from hermes_cli.backup_leave_out import manifest_record, names_to_leave_out, say_left_alone
from hermes_cli.backup_snapshot_prune import _newest_mtime, beyond_slots, contained, prune_automatic_snapshots
from hermes_cli.backup_staging import print_backup_residue, prune_backup_staging, staged_backup_file, sweep_backup_folders, warn_legacy_backup_file
from hermes_cli.config_backend import drop_other_access, require_file_tooling, supports_file_tooling
from hermes_cli.profiles_initialization import is_profile_staging
from hermes_cli.import_record import protected_destination, record_plain_restore_start
from hermes_cli.home_data_layout import (
    BRIDGE_LOG_PARTS, HOST_MANAGED_ROOT_DIRS, PM_RUNTIME_ROOT_DIRS, PROFILE_HISTORY_STORES, PROVIDER_PLUGIN_SNAPSHOT_PARTS,
    SECRET_CACHE_FILES, external_lands_on_proxy_token, is_import_staging, is_proxy_token_path, profile_root_entry)
from hermes_cli.kanban_comment_archive import whole_copy
from hermes_cli.sizefmt import format_bytes as _format_size
from hermes_cli.sqlite_safe_read import is_database_file, is_database_sidecar

from hermes_cli.backup_links import drop_when_linked, linked_session_files, linked_store_errors, linked_while_copied, refuse_linked_session_files
from hermes_cli.backup_restore import (
    ExternalPlan, external_restore_roots, left_out_record, print_left_out,
    _count_cron_jobs,
    _count_kanban_rows,
    _count_session_rows,
    _default_new_file_mode,
    _detect_prefix,
    _extract_member_atomically,
    _get_config_path_value,
    _import_db_member,
    _is_store_file, copy_out_run, folded_into_copy, is_session_file, keeping_copy, quick_snapshot_entries, restorable_store_copy,
    named_snapshot_faults, snapshot_restorable, unrestorable_copies, whole_store_copy,
    SessionFileMembers, restored_snapshot_state, session_file_place, snapshot_failure_level, _print_replaced_data_warnings,
    _restore_auth_json, _restore_snapshot_entry,
    _safe_restore_db, _set_config_path_value,
    _validate_backup_zip, _is_database_member, quick_walk, without_listed_sidecars,
)

logger = logging.getLogger(__name__)


def _foreign_db_holder_pids(db_path: Path) -> Optional[list[int]]:
    # Shim to stop the old updater doing work until relaunch. None means unknown,
    # not permission to restore over a database whose holders we did not scan.
    return None


# --- Exclusion rules ---

# Where ``hermes backup --quick`` / ``/snapshot`` / the pre-update safety net write state
# snapshots (see ``create_quick_snapshot``); defined here because the exclusion set needs it.
_QUICK_SNAPSHOTS_DIR = "state-snapshots"
# ``(rel, live_counts, imported_counts)`` per database an import replaced with fewer rows.
_ShrunkDbs = list[tuple[str, tuple[int, int], tuple[int, int]]]


def _snapshot_recovery_hint() -> str:
    """How to restore a state snapshot. There is no `hermes snapshot` subcommand — only the /backup snapshot
    slash command inside a `hermes` session (hermes_cli/commands.py)."""
    return ("To restore a newer snapshot, start `hermes` in a terminal and run `/backup snapshot list`, then "
            "`/backup snapshot restore <id>` (CLI only).")

# Directory names to skip (matched against each path component). ``hermes-agent`` only matches at
# the root (``_should_exclude``) so skill dirs like ``skills/.../hermes-agent/`` survive. The
# dependency/cache entries matter: one plugin venv or pip/uv cache under HERMES_HOME walked
# file-by-file balloons a backup to hundreds of thousands of entries ("backup stuck for days").
# Mostly mirrors ``agent.skill_utils.EXCLUDED_SKILL_DIRS``; ``.cache`` is backup-only. ``.archive``
# is deliberately NOT excluded: the curator's ``skills/.archive/`` holds restorable user skills.
_EXCLUDED_DIRS = {
    "hermes-agent",     # the codebase repo — re-clone instead
    "__pycache__",      # bytecode caches — regenerated on import
    ".git",             # nested git dirs (profiles shouldn't have these, but safety)
    "node_modules",     # js deps — reinstalled on demand
    "backups",          # prior auto-backups — don't nest backups exponentially
    _QUICK_SNAPSHOTS_DIR,  # each holds a full state.db copy — same reason as ``backups``
    "checkpoints",      # session-hash-keyed trajectory caches — regenerated, don't port
    ".mypy_cache",      # type-checker caches — many small SQLite DBs, regenerated
    "dropbox-media",    # youtube-ingest bulk media (tens of GB) — sourced from Dropbox,
                        # not agent state; ballooned the encrypted offsite backup to 100GB+
    "image_cache",      # cached fetched images — regenerable, not state
    # Live CDP browser profiles: Chromium holds their SQLite DBs exclusively locked while running
    # and sqlite3.backup() retries SQLITE_BUSY forever, hanging the backup. Regenerable anyway.
    "browser-profiles",
    # Real-profile browsing snapshot (browser.use_real_profile): copies of the user's Cookies /
    # Login Data — a credential store that must NOT enter an archive. Regenerated on next launch.
    "browser-profile",
    # Python dependency trees (plugin / MCP-server venvs) — regenerated by reinstalling.
    ".venv", "venv", "site-packages",
    # Tool / build caches — all regeneratable.
    ".cache", ".tox", ".nox", ".pytest_cache", ".ruff_cache",
    # Private per-reader SQLite snapshots (fleet scripts/live_sqlite_snapshot.py) next to their source DB, removed
    # on close: a copy of a DB that is itself archived. The 10-25 tree held a 9.6 GiB one at the root (t_7da95544).
    ".sqlite-snapshots",
}

# Path-anchored excludes: a dir name that is only Apple-IP (or otherwise droppable)
# when it sits at a SPECIFIC location, NOT anywhere the name happens to appear. Unlike
# _EXCLUDED_DIRS (which prunes a bare name at any depth), each entry here is a
# (parent_dir_name, child_dir_name) pair and matches only when child is a direct child
# of parent — so an unrelated user dir that coincidentally shares the leaf name is kept.
_EXCLUDED_PARENT_CHILD = (
    # Apple's AdditionalDocumentation extracted from a local Xcode is Apple IP. The
    # mobile-design/swiftui-skills skill reads it IN-PLACE from the live Xcode.app and
    # never copies it here — but if a stray copy ever lands under the skill's own
    # swiftui-docs/ dir, keep Apple's IP out of the backup zip. Scoped to swiftui-skills/
    # so a user's unrelated dir named "swiftui-docs" elsewhere is still backed up.
    ("swiftui-skills", "swiftui-docs"),
    # The backup system's OWN encrypted output/working trees — backing these INTO
    # the next backup is exponential self-nesting (same rationale as "backups"),
    # ~16GB of already-encrypted daily tars + regenerable restore-drill scratch.
    # Path-anchored so a user's unrelated dir that happens to share the leaf name
    # (e.g. skills/x/offsite2/, workspace/drive-offsite/) is still backed up. The
    # tiny heartbeat/passphrase files live DIRECTLY under state/backup/ (not in
    # these subdirs) and remain captured.
    ("backup", "drive-offsite"),        # state/backup/drive-offsite — daily encrypted offsite tars
    ("backup", "offsite2"),             # state/backup/offsite2 — secondary offsite staging
    ("state", "offsite-restore-drill"),  # state/offsite-restore-drill — restore-drill scratch
    # The managed browser-automation profile (browser/managed/user-data): dozens of
    # live-locked Chrome SQLite DBs (History, Cookies, first_party_sets) — worthless
    # off-host AND a _safe_copy_db exclusive-lock hang risk, same class as chrome-*.
    # Anchored to managed/ so an unrelated user "user-data" dir is preserved.
    ("managed", "user-data"),           # browser/managed/user-data — Chromium automation profile
)

# Path-anchored GLOB excludes: an ancestor sequence with wildcard components.
# Each entry is a tuple of path components where ``None`` matches any single
# component. Unlike _EXCLUDED_PARENT_CHILD (a fixed adjacent pair), this expresses
# "<fixed>/<fixed>/<anything>/<fixed>" shapes.
#
# kanban/boards/<board-slug>/workspaces/ holds EPHEMERAL per-task scratch checkouts
# (git clones, .venv, node_modules, caches) that the kanban runtime creates and
# REAPS as tasks finish. They are large (multi-GB) and regenerable, and because
# they are reaped concurrently a backup walking them races the reaper: os.walk
# enumerates a file, the workspace is torn down, and the read fails — one
# "[Errno 2] No such file or directory" warning per file, thousands per run, all
# benign but drowning the real warnings in the log.
#
# The QUICK tier already treats these as regenerable (see the "/workspaces/" skip
# in the state-snapshot walker); this brings the FULL tier in line so both tiers
# agree on what a board restore needs: the board DBs + metadata, not the scratch.
_EXCLUDED_PATH_GLOBS = (
    ("kanban", "boards", None, "workspaces"),   # ephemeral per-task scratch checkouts
)

# ROOT-anchored scratch trees: each entry is a tuple of fnmatch patterns matched
# against the FIRST path components only, so a same-named dir deeper in the tree
# (e.g. a skill's own ``worktrees/`` folder) is still backed up.
#
# 2026-09-27: the Sunday full tier grew from 1,111,844 files (09-20) to 14,840,610
# and was still zipping 3.7 h in (113 GB partial). Measured by ``find``: the default
# board's ``kanban/workspaces`` 7.4M (the ``kanban/boards/*/workspaces`` glob above
# does not cover the default board, which lives at the root), ``.worktrees/argus``
# 4.4M, two dead 09-25 ``var/ramscratch-stage-*`` evacuation copies 5.1M and
# ``var/subvps-stage`` 0.5M. All are regenerable scratch: git checkouts/worktrees
# created and reaped by the kanban/review runtimes, one-off staging copies, and the
# sub-VPS rsync stage (its contents are backed up from the boxes by restic).
#
# Root ``wt/`` and ``worktrees/`` are deliberately NOT listed (~0.25M files each): they
# are hand-made operator worktrees, not runtime-reaped. A 2026-09-27 census found 30 of
# 77 entries holding work that exists nowhere else (dirty tracked edits, untracked
# evidence/tests, commits on no remote), and Time Machine excludes both trees, so the
# full tier is their only copy (t_e95deca8).
_EXCLUDED_ROOT_PATH_GLOBS = (
    ("kanban", "workspaces"),       # default-board per-task scratch workspaces
    ("kanban", "worktrees"),        # default-board per-task git worktrees
    (".worktrees",),                # review/verifier worktrees (argus, per-task)
    ("var", "ramscratch-stage-*"),  # RAM-disk evacuation staging copies
    ("var", "subvps-stage"),        # sub-VPS rsync staging mount (restic-covered)
    # 2026-10-04: rotated every few minutes by their writers, so a multi-hour full walk lists
    # files that are gone by the time the zip reaches them. Both are rebuilt from durable state:
    ("var", "subs-portal", "site", "shards"),  # subs.ace bake output (rebuilt from ledger.db)
    ("var", "pin-surfaces"),        # pin-factory witness captures (rewritten every gateway boot)
    # 2026-10-18 (t_5bea54fb): the Sunday full listed 6,973,690 files and was killed 8 h 49 m in. A names-only
    # census through this walker: var/scratch 3.79 M (offbox-ci's per-PR `git archive` exports orphaned by early
    # exits), var/gh-app per-call state 1.14 M (30 s TTL, never pruned). Each row below is regenerable:
    ("var", "scratch"),                     # per-run scratch (offbox-ci tree exports, removed after each run)
    ("var", "gh-app", "readcache"),         # gh-shim 30 s read floor, one file per (lane, cwd, argv)
    ("var", "gh-app", "callers"),           # gh-shim per-caller request history, 1 h window
    ("var", "gh-app", "raw"),               # gh-shim read-after-write marks, 330 s window
    # 2026-10-21 (crons.ace backup-deadman: full tier 6.97 M files killed 8 h 49 m in on 10-18, no full since
    # 09-27): a names-only walk through this walker still listed 1.59 M files against the 09-20 good full's
    # 1.11 M. The two largest regenerable trees under var/ were not excluded:
    ("var", "gh-app", "etag"),              # gh-shim ETag cache, 93 k files, 1 h TTL (S7 markers), rewritten per call
    ("var", "oneshot", "*"),                # per-card scratch SUBDIRS under oneshot/ (109 k files, the cards are done);
                                            # the loose operator one-shot scripts directly in var/oneshot/ stay in
    ("var", "lines-portal", "repos"),       # lines.ace's repo clones (its scripts + certs stay in)
    ("var", "graphify"),                    # code-graph builds (rebuilt from the repos)
    ("mirrors",),                           # bare git mirrors of GitHub repos (`kanban clone` objects)
    ("runtime", "hermes-agent"),           # deploy checkout of the fork, advanced by fleet/deploy.sh
    ("kanban", "workspaces-aside"),         # parked kanban scratch workspaces (same class as workspaces/)
    ("state", "test-gate", "cache"),        # test-gate PASS cache, keyed by tree hash
    # 2026-10-18 (Apollo ruling, t_5bea54fb): 420.6 GiB of sub-VPS failure evidence, 59 % of the post-fix full. Its
    # off-box copy is the weekly forensics lane (forensics-weekly-archive.sh -> NAS tank/backups/forensics,
    # forensics-archive-deadman.py), not this zip tier.
    ("forensics-archive",),                 # carried by the weekly forensics -> NAS lane
    # 2026-10-25 (t_7da95544): the 10-25 full would have carried 1,432,791 files / 367.3 GiB and was killed at the
    # 3600 s ceiling (~34 MB/s measured on the 09-27 and 10-04 fulls, so the ceiling carries ~115 GiB). Bytes rows:
    ("state", "backup", "*"),               # the backup's OWN staging + August pre-restart state.db copies (13.7 GiB);
                                            # heartbeat/receipt files directly in state/backup/ stay in
    ("profiles", "*", "incidents"),         # profile incident captures (aegis: one 09-12 sqlite case, 82 GiB)
    ("profiles", "*", "sessions"),          # per-profile session transcripts (restic machine lane, nightly)
    ("var", "lcm-dedup-*"),                 # September LCM dedup/replay one-off pre/post copies (24 GiB)
    ("var", "lcm-prune-*"),                 # September LCM prune one-off pre-prune copy (10 GiB)
    ("state", "blackbox-backfill-bak-*"),   # 09-24 blackbox backfill rollback copies (3.3 GiB)
    ("var", "work-delivery-drift-cache"),   # bare git mirrors work-delivery-drift.py re-fetches (6.3 GiB)
    ("var", "ledger-snap"),                 # restic lane's integrity-checked COPY of var/ledger/ledger.db (4 GiB)
    ("blackbox", "pre-*"),                  # blackbox pre-repair/pre-backfill rollback copies (4.4 GiB)
    ("profiles", "*", "blackbox"),          # per-profile turn telemetry (daedalus 5.5 GiB); restic excludes it too
    ("var", "detached"),                    # detached-run.py run dirs + logs, self-pruned at 7 days (54 k files)
    # 2026-10-26 (t_87fd92a8): still 680 k files after the bytes cut against a 400 k target. File-count rows, each
    # a derived index, an API cache or a git mirror whose source of record is elsewhere:
    ("var", "prism", "index"),              # one json per Prism finding key (56 k); rebuilt from the signed record
                                            # mirror + route ledger by `prism-findings-route.py --index-backfill`
    ("state", "ci-job-durations", "jobs"),  # per-run GitHub Actions jobs cache (22 k), re-read from the API; the
                                            # measurement itself (var/ci-job-durations.json) stays in
    ("var", "pr-git-mirror"),               # bare GitHub mirrors for PR git facts (16 k), same class as mirrors/
    ("var", "mirror-ci"),                   # bare hermes-agent mirror for CI (8.7 k), same class as mirrors/
)

# ROOT-anchored FILE globs: one fnmatch pattern per path component and the same length as the path, so
# ``var/oneshot/*.tgz`` matches only files directly in var/oneshot/. 2026-10-25 (t_7da95544):
_EXCLUDED_ROOT_FILE_PATH_GLOBS = (
    ("var", "oneshot", "*.tgz"),            # land-home-pr.sh `git archive` exports shipped to ACE-AI (~190 MB each,
                                            # 176 of them = 28 GiB); regenerable from the PR ref
    ("state", "gitconfig-watch", "*.ndjson"),  # gcw_es / backstop_poller append-only event logs (22 GiB); the
                                            # restic machine lane excludes them for the same reason
    ("var", "ledger", "*.db.bak*"),         # ledger.db rollback copies left by repair cards (3.3 GiB)
    ("recovery", "*", "*-repair", "*.db"),  # incident repair workdirs' pre-apply/dry-run state.db copies (7.6 GiB);
                                            # the incident's reports and evidence next to them stay in
    # Per-profile hot SQLite stores (daedalus 23 GiB); restic carries them nightly, left_out_record names them.
    *(("profiles", "*", store) for store in PROFILE_HISTORY_STORES),
    # var/land-requests/<ulid>.done.json + .result.json pairs are NOT a path rule: see _is_stale_land_pair.
)

# 2026-10-26 (t_87fd92a8, Prism cc81fb1d8a06): one <ulid>.done.json + <ulid>.result.json pair per land request
# (26 k files). A done pair is NOT always history: a result whose status is ARMED/QUEUED is a live auto-merge
# intent, and readers decided current state from the pair files themselves, not from state/merge-ledger.jsonl:
# kanban_terminal_pending (6 h; its reader is deleted, t_94cefba1), apollo-land-autopilot re-arm (72 h),
# fleet-merge-horizon-watch (72 h), mq_eviction_watch (48 h). So only pairs whose NEWER half is older than every
# such horizon are pruned, both halves together, and a pair with a half missing or a <ulid>.parked.json (park()
# finishes the request but it stays live until .unparked.json) is kept. Queue files are never pruned.
_LAND_REQUEST_DIR = ("var", "land-requests")
_LAND_PAIR_SUFFIXES = (".done.json", ".result.json")
_LAND_PAIR_KEEP_S = 7 * 86400


def _is_stale_land_pair(hermes_root: Path, rel_path: Path, now: Optional[float] = None) -> bool:
    """True when *rel_path* is half of a finished land-request pair that no live reader can still need."""
    parts = rel_path.parts
    if len(parts) != 3 or parts[:2] != _LAND_REQUEST_DIR:
        return False
    sfx = next((s for s in _LAND_PAIR_SUFFIXES if parts[2].endswith(s)), None)
    uid = parts[2][: -len(sfx)] if sfx else ""
    if not uid:
        return False
    d = hermes_root.joinpath(*_LAND_REQUEST_DIR)
    if (d / f"{uid}.parked.json").exists() and not (d / f"{uid}.unparked.json").exists():
        return False
    try:
        newest = max((d / f"{uid}{s}").stat().st_mtime for s in _LAND_PAIR_SUFFIXES)
    except OSError:
        return False  # a half is missing: not provably a finished pair
    return (time.time() if now is None else now) - newest > _LAND_PAIR_KEEP_S

# Git checkouts below the root (any dir holding a ``.git`` file or dir, the root's own checkout excluded) carry
# only what exists nowhere else: tracked files that differ from HEAD plus every untracked file (t_e95deca8's
# unique work). Their tracked, unmodified files are in the repository and on its remotes. 2026-10-25
# (t_7da95544): root wt/ + worktrees/ alone were 549 k of the 1.43 M files the full tier listed. A checkout
# qualifies when its HEAD is reachable from a remote-tracking ref, or when it is a linked worktree directly
# under _DIRTY_ONLY_WORKTREE_ROOTS (its unpushed commits ride as a bundle, _WORKTREE_BUNDLE_ROOTS). Any other
# checkout, and any checkout git cannot answer for, is walked whole as before, so a git failure never drops work.
_DIRTY_ONLY_WORKTREE_ROOTS = ("wt", "worktrees")

# Root-level rollback copies of a DB (`kanban.db.bak-notify-sweep-<ts>`, `state.db.bak-<tag>`, ...). Pre-change
# rollback points written by sweeps and repair recipes, not state: the DB itself is in the archive (sqlite backup)
# and kanban.db has its own hourly tier. 2026-10-18: 68 of them at the root, 4.7 GB. Root-only, so a profile's own
# files are untouched; fnmatch on the basename.
_EXCLUDED_ROOT_FILE_GLOBS = ("*.db.bak*", "*.db.*.bak", "*.sqlite.bak*",
                             # t_7da95544: same class, other spellings (lcm.db.pre-replay-dedup-20260925 6.2 GB,
                             # state.db.broken-20260919-171433 3.7 GB + its -wal)
                             "*.db.pre-*", "*.db.broken-*")

# --- Generic exclude CLASSES (t_98bb8096). Each names where the data's other copy lives. ---
# Class 1, rollback copies of a SQLite DB at ANY depth (`<x>.db.bak*`, `<x>.db.<tag>.bak`, `<x>.sqlite.bak*`,
# `<x>.db.pre-*`, `<x>.db.broken-*`, `<x>.db-bak-*`). Second copy: the live sibling `<x>.db` in the same dir, which
# the archive carries via sqlite backup. Dropped ONLY while that sibling exists (_is_db_rollback_copy, walker-side),
# so a lone renamed DB is never lost. The root-only _EXCLUDED_ROOT_FILE_GLOBS above stays unconditional.
_DB_ROLLBACK_RE = re.compile(
    r"^(?P<db>.+?\.db)(?:\.bak.*|\..+\.bak|\.pre-.*|\.broken-.*|-bak-.*)$|^(?P<sq>.+?\.sqlite)\.bak.*$")

# Class 2, rollback DIRS directly under state/ or var/ (depth 2, root-anchored; see _EXCLUDED_ROOT_PATH_GLOBS).
# Second copy: the live tree they were copied from, itself in the archive.
_ROLLBACK_DIR_GLOBS = ("*-bak-[0-9]*", "*.pre-*", "*.broken-*")

# Class 3, incident/forensics capture DIRS at depth <= 3 (dir component index 0..2). Second copy: the weekly
# forensics -> NAS lane (forensics-weekly-archive.sh -> tank/backups/forensics), as for root forensics-archive/.
# Skill trees are user content, never captures, so a skill dir that merely shares the prefix is kept.
_CAPTURE_DIR_GLOBS = ("forensic-*", "forensics-*", "incident-capture-*")
_CAPTURE_DIR_MAX_DEPTH = 3
_CAPTURE_EXEMPT_ROOTS = frozenset({"skills", "skills-shared", "optional-skills"})

# Class 4, staging/export artifacts at any depth under state/ or var/: `*.partial` files (interrupted downloads/
# copies), `*-staging/` dirs and `export-*.tgz|.tar|.zip` files. Second copy: the source they were staged or
# exported from (the export is a re-runnable snapshot of it; a .partial is an incomplete duplicate).
_STAGING_ROOTS = frozenset({"state", "var"})
_STAGING_DIR_GLOB = "*-staging"
_STAGING_FILE_GLOBS = ("*.partial", "export-*.tgz", "export-*.tar", "export-*.zip")
# Append-only logs are NOT a class here: they are bounded at the writer (t_db7f0a2e), and hermes-home's weekly
# scripts/lints/backup-exclude-classes-lint.py reports regrowth.


def _live_db_of_rollback_copy(rel_path: Path) -> Optional[Path]:
    """The live DB a class-1 rollback copy was made from, by its name alone; None for any other name."""
    m = _DB_ROLLBACK_RE.match(rel_path.name)
    return rel_path.with_name(m.group("db") or m.group("sq")) if m else None


def _is_db_rollback_copy(hermes_root: Path, rel_path: Path) -> bool:
    """True when *rel_path* is a class-1 rollback copy whose live sibling DB exists in the same dir."""
    live = _live_db_of_rollback_copy(rel_path)
    try:
        return live is not None and (hermes_root / live).is_file()
    except OSError:
        return False


def _matches_class_dir(parts: tuple[str, ...]) -> bool:
    """Classes 2-4 on ANCESTOR components only (same discipline as _matches_path_glob): a FILE is never
    dropped because its own name looks like a rollback/capture/staging dir."""
    ancestors = parts[:-1]
    if len(ancestors) >= 2 and ancestors[0] in _STAGING_ROOTS and any(
            fnmatch.fnmatchcase(ancestors[1], g) for g in _ROLLBACK_DIR_GLOBS):
        return True
    if ancestors and ancestors[0] in _STAGING_ROOTS and any(
            fnmatch.fnmatchcase(a, _STAGING_DIR_GLOB) for a in ancestors[1:]):
        return True
    if ancestors and ancestors[0] not in _CAPTURE_EXEMPT_ROOTS and any(
            fnmatch.fnmatchcase(a, g) for a in ancestors[:_CAPTURE_DIR_MAX_DEPTH] for g in _CAPTURE_DIR_GLOBS):
        return True
    return False


def _is_staging_file(parts: tuple[str, ...]) -> bool:
    """Class 4 file rule: a staging/export artifact file anywhere under state/ or var/."""
    return len(parts) >= 2 and parts[0] in _STAGING_ROOTS and any(
        fnmatch.fnmatchcase(parts[-1], g) for g in _STAGING_FILE_GLOBS)

# Root-anchored ``cache/`` rules. ``$HERMES_HOME/cache/`` is the fleet's REGENERABLE
# scratch root (tool caches, telemetry cuts, per-incident capture dirs) — not agent
# state. Anchored to the FIRST path component so an unrelated nested ``cache`` dir a
# user keeps elsewhere in the tree is still backed up (same discipline as
# _EXCLUDED_PARENT_CHILD).
#
# Two rules, both learned the same way the ``state-snapshots`` exclusion was:
#
# 1. ``cache/forensic-*/`` — FORENSIC ARTIFACTS ARE NOT BACKUP MATERIAL. A forensic
#    capture is a DELIBERATELY TORN specimen preserved for analysis; it is expected to
#    fail ``PRAGMA integrity_check`` forever, by construction. 2026-09-20: the 7.3 GB
#    ``cache/forensic-native-snapshot-control-20260913/state.db`` (control snapshot from
#    the 09-12 state.db incident) rode into the Sunday full tier, and restore-verify
#    correctly reported ``sqlite integrity FAILED`` on it — failing the whole apollo
#    backup (exit 1) every single run. Measured on the real specimen: valid
#    ``SQLite format 3\0`` header, ``quick_check`` -> "2nd reference to page 598992".
#    The header is intact, so a magic-number bypass would NOT have caught it and a
#    damaged OPERATIONAL db must still fail. Excluding the artifact is the root fix;
#    an "ignore integrity failures" allowlist would blind the check that exists
#    precisely to refuse a corrupt blob.
#
# 2. ``cache/**/*.db`` — a SQLite DB living under the cache root is by definition
#    regenerable, and each one costs a full integrity_check on every restore-verify.
#    (Measured 2026-09-20: 0 such files present, so this is a forward guard against
#    the next capture dir, not a behavior change today.)
_CACHE_ROOT = "cache"
_FORENSIC_DIR_PREFIX = "forensic-"


def _is_excluded_cache_path(parts: tuple[str, ...]) -> bool:
    """Return True for paths under the root ``cache/`` dir that must not be archived.

    *parts* is a path relative to the hermes root. As with _EXCLUDED_DIR_PREFIXES, the
    ``forensic-`` prefix is matched on ANCESTOR components only, so a regular FILE whose
    own name starts with ``forensic-`` (e.g. the ``*.MOVED.txt`` breadcrumb left when an
    artifact is relocated) is preserved.
    """
    if not parts or parts[0] != _CACHE_ROOT:
        return False
    if any(part.startswith(_FORENSIC_DIR_PREFIX) for part in parts[1:-1]):
        return True
    return parts[-1].endswith(".db")

# Directory-NAME prefixes to skip anywhere in the tree. Browser-automation debug
# profiles (browser-access / CDP) are transient junk: they hold dozens of Chrome
# SQLite DBs (first_party_sets.db, History, Cookies, …) that a LIVE Chrome keeps
# exclusively locked — backing them up is both worthless on another machine and a
# hang risk (the SQLite safe-copy blocks on the browser's lock). The 30s
# busy_timeout in _safe_copy_db is the safety net; excluding them is the root fix.
_EXCLUDED_DIR_PREFIXES = (
    "chrome-",          # ALL ~/.hermes/chrome-* browser-automation profiles
    "chrome_",          #   (chrome-debug-*, chrome-amazon-*, browser-access personas…)
    "chrome-profile",
    "playwright-",      # playwright browser user-data dirs
    ".state-whole-", ".import-session-",  # where an import or a restore stages a state.db that is not whole yet
)

# File-name suffixes to skip

# Hermes-managed runtime downloads are regenerable. Match only profile roots:
# a deeper directory of the same name (such as a skill's models/) is user data.
_EXCLUDED_ROOT_DIRS = LOCAL_RUNTIME_ROOT_DIRS | (PM_RUNTIME_ROOT_DIRS - {"cache"})

# Browser Use CLI profile dir (browser.backend: browser-use): Chromium user-data with Login Data / Cookies;
# the secret caches and Photon sidecar token. Root-scoped like models/ — a skill's own browser_profiles/ is
# user data. Backup-only: do not fold into LOCAL_RUNTIME_ROOT_DIRS (clone-all identity contract).
_EXCLUDED_BACKUP_ROOT_DIRS = frozenset({"browser_profiles", *SECRET_CACHE_FILES})

# ``cache/`` at those same roots mixes regenerable state (model/plugin catalogs, stamps, browser
# profiles with locked SQLite, tool-output spill) with durable artifacts nothing can rebuild: media
# the gateway delivered to or received from the user (``gateway.platforms.base``'s media-delivery
# subdirs) and the grounded-citations evidence ledger. Only these subdirs are archived.
# ``claude-usage`` is the fleet's subscription-usage ledger (usage.ace), not a rebuildable cache.
_KEPT_CACHE_SUBDIRS = {
    "images", "audio", "videos", "documents", "screenshots", "citations", GENERATED_SUBDIR, "claude-usage"}


def _in_excluded_root_dir(rel_path: Path) -> bool:
    """True when *rel_path* is inside a regenerable tree at a profile-home root, a host-managed tree at
    the Hermes root, or is the bridge log."""
    parts = rel_path.parts
    root_entry = profile_root_entry(parts)
    if (root_entry in _EXCLUDED_ROOT_DIRS or root_entry in _EXCLUDED_BACKUP_ROOT_DIRS or is_proxy_token_path(parts)
            or parts[0] in HOST_MANAGED_ROOT_DIRS or is_profile_staging(parts)):
        return True
    if len(parts) >= 3 and parts[0] == "profiles":
        parts = parts[2:]
    return (parts in BRIDGE_LOG_PARTS or parts[:2] == PROVIDER_PLUGIN_SNAPSHOT_PARTS
            or (len(parts) >= 2 and parts[0] == "cache" and parts[1] not in _KEPT_CACHE_SUBDIRS))


# SQLite sidecars are excluded because ``*.db`` is snapshotted via ``sqlite3.backup()``:
# shipping the live WAL/SHM/journal alongside would pair a fresh snapshot with stale sidecar
# state and produce a torn restore on next open. They are regenerated on first connection.
_SQLITE_SIDECAR_SUFFIXES = (".db-wal", ".db-shm", ".db-journal")
# Disk images used as STAGING scratch by backup/sync lanes are containers for data whose real home
# is elsewhere: archiving one duplicates that data and dwarfs the agent state the backup protects.
# Live case (2026-08-09): ``var/subvps-staging.sparseimage``, a 42 GB case-sensitive APFS image
# ``sub-vps-backup-pull.py`` attaches to stage rsync from the sub-VPS boxes (backed up by restic),
# drove the Sunday full-tier bundle from ~15.8 GB to ~30 GB per agent and wedged the offsite lane.
_DISK_IMAGE_SUFFIXES = (".sparseimage", ".sparsebundle", ".dmg")
_EXCLUDED_SUFFIXES = (".pyc", ".pyo", *_SQLITE_SIDECAR_SUFFIXES, *_DISK_IMAGE_SUFFIXES)

# File names to skip (runtime state that's meaningless on another machine)
_EXCLUDED_NAMES = {".backup.lock", "gateway.pid", "cron.pid"}

# The desktop updater's pre-flight drops ``state.db.pre-update-emergency-<ts>.bak`` at the root
# — a backup artifact like ``backups/``. Prefix-matched because the name carries a timestamp;
# a plain ``.bak`` suffix rule would drop user files.
# Retired-WAL capture dirs (``<name>.retired-wal-<ts>-<pid>/``) are excluded whole: a
# ``sqlite3.backup()`` snapshot of the live db paired with the captured ``-wal`` is exactly the
# torn-restore hazard the sidecar exclusion below exists to prevent, and the capture is an
# operator-recovery artifact that must move as a unit (manifest + image + WAL), never partially.
_EXCLUDED_PREFIXES = (
    "state.db.pre-update-emergency-", "state.db.replaced-",  # .replaced-: what the update guard overwrote
    f"state.db{RETIRED_GENERATION_DIR_SUFFIX}",
)

# Files ``hermes import`` must never overwrite, matched by basename so root and named profiles are
# both covered. They hold runtime state namespaced to the SOURCE machine: ``gateway_state.json``
# drives the container-boot reconciler (a foreign value leaves the gateway stuck "starting" and
# disconnected from the Nous portal); PID/lock/registry files reference source PIDs. Mirrors
# ``container_boot._STALE_RUNTIME_FILES``; import filters too because older backups predate the
# backup-side exclusions.
_IMPORT_SKIP_NAMES = {"gateway_state.json", "gateway.pid", "cron.pid", "gateway.lock", "processes.json"}

# zipfile.open() drops Unix mode bits on extract; restore tightens these to 0600.
# vault.key / vault.json.enc: the local credential vault (agent/vault_store.py)
# IS included in backups (user-entered secrets, not regenerable — unlike the
# excluded browser-profile/ snapshot) but must come back owner-only.
_SECRET_FILE_NAMES = {".env", "auth.json", "state.db", "vault.key", "vault.json.enc"}

# Reserved archive subtree for memory-provider state OUTSIDE HERMES_HOME (e.g. ~/.honcho, via
# MemoryProvider.backup_paths()), stored and restored relative to the user's home; paths not
# under home are skipped.
_EXTERNAL_PREFIX = "_external/"


class BackupInProgressError(RuntimeError):
    """Raised when another process already owns the Hermes backup slot."""


class _SQLiteSnapshotError(RuntimeError):
    pass


@contextmanager
def _backup_operation_lock(hermes_home: Path, timeout_seconds: float = 0.25):
    """Acquire one cross-process backup slot for full and quick snapshots."""
    lock_path = hermes_home / ".backup.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+b")
    acquired = False
    deadline = time.monotonic() + max(0.0, timeout_seconds)
    try:
        if os.name == "nt":
            import msvcrt
            if lock_path.stat().st_size == 0:
                handle.write(b" ")
                handle.flush()
            def _lock_op(flag: int) -> None:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), flag, 1)
            lock_flag, unlock_flag = msvcrt.LK_NBLCK, msvcrt.LK_UNLCK
        else:
            import fcntl
            def _lock_op(flag: int) -> None:
                fcntl.flock(handle.fileno(), flag)
            lock_flag, unlock_flag = fcntl.LOCK_EX | fcntl.LOCK_NB, fcntl.LOCK_UN
        while not acquired:
            try:
                _lock_op(lock_flag)
                acquired = True
            except OSError:
                if time.monotonic() >= deadline:
                    raise BackupInProgressError("another Hermes backup is already running")
                time.sleep(0.05)
        with copy_out_run():  # one holder of the slot is one run: what it folded, it leaves out
            yield
    finally:
        if acquired:
            with suppress(OSError):
                _lock_op(unlock_flag)
        handle.close()


def _collect_memory_provider_external_paths() -> list[Path]:
    """Existing paths the active memory provider declares via ``backup_paths()``; ``[]`` on any
    provider failure (backup must never fail because of a flaky plugin)."""
    try:
        from plugins.memory import _get_active_memory_provider, load_memory_provider
        active = _get_active_memory_provider()
        provider = load_memory_provider(active) if active else None
    except Exception:
        return []
    if provider is None:
        return []
    try:
        declared = provider.backup_paths() or []
    except Exception as exc:
        logger.warning("backup_paths() failed for memory provider %r: %s", active, exc)
        return []
    out: dict[Path, Path] = {}  # resolved -> first declared spelling
    for raw in declared:
        try:
            p = Path(raw).expanduser()
        except Exception:
            continue
        if not p.exists():
            continue
        try:
            resolved = p.resolve()
        except (OSError, ValueError):
            continue
        out.setdefault(resolved, p)
    return list(out.values())


def _iter_external_files(base: Path) -> list[Path]:
    """Regular files under *base* (a file or a directory), skipping symlinks, caches, and pyc."""
    if base.is_file() and not base.is_symlink():
        return [base]
    if not base.is_dir():
        return []
    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        dirnames[:] = prune_backup_staging(
            Path(dirpath), [d for d in dirnames if d not in _EXCLUDED_DIRS])
        files.extend(fp for fp in (Path(dirpath) / f for f in filenames)
                     if not (_is_non_regular_path(fp) or fp.name in _EXCLUDED_NAMES
                             or fp.name.endswith(_EXCLUDED_SUFFIXES) or is_database_sidecar(fp)))
    return files


def _matches_path_glob(parts: tuple[str, ...]) -> bool:
    """Return True if *parts* has an ANCESTOR sequence matching _EXCLUDED_PATH_GLOBS.

    ``None`` in a pattern is a single-component wildcard. Only ancestor
    components (``parts[:-1]``) are tested so a regular file whose own name
    happens to equal the pattern's last component is never excluded — the same
    ancestor-only discipline used for _EXCLUDED_DIR_PREFIXES.
    """
    ancestors = parts[:-1]
    for pattern in _EXCLUDED_ROOT_PATH_GLOBS:
        if len(ancestors) >= len(pattern) and all(
            fnmatch.fnmatchcase(ancestors[j], pat) for j, pat in enumerate(pattern)
        ):
            return True
    for pattern in _EXCLUDED_PATH_GLOBS:
        n = len(pattern)
        for i in range(len(ancestors) - n + 1):
            if all(
                pat is None or ancestors[i + j] == pat
                for j, pat in enumerate(pattern)
            ):
                return True
    return False


def _is_non_regular_path(path: Path) -> bool:
    """True for symlinks, sockets, devices, and other non-regular filesystem entries.

    A failed ``lstat`` is not treated as an exclusion: the archive writer must see the path and
    report the read failure instead of silently claiming a complete backup.
    """
    try:
        return not stat.S_ISREG(path.lstat().st_mode)
    except OSError:
        return False


def _is_link_path(path: Path) -> bool:
    """True for symlinks and Windows junctions/reparse points — the only
    directory entries a strict walk must never descend (os.walk already
    refuses POSIX dir symlinks; this also covers junctions, which it follows)."""
    try:
        info = path.lstat()
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode):
        return True
    return os.name == "nt" and bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _should_exclude(rel_path: Path) -> bool:
    """Return True if *rel_path* (relative to hermes root) should be skipped."""
    parts = rel_path.parts
    if _in_excluded_root_dir(rel_path) or is_import_staging(rel_path.name):  # a file: a killed import's copy
        return True
    # Prefix-excluded dirs are matched on ANCESTOR components only: a regular file whose own
    # name starts with ``chrome-`` is preserved.
    if any(part.startswith(_EXCLUDED_DIR_PREFIXES) for part in parts[:-1]):
        return True
    # ``hermes-agent`` only matches at the root level; nested same-named dirs are preserved.
    if any(p in _EXCLUDED_DIRS and (p != "hermes-agent" or p == parts[0]) for p in parts):
        return True
    if any(parts[i] == parent and parts[i + 1] == child
           for parent, child in _EXCLUDED_PARENT_CHILD for i in range(len(parts) - 1)):
        return True
    if _matches_path_glob(parts) or _is_excluded_cache_path(parts):
        return True
    if _matches_class_dir(parts) or _is_staging_file(parts):
        return True
    name = rel_path.name
    if len(parts) == 1 and any(fnmatch.fnmatchcase(name, g) for g in _EXCLUDED_ROOT_FILE_GLOBS):
        return True
    if any(len(parts) == len(pattern) and all(fnmatch.fnmatchcase(p, g) for p, g in zip(parts, pattern))
           for pattern in _EXCLUDED_ROOT_FILE_PATH_GLOBS):
        return True
    return name in _EXCLUDED_NAMES or name.startswith(_EXCLUDED_PREFIXES) or name.endswith(_EXCLUDED_SUFFIXES)


def _iter_backup_files(hermes_root: Path, out_path: Path, skipped_dirs: Optional[set] = None):
    """Yield ``(abs_path, rel_path)`` for every file a full backup should hold.

    The one owner of the walk policy (directory pruning so os.walk never descends a multi-GB
    excluded tree, the root-only ``hermes-agent`` carve-out, root runtime trees, per-file rules),
    shared by ``hermes backup`` and the pre-update path so they can never drift.
    """
    sweep_backup_folders(hermes_root, out_path.parent, _PRE_UPDATE_BACKUPS_DIR)
    own_archives = {path.resolve() for path in (out_path, *kept_incomplete(out_path))}
    # Innermost enclosing git checkout of the current dir: (its rel parts, clean tracked paths or None).
    checkouts: list[tuple] = []
    for dirpath, dirnames, filenames in os.walk(hermes_root, followlinks=False):
        rel_dir = Path(dirpath).relative_to(hermes_root)
        is_root = rel_dir == Path(".")
        while checkouts and rel_dir.parts[:len(checkouts[-1][0])] != checkouts[-1][0]:
            checkouts.pop()
        if not is_root and (".git" in dirnames or ".git" in filenames):
            checkouts.append((rel_dir.parts, _checkout_clean_tracked(Path(dirpath), rel_dir.parts)))
        co_parts, clean = checkouts[-1] if checkouts else ((), None)
        kept = [
            d for d in dirnames
            if (d not in _EXCLUDED_DIRS or (d == "hermes-agent" and not is_root))
            and not _in_excluded_root_dir(rel_dir / d)
            and not d.startswith(_EXCLUDED_DIR_PREFIXES)
            and not any(rel_dir.name == parent and d == child for parent, child in _EXCLUDED_PARENT_CHILD)
            and not _matches_path_glob((*(rel_dir / d).parts, "_"))
            and not _is_excluded_cache_path((*(rel_dir / d).parts, "_"))
            and not _matches_class_dir((*(rel_dir / d).parts, "_"))]
        if skipped_dirs is not None:
            skipped_dirs.update(str(rel_dir / d) for d in set(dirnames) - set(kept))
        # No walk may follow a junction.
        dirnames[:] = prune_backup_staging(
            Path(dirpath), [name for name in kept if not _is_link_path(Path(dirpath) / name)])
        for fname in filenames:
            rel = rel_dir / fname
            fpath = hermes_root / rel
            # zipfile.write() follows file symlinks, so skip links before any archive write can
            # copy data from outside HERMES_HOME; never archive the output zip into itself (its open
            # staging directory is pruned above: a re-scan runs while that file is growing).
            if (_should_exclude(rel) or _is_stale_land_pair(hermes_root, rel)
                    or _is_db_rollback_copy(hermes_root, rel) or is_database_sidecar(fpath)):
                continue
            if clean and Path(*rel.parts[len(co_parts):]).as_posix() in clean:
                continue  # tracked + unmodified in a git checkout: the repository and its remotes have it
            if _is_non_regular_path(fpath):
                continue
            with suppress(OSError, ValueError):
                if fpath.resolve() in own_archives:
                    continue
            yield fpath, rel


def _checkout_clean_tracked(checkout: Path, rel_parts: tuple) -> Optional[frozenset]:
    """Tracked paths of a git checkout that match HEAD (posix, checkout-relative); None = walk it whole.

    Qualifies (see _DIRTY_ONLY_WORKTREE_ROOTS): HEAD reachable from a remote-tracking ref, or a linked worktree
    directly under a dirty-only root (its unpushed commits are bundled). None otherwise, and on any git failure.
    """
    try:
        bundled = (len(rel_parts) == 2 and rel_parts[0] in _DIRTY_ONLY_WORKTREE_ROOTS
                   and (checkout / ".git").is_file())
        if not bundled:
            ahead = _worktree_git(checkout, "rev-list", "--count", "HEAD", "--not", "--remotes")
            if ahead.returncode != 0 or ahead.stdout.strip() != "0":
                return None
            # `--not --remotes` with no remote-tracking refs at all counts every commit, so "0" means HEAD is on one
        # -v prefixes each path with its index flag: `h` assume-unchanged, `S` skip-worktree, `s` both. `git diff HEAD`
        # does not report working-tree edits to those files, so only a plain `H` entry is ever "clean": every other
        # flag is carried like any modified file (Prism a5c80df2341e, 5cdbb59d31bc; the live tree pins cron/jobs.json
        # skip-worktree).
        tracked = _worktree_git(checkout, "ls-files", "-v", "-z")
        changed = _worktree_git(checkout, "diff", "-z", "--name-only", "--no-renames", "HEAD")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    if tracked.returncode != 0 or changed.returncode != 0:
        return None
    clean = set()
    for row in tracked.stdout.split("\0"):
        if len(row) < 3 or row[1] != " ":
            continue
        flag, path = row[0], row[2:]
        if flag != "H":
            continue
        clean.add(path)
    return frozenset(clean) - {p for p in changed.stdout.split("\0") if p}


# --- SQLite safe copy ---

def _snapshot_db(src: Path, dst: Path) -> bool:
    """WAL-safe snapshot of *src* into *dst*, a ``state.db`` with what its session files hold. False when none can be made, or, with *dst* kept, when a board lacks its moved comments."""
    if _is_store_file(src):
        admin = open_store_admin(src)
        copied = not isinstance(admin, AdminUnsupported) and whole_store_copy(admin.backup_to, src, dst)
    else:
        copied = _safe_copy_db(src, dst)
    if not copied:
        dst.unlink(missing_ok=True)
        return False
    return whole_copy(src, dst)


def _discard_failed_zip_members(zf: zipfile.ZipFile, filelist_len: int) -> None:
    """Drop the member(s) created by a failed write, both from the central directory and the file.

    ZipFile.write finalizes its destination member while unwinding a source-read
    failure, so the partial bytes can otherwise become a CRC-valid archive member.
    This runs immediately after that failed write, so the dropped bytes are the tail
    of the file: truncate at the first dropped local header and rewind start_dir so
    later members overwrite it. Leaving the bytes (with a valid local header) would
    still expose a ghost member to streaming readers. Rebuilding NameToInfo from the
    surviving file list also restores the previous entry when a duplicate name failed.
    """
    if len(zf.filelist) <= filelist_len:
        return
    offset = zf.filelist[filelist_len].header_offset
    zf.fp.seek(offset)
    zf.fp.truncate()
    zf.start_dir = offset
    del zf.filelist[filelist_len:]
    zf.NameToInfo.clear()
    zf.NameToInfo.update((info.filename, info) for info in zf.filelist)


# Already-compressed payloads gain ~nothing from deflate and cost its full CPU pass: STORE them (t_5bea54fb,
# the Sunday full ran single-threaded deflate-6 over every byte). Suffix match, lower-cased.
_STORED_SUFFIXES = frozenset({
    ".gz", ".tgz", ".zst", ".br", ".xz", ".bz2", ".lz4", ".zip", ".gpg", ".age", ".7z", ".whl", ".jar",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".heic", ".avif",
    ".mp3", ".m4a", ".aac", ".ogg", ".opus", ".flac", ".mp4", ".m4v", ".mov", ".mkv", ".webm",
    ".pdf", ".epub", ".pack",
})


def _write_zip_file(zf: zipfile.ZipFile, path: Path, arcname: str) -> None:
    """Write one member while keeping a failed partial write out of the central directory."""
    filelist_len = len(zf.filelist)
    stored = Path(arcname).suffix.lower() in _STORED_SUFFIXES
    try:
        if stored:
            zf.write(path, arcname=arcname, compress_type=zipfile.ZIP_STORED)
        else:
            zf.write(path, arcname=arcname)
    except Exception:
        _discard_failed_zip_members(zf, filelist_len)
        raise


def _zip_sqlite_snapshot(zf: zipfile.ZipFile, abs_path: Path, rel_path: Path, out_path: Path,
                         on_db_failure=lambda _rel: None, on_error=lambda _rel, _why: None) -> Optional[int]:
    """Add a WAL-safe snapshot of *abs_path* to *zf*; return its byte size, or None when there is none to add.

    Staged beside the output zip: /tmp may be a small tmpfs that cannot hold large databases. The backup API copies
    a damaged database without an error: its copy is added, and named through ``on_error``.
    """
    with staged_backup_file(out_path.parent, "snapshot.db") as tmp_db:
        warn_legacy_backup_file(abs_path)
        if not _snapshot_db(abs_path, tmp_db):
            on_db_failure(rel_path)
            if not tmp_db.exists():
                return None
        elif not (check := verify_sqlite_integrity(tmp_db))["valid"]:
            on_error(rel_path, f"archived, but the database is damaged ({check['message']})")
        with keeping_copy(abs_path):
            _write_zip_file(zf, tmp_db, str(rel_path))
        return tmp_db.stat().st_size


def _write_zip_entries(
    zf: zipfile.ZipFile, files_to_add: list[tuple[Path, Path]], out_path: Path,
    *, on_db_failure, on_error, on_progress, track_bytes: bool, on_vanished=None) -> int:
    """Add every ``(abs_path, rel_path)`` to *zf*, WAL-safe for a database; return bytes archived. A session's file this run folded into its copy of ``state.db`` is left out: that copy is made first (a home's own files are listed before its folders).

    ``on_db_failure(rel_path)`` runs when a SQLite snapshot fails (may raise to abort);
    ``on_error(rel_path, exc)`` records a read failure; ``on_progress(i)`` fires every 500 files;
    ``track_bytes`` stats plain files for the size total. ``on_vanished(rel_path)``, when given,
    takes a plain file that no longer exists (deleted after the scan listed it) instead of
    ``on_error``: nothing is missing from the archive that still exists on disk.
    """
    total_bytes = 0
    for i, (abs_path, rel_path) in enumerate(files_to_add, 1):
        try:
            if is_database_file(abs_path):
                # Under another name it is one more file that could not be read, not a reason to abort the run.
                failed = on_db_failure if abs_path.suffix == ".db" else lambda rel: on_error(rel, "SQLite safe copy failed")
                size = None if folded_into_copy(abs_path) else _zip_sqlite_snapshot(
                    zf, abs_path, rel_path, out_path, failed, on_error)
                if size is None:
                    continue
                total_bytes += size
            else:
                try:
                    warn_legacy_backup_file(abs_path)
                    _write_zip_file(zf, abs_path, str(rel_path))
                except FileNotFoundError:
                    if on_vanished is None or abs_path.exists():
                        raise
                    on_vanished(rel_path)
                    continue
                if track_bytes:
                    total_bytes += abs_path.stat().st_size
        except (PermissionError, OSError, ValueError) as exc:
            on_error(rel_path, exc)
            continue
        if i % 500 == 0:
            on_progress(i)
    return total_bytes


def _print_capped(header: str, lines: list[str], indent: str) -> None:
    """Print *header*, then at most 10 of *lines* (each prefixed by *indent*) and a "... and N more" tail."""
    print(header)
    for line in lines[:10]:
        print(f"{indent}{line}")
    if len(lines) > 10:
        print(f"{indent}... and {len(lines) - 10} more")


# --- Backup ---

_RUN_BACKUP_PREFIX = "hermes-backup-"


def _resolve_backup_output_path(output: Optional[str]) -> Path:
    """Turn ``--output`` (file, directory, or None) into a ``.zip`` path whose parent exists;
    an unwritable path exits with a one-line error, not a traceback."""
    out_path = None
    default_name = f"{_RUN_BACKUP_PREFIX}{datetime.now().strftime('%Y-%m-%d-%H%M%S')}.zip"
    try:
        if output:
            out_path = Path(output).expanduser().resolve()
            if out_path.is_dir():
                out_path = out_path / default_name
        else:
            out_path = Path.home() / default_name
        if out_path.suffix.lower() != ".zip":
            out_path = out_path.with_suffix(out_path.suffix + ".zip")
        out_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"Error: cannot write backup to {output or out_path}: {exc}")
        raise SystemExit(1) from exc
    return out_path


def _collect_external_entries() -> tuple[list[tuple[Path, str]], list[str]]:
    """``([(abs_path, arcname)], [skipped])`` for the memory provider's external state, arc-named
    ``_external/<home-relative>``; paths outside home are skipped (containment + portability), as are
    the installation's proxy tokens where a provider declares the folder holding them."""
    home_dir, hermes_root = Path.home().resolve(), get_hermes_home()
    external_to_add: list[tuple[Path, str]] = []
    skipped_external: list[str] = []
    for base in _collect_memory_provider_external_paths():
        try:
            base.resolve().relative_to(home_dir)
        except (ValueError, OSError):
            skipped_external.append(str(base))
            continue
        for fpath in _iter_external_files(base):
            with suppress(ValueError, OSError):
                rel_to_home = fpath.resolve().relative_to(home_dir)
                if not external_lands_on_proxy_token(fpath, hermes_root):
                    external_to_add.append((fpath, _EXTERNAL_PREFIX + rel_to_home.as_posix()))
    return external_to_add, skipped_external


# Root operator worktree trees whose unpushed commits the full tier must carry.
# Their ``.git`` entry is only a ``gitdir:`` pointer into a parent repository
# (``~/.hermes/.git`` or the root ``hermes-agent`` checkout), and both ``.git``
# and the root ``hermes-agent`` repo are pruned from the walk, so the checked-out
# files alone cannot recover commits that exist on no remote (t_7ad1f73d). For each
# linked worktree with such commits the archive gets a ``git bundle`` of them plus a
# JSON sidecar naming the source repo (the bundle's prerequisites live there).
_WORKTREE_BUNDLE_ROOTS = ("wt", "worktrees")
_WORKTREE_BUNDLE_SUFFIX = ".git-unpushed.bundle"
_WORKTREE_BUNDLE_META_SUFFIX = ".git-unpushed.json"  # source repo, branch, remotes
_WORKTREE_GIT_TIMEOUT_S = 300


def _worktree_git(worktree: Path, *argv: str) -> "subprocess.CompletedProcess[str]":
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(
        ["git", "-C", str(worktree), *argv],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=_WORKTREE_GIT_TIMEOUT_S,
        env=env,
        check=False,
    )


def _iter_bundle_worktrees(root: Path) -> list[Path]:
    """Linked git worktrees (``.git`` is a pointer FILE) directly under the roots."""
    found: list[Path] = []
    for top in _WORKTREE_BUNDLE_ROOTS:
        base = root / top
        if base.is_symlink() or not base.is_dir():
            continue
        for child in sorted(base.iterdir()):
            if child.is_symlink() or not child.is_dir():
                continue
            if (child / ".git").is_file():
                found.append(child)
    return found


def _bundle_worktree_unpushed(worktree: Path, dest: Path) -> tuple[Optional[int], str]:
    """Write a bundle of commits reachable from HEAD but from no remote-tracking ref.

    Returns ``(count, "")`` where count 0 means nothing to bundle (no file written),
    or ``(None, reason)`` when git failed, so the caller reports it instead of
    silently shipping an archive without the commits.
    """
    try:
        head = _worktree_git(worktree, "rev-parse", "--symbolic-full-name", "HEAD")
        if head.returncode != 0:
            return None, (head.stderr or head.stdout).strip() or "rev-parse HEAD failed"
        count = _worktree_git(worktree, "rev-list", "--count", "HEAD", "--not", "--remotes")
        if count.returncode != 0:
            return None, (count.stderr or count.stdout).strip() or "rev-list failed"
        n = int(count.stdout.strip() or "0")
        if n == 0:
            return 0, ""
        refs = ["HEAD"]
        ref = head.stdout.strip()
        if ref.startswith("refs/heads/"):
            refs.append(ref)  # keep the local branch name, not just a detached HEAD
        made = _worktree_git(worktree, "bundle", "create", str(dest), *refs, "--not", "--remotes")
        if made.returncode != 0 or not dest.is_file():
            return None, (made.stderr or made.stdout).strip() or "git bundle create failed"
        return n, ""
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        return None, str(exc)


def _worktree_bundle_meta(worktree: Path, commits: int) -> dict[str, Any]:
    """Which repo a bundle belongs to: the bundle's prerequisites live there.

    Operator worktrees point into many different parent repos, and the ``.git``
    pointer file itself is not archived. Remote URLs are recorded without any
    ``user:token@`` userinfo so no credential lands in the backup.
    """
    meta: dict[str, Any] = {"commits": commits}
    try:
        meta["gitdir"] = (worktree / ".git").read_text(encoding="utf-8-sig", errors="replace").strip()
    except OSError:
        pass
    for key, argv in (
        ("head", ("rev-parse", "HEAD")),
        ("branch", ("rev-parse", "--symbolic-full-name", "HEAD")),
    ):
        try:
            res = _worktree_git(worktree, *argv)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if res.returncode == 0:
            meta[key] = res.stdout.strip()
    remotes: dict[str, str] = {}
    try:
        res = _worktree_git(worktree, "remote", "-v")
        for line in res.stdout.splitlines() if res.returncode == 0 else []:
            parts = line.split()
            if len(parts) >= 2:
                url = parts[1]
                scheme, sep, rest = url.partition("://")
                if sep and "@" in rest.split("/", 1)[0]:
                    url = scheme + sep + rest.split("@", 1)[1]
                remotes.setdefault(parts[0], url)
    except (OSError, subprocess.TimeoutExpired):
        pass
    meta["remotes"] = remotes
    return meta


def run_backup(args) -> bool:
    """Create a zip backup of the Hermes home directory.

    True when every selected file landed in the archive (or there was nothing to back up); False
    when the zip was written but is incomplete — it is kept so the rest can still be restored, and
    the caller turns False into exit status 1 so a cron/systemd timer never publishes a "successful"
    archive that is missing state.db. Hard failures keep raising ``SystemExit``.
    """
    require_file_tooling("`hermes backup`")
    hermes_root = get_default_hermes_root()

    if not hermes_root.is_dir():
        print(f"Error: Hermes home directory not found at {hermes_root}")
        sys.exit(1)
    refuse_linked_session_files(hermes_root, profiles=True)

    try:
        with _backup_operation_lock(hermes_root):
            return print_backup_residue(_run_backup_locked(args, hermes_root))
    except BackupInProgressError as exc:
        print(f"Error: {exc}")
        raise SystemExit(2) from exc
    except _PairArchiveError as exc:  # the partial zip was discarded; nothing published
        print(f"Error: {exc}. No archive written.")
        raise SystemExit(1) from exc


def _census_gate(files_to_add, census_out: str, gate_cmd: Optional[str]) -> None:
    """Write the would-carry census of THIS scan and let an external gate refuse the run before the zip opens.

    t_5bea54fb: the fleet runner's growth tripwire used to walk the tree itself and then let this command walk it
    again (>15 min each at load ~220). Reusing the scan's own list makes it one walk. Census shape (consumed by
    fleet-backup-rehome scripts/lib/full-tier-preflight.py --census-json): {"files", "bytes", "dirs":
    {"<dir, depth <= 2>": [files, bytes]}, "at"}. The gate is a command line run with no shell; its exit status
    is propagated as this command's exit status when nonzero (75 = refused, EX_TEMPFAIL), and no archive is made.
    """
    dirs: dict = {}
    files = size = 0
    for abs_path, rel in files_to_add:
        try:
            st = os.lstat(abs_path)
        except OSError:
            continue
        files += 1
        size += st.st_size
        parts = Path(rel).parts[:-1]
        for d in range(min(2, len(parts)) + 1):
            acc = dirs.setdefault("/".join(parts[:d]) or ".", [0, 0])
            acc[0] += 1
            acc[1] += st.st_size
    tmp = f"{census_out}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"files": files, "bytes": size, "dirs": dirs, "at": int(time.time())}, f)
    os.replace(tmp, census_out)
    print(f"Census: {files} files, {size} bytes -> {census_out}")
    if not gate_cmd:
        return
    import shlex
    rc = subprocess.run(shlex.split(gate_cmd), check=False).returncode
    if rc != 0:
        print(f"Census gate refused the backup (exit {rc}); no archive written.")
        raise SystemExit(rc)


def _run_backup_locked(args, hermes_root: Path) -> bool:
    """Write a full backup while the cross-process backup slot is held."""
    from hermes_cli.backup_keep_host import ROUTINES_PAUSED_LINE
    out_path = _resolve_backup_output_path(args.output)
    scan_started = time.monotonic()
    logger.info("backup phase=scan status=started")
    print(f"Scanning {display_hermes_home()} ...")
    skipped_dirs: set = set()
    files_to_add: list[tuple[Path, Path]] = list(_iter_backup_files(hermes_root, out_path, skipped_dirs))
    external_to_add, skipped_external = _collect_external_entries()
    errors = linked_store_errors(hermes_root)
    if not files_to_add and not external_to_add:
        logger.info("backup phase=scan status=empty duration_ms=%.1f", (time.monotonic() - scan_started) * 1000)
        if errors:  # a home whose only data is a store behind a link: nothing was backed up, and that is not success
            _print_capped("Backup incomplete: no archive written, the home's data is not in it:", errors, "  ")
            return False
        print("No files to back up.")
        return True

    file_count = len(files_to_add) + len(external_to_add)
    logger.info("backup phase=scan status=complete duration_ms=%.1f files=%d",
                (time.monotonic() - scan_started) * 1000, file_count)
    if getattr(args, "census_out", None):
        _census_gate(files_to_add, args.census_out, getattr(args, "census_gate", None))
    logger.info("backup phase=archive status=started files=%d", file_count)
    print(f"Backing up {file_count} files ...")
    vanished: list[str] = []  # listed by the scan, deleted before the write reached them
    worktree_bundles: list[tuple[str, int]] = []  # (arcname, unpushed commit count)
    t0 = time.monotonic()

    def _progress(i: int) -> None:
        print(f"  {i}/{file_count} files ...")
        logger.info("backup phase=archive status=progress completed=%d total=%d", i, file_count)

    def _publish_path() -> Path:
        nonlocal out_path
        out_path = manual_backup_destination(archive_path, out_path, errors)
        return out_path

    files_to_add, cron_homes = _split_cron_pairs(files_to_add)
    with _atomic_output_path(out_path, _publish_path) as archive_path, zipfile.ZipFile(
            archive_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        zf.comment = left_out = left_out_record(hermes_root)
        # ``--routines-paused``: the names of the jobs paused in the archive's copies (None: archive them as they are).
        paused_names: Optional[list[str]] = [] if getattr(args, "routines_paused", False) else None
        total_bytes = _write_zip_entries(
            zf, files_to_add, out_path, on_progress=_progress, track_bytes=True,
            on_db_failure=lambda rel: errors.append(f"{rel}: SQLite safe copy failed"),
            on_error=lambda rel, exc: errors.append(f"{rel}: {exc}"),
            on_vanished=lambda rel: vanished.append(str(rel)))
        captured: dict = {}  # store identity -> home it was archived from (Prism dafc6732ca54)
        total_bytes += _zip_cron_pairs(zf, hermes_root, cron_homes, out_path,
                                       lambda rel, exc: errors.append(f"{rel}: {exc}"), captured, paused_names)
        late_added = 0
        if vanished:
            # A rename looks like a vanish here: the old path is gone and the new one was never
            # listed. Re-scan once and archive what the first scan did not list, so moved data
            # still lands and only a true deletion stays a WARN.
            listed = {str(rel) for _, rel in files_to_add}
            late, late_homes = _split_cron_pairs(list(_iter_backup_files(hermes_root, out_path)))
            late = [(a, r) for a, r in late if str(r) not in listed]
            late_added = len(late)
            file_count += late_added
            total_bytes += _write_zip_entries(
                zf, late, out_path, on_progress=_progress, track_bytes=True,
                on_db_failure=lambda rel: errors.append(f"{rel}: SQLite safe copy failed"),
                on_error=lambda rel, exc: errors.append(f"{rel}: {exc}"),
                on_vanished=lambda rel: vanished.append(str(rel)))
            # Prism 3c9a7b0dc534: a store renamed with its profile is a pair the first pass never
            # saw; archive it as one unit too, never drop it with the rescan's homes.
            # Prism dafc6732ca54: a store renamed AFTER pass 1 archived it is skipped by identity
            # (``captured``), else it would import as a second, independently ticked store.
            total_bytes += _zip_cron_pairs(zf, hermes_root,
                                           [h for h in late_homes if h not in cron_homes],
                                           out_path, lambda rel, exc: errors.append(f"{rel}: {exc}"),
                                           captured, paused_names)
        total_bytes += _write_zip_entries(
            zf, [(abs_path, Path(arcname)) for abs_path, arcname in external_to_add], out_path,
            on_progress=_progress, track_bytes=True,
            on_db_failure=lambda rel: errors.append(f"{rel}: SQLite safe copy failed"),
            on_error=lambda rel, exc: errors.append(f"{rel}: {exc}"))

        # Unpushed commits of root operator worktrees (see _WORKTREE_BUNDLE_ROOTS).
        # Staged next to the output zip (same filesystem), deleted once written.
        for worktree in _iter_bundle_worktrees(hermes_root):
            rel_wt = worktree.relative_to(hermes_root)
            arcname = str(rel_wt) + _WORKTREE_BUNDLE_SUFFIX
            with tempfile.NamedTemporaryFile(
                suffix=".bundle", delete=False, dir=str(out_path.parent)
            ) as tmp:
                tmp_bundle = Path(tmp.name)
            tmp_bundle.unlink(missing_ok=True)  # git refuses to overwrite
            try:
                commits, reason = _bundle_worktree_unpushed(worktree, tmp_bundle)
                if commits is None:
                    errors.append(f"{rel_wt}: unpushed-commit bundle failed: {reason}")
                elif commits:
                    zf.write(tmp_bundle, arcname=arcname)
                    total_bytes += tmp_bundle.stat().st_size
                    zf.writestr(
                        str(rel_wt) + _WORKTREE_BUNDLE_META_SUFFIX,
                        json.dumps(_worktree_bundle_meta(worktree, commits), indent=2),
                    )
                    worktree_bundles.append((arcname, commits))
            except (PermissionError, OSError, ValueError) as exc:
                errors.append(f"{arcname}: {exc}")
            finally:
                tmp_bundle.unlink(missing_ok=True)
        errors += linked_while_copied(hermes_root, profiles=True)

    elapsed = time.monotonic() - t0
    zip_size = out_path.stat().st_size
    logger.info("backup phase=archive status=complete duration_ms=%.1f files=%d errors=%d vanished=%d bytes=%d",
                elapsed * 1000, file_count, len(errors), len(vanished), zip_size)
    print(f"\nBackup {'incomplete' if errors else 'complete'}: {out_path}\n"
          f"  Files:       {file_count}\n"
          f"  Original:    {_format_size(total_bytes)}\n"
          f"  Compressed:  {_format_size(zip_size)}\n"
          f"  Time:        {elapsed:.1f}s")
    if external_to_add:
        print(
            f"\n  Included {len(external_to_add)} memory-provider file(s) "
            f"stored outside {display_hermes_home()}."
        )

    if worktree_bundles:
        print(
            f"\n  Included {len(worktree_bundles)} worktree bundle(s) of unpushed "
            f"commits ({sum(n for _, n in worktree_bundles)} commits). Recover with "
            "`git fetch <file>.git-unpushed.bundle HEAD:recovered` in a clone of the repo "
            "named in the matching .git-unpushed.json."
        )

    if skipped_external:
        print(f"\n  Skipped {len(skipped_external)} memory-provider path(s) outside your home directory "
              "(not portable):\n" + "\n".join(f"    {p}" for p in sorted(skipped_external)[:10]))
    if skipped_dirs:
        print("\n  Excluded directories:\n" + "\n".join(f"    {d}/" for d in sorted(skipped_dirs)))
    print_left_out(left_out)
    if vanished:
        _print_capped(f"\n  WARN: {len(vanished)} file(s) were deleted after the scan listed them "
                      "(not archived, not an error):", vanished, "  ")
        print(f"  Re-scan archived {late_added} file(s) the first scan did not list (renamed or new).")
    if errors:
        _print_capped(f"\n  Archive kept, but {len(errors)} file(s) could not be added:", errors, "  ")
    else:
        print(f"\nRestore with: hermes import {out_path.name}")
    # Prune only after a complete archive: a timer hitting the same unreadable file every run must
    # not rotate the last good backups out in favour of incomplete ones.
    keep = getattr(args, "keep", 0)  # 0 / absent: never prune (non-CLI callers)
    if keep and not errors and out_path.name.startswith(_RUN_BACKUP_PREFIX):
        pruned = _prune_prefixed_zips(out_path.parent, _RUN_BACKUP_PREFIX, keep, "backup")
        if pruned:
            print(f"  Pruned {pruned} older {_RUN_BACKUP_PREFIX}*.zip (keeping {keep}).")
    if getattr(args, "routines_paused", False):  # last, so a status tail of the action carries it
        print(f"\n{ROUTINES_PAUSED_LINE}{len(paused_names or ())}")
    return not errors


# --- Import ---

def _import_skipped(rel: str, root: Path = Path()) -> bool:
    """Skip runtime and host-managed state, PM roots and SQLite sidecars. At publication,
    *root* also lets us check the actual destination of import state. A ``.db`` member is
    page-restored into the live file, and a sidecar from a different image would replay a foreign
    WAL on next open (older archives may ship these)."""
    try:
        parts = tuple(normalize_archive_parts(rel))
    except ValueError:
        return False  # A rejected traversal is still reported by the import itself.
    return (parts[-1] in _IMPORT_SKIP_NAMES or parts[0] in HOST_MANAGED_ROOT_DIRS or
            profile_root_entry(parts) in PM_RUNTIME_ROOT_DIRS or is_proxy_token_path(parts) or
            rel.endswith(_SQLITE_SIDECAR_SUFFIXES) or is_profile_staging(parts) or protected_destination(root.joinpath(*parts)))


def _import_member_rel(member: str, prefix: str) -> tuple[str, bool]:
    """Classify a member exactly as the restore does, for the integrity pre-flight: ``(rel, skipped)``. ``_external/``
    members are home-relative and left to the import's :class:`ExternalPlan` (declared paths, proxy tokens); the
    others are HERMES_HOME-relative after ``prefix``."""
    if member.startswith(_EXTERNAL_PREFIX):
        return member[len(_EXTERNAL_PREFIX):], False
    rel = member[len(prefix):] if prefix and member.startswith(prefix) else member
    return rel, _import_skipped(rel)


def _archived_record_name(member: str, prefix: str) -> str | None:  # the profile it records as deleted or renamed
    return archived_tombstone_name(archive_parts_or_empty(member.removeprefix(prefix)))


def _records_of_live_profiles(members: list[str], prefix: str, hermes_root: Path) -> set[str]:
    """Names live here whose record the backup carries: those records are neither checked nor restored."""
    records = {name for m in members if (name := _archived_record_name(m, prefix))}
    return {name for name in records if named_profile_is_live(hermes_root / "profiles" / name)}


def run_import(args) -> Optional[int]:
    """Restore a Hermes backup; return 1 on damaged archives or incomplete restores."""
    require_file_tooling("`hermes import`")
    zip_path = Path(args.zipfile).expanduser().resolve()

    if not zip_path.is_file():
        print(f"Error: File not found: {zip_path}")
        sys.exit(1)

    if not zipfile.is_zipfile(zip_path):
        print(f"Error: Not a valid zip file: {zip_path}")
        sys.exit(1)

    # The home this command operates under (the "Target:" display_hermes_home() prints):
    # get_default_hermes_root() would map a profile home back to <root> and restore the live root.
    hermes_root = get_hermes_home()

    with zipfile.ZipFile(zip_path, "r") as zf:
        # Validate
        ok, reason = _validate_backup_zip(zf)
        if not ok:
            print(f"Error: {reason}")
            sys.exit(1)

        prefix = _detect_prefix(zf)
        members = [n for n in zf.namelist() if not n.endswith("/")]
        file_count = len(members)

        print(f"Backup contains {file_count} files")
        print(f"Target: {display_hermes_home()}")
        if prefix:
            print(f"Detected archive prefix: {prefix!r} (will be stripped)")

        # Check for existing installation
        has_config = (hermes_root / "config.yaml").exists()  # config-reader: ok — profile marker for the backup scope (file tooling)
        has_env = (hermes_root / ".env").exists()

        if (has_config or has_env) and not args.force:
            print()
            print("Warning: Target directory already has Hermes configuration.")
            print("Importing will overwrite existing files with backup contents.")
            print()
            try:
                answer = input("Continue? [y/N] ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                print("\nAborted.")
                sys.exit(1)
            if answer not in {"y", "yes"}:
                print("Aborted.")
                return

        external = external_restore_roots(any(m.startswith(_EXTERNAL_PREFIX) for m in members)).plan(members, _EXTERNAL_PREFIX)
        # A name archived twice (a provider declaring a folder and a file in it) restores once, from its last copy.
        listed = list(dict.fromkeys(reversed(members)))[::-1]
        members = external.restorable(listed)  # judged before any member lands; the writer reports the rest
        # Refuse damaged archives before writing any user files; members the restore skips cannot block it.
        print("\nChecking archive integrity ...")
        live_records = _records_of_live_profiles(members, prefix, hermes_root)
        corrupt = _find_corrupt_members(zf, [m for m in members if not _import_member_rel(m, prefix)[1]
                                             and _archived_record_name(m, prefix) not in live_records])
        if corrupt:
            _print_capped(f"Error: backup archive is damaged ({len(corrupt)} member(s) fail to "
                          f"decompress or fail their CRC); nothing was restored:", corrupt, "  ")
            return 1

        refuse_linked_session_files(hermes_root, "Nothing was restored", profiles=True)  # the import log has its entry

        # Extract
        print(f"\nImporting {file_count} files ...")
        t0 = time.monotonic()
        from gateway.runtime_ownership import OwnershipConflict
        from hermes_cli.backup_keep_host import KeepHostRefused, keep_host_import
        try:  # the restore writes into a retired home as before the guard; the steps after it are guarded
            with restoring_profile_homes(), keep_host_import(args, zf, members, prefix, hermes_root, external.undo_names()) as keep_host:
                hermes_root.mkdir(parents=True, exist_ok=True)
                restored, restored_external, errors, skipped_runtime, db_shrunk, kanban_shrunk = _import_members(
                    zf, listed, prefix, hermes_root, file_count, keep_host, unchecked_records=live_records, external=external)
        except (OwnershipConflict, KeepHostRefused) as exc:
            print(f"\nImport refused; no files restored: {exc}")
            sys.exit(1)
        elapsed = time.monotonic() - t0
        external, errors = external.settled(errors)  # with the memory providers this import installed

        # Summary
        print()
        print(f"Import {'incomplete' if errors else 'complete'}: {restored} files restored in {elapsed:.1f}s")
        print(f"  Target: {display_hermes_home()}")

        if restored_external:
            print(
                f"\n  Restored {restored_external} memory-provider file(s) to "
                f"their original location(s) outside {display_hermes_home()}."
            )

        if errors:
            _print_capped(f"\n  Warnings ({len(errors)} files skipped):", errors, "")

        _print_replaced_data_warnings(db_shrunk, kanban_shrunk, _snapshot_recovery_hint)
        print_left_out(zf.comment)

        if skipped_runtime:
            print(
                f"\n  Preserved {len(skipped_runtime)} runtime state "
                f"file(s) (kept this machine's, not the backup's):"
            )
            for rel in sorted(skipped_runtime)[:10]:
                print(f"    {rel}")
            if len(skipped_runtime) > 10:
                print(f"    ... and {len(skipped_runtime) - 10} more")

        # Post-import: restore profile wrapper scripts
        profiles_dir = hermes_root / "profiles"
        restored_profiles = []
        if profiles_dir.is_dir():
            try:
                from hermes_cli.profiles import (
                    create_wrapper_script, check_alias_collision,
                    _is_wrapper_dir_in_path, _get_wrapper_dir,
                )
                for entry in sorted(profiles_dir.iterdir()):
                    if not entry.is_dir():
                        continue
                    profile_name = entry.name
                    # Only create wrappers for directories with config
                    if not (entry / "config.yaml").exists() and not (entry / ".env").exists():  # config-reader: ok — profile marker for the backup scope (file tooling)
                        continue
                    collision = check_alias_collision(profile_name)
                    if collision:
                        print(f"  Skipped alias '{profile_name}': {collision}")
                        restored_profiles.append((profile_name, False))
                    else:
                        wrapper = create_wrapper_script(profile_name)
                        restored_profiles.append((profile_name, wrapper is not None))

                if restored_profiles:
                    created = [n for n, ok in restored_profiles if ok]
                    skipped = [n for n, ok in restored_profiles if not ok]
                    if created:
                        print(f"\n  Profile aliases restored: {', '.join(created)}")
                    if skipped:
                        print(f"  Profile aliases skipped:  {', '.join(skipped)}")
                    if not _is_wrapper_dir_in_path():
                        print(f"\n  Note: {_get_wrapper_dir()} is not in your PATH.")
                        print('  Add to your shell config (~/.bashrc or ~/.zshrc):')
                        print('    export PATH="$HOME/.local/bin:$PATH"')
            except ImportError:
                # hermes_cli.profiles might not be available (fresh install)
                if any(profiles_dir.iterdir()):
                    print("\n  Profiles detected but aliases could not be created.")
                    print("  Run: hermes profile list  (after installing hermes)")

        # Guidance
        print()
        if not (hermes_root / "hermes-agent").is_dir():
            print("Note: The hermes-agent codebase was not included in the backup.")
            print("  If this is a fresh install, run: hermes update")

        if restored_profiles:
            gw_profiles = [n for n, _ in restored_profiles]
            print("\nTo re-enable gateway services for profiles:")
            for pname in gw_profiles:
                print(f"  hermes -p {pname} gateway install")

        # One rule: an import that did not finish starts nothing. A gateway would run on what it left behind (this
        # agent's old cron jobs, half a restore) and refuse the next run. Resuming the s6 gateway that
        # ``gateway_paused`` stopped is separate: it was running before.
        if errors:
            if not external.rerun:  # else the same import comes first
                print("This import did not finish, so it did not start a stopped gateway. To start one on what is "
                      "here now: hermes gateway start")
            print(external.incomplete(len(errors), args, zip_path))
            return 1
        _revive_gateway_after_import(hermes_root)
        print("Done. Your Hermes configuration has been restored.")


def _import_members(
    zf: zipfile.ZipFile, members: list[str], prefix: str, hermes_root: Path, file_count: int, keep_host=None, *, unchecked_records=frozenset(), external: ExternalPlan,
) -> tuple[int, int, list[str], list[str], _ShrunkDbs, _ShrunkDbs]:
    """Reserve all affected profiles before publishing even the first config file."""
    from cron.store_pair import pair_home
    from gateway.runtime_ownership import exclusive_maintenance
    root_res = hermes_root.resolve()
    homes = {hermes_root}
    for member in members:
        rel = member[len(prefix):] if prefix and member.startswith(prefix) else member
        if member.startswith(_EXTERNAL_PREFIX) or is_profile_staging(parts := Path(rel).parts):
            continue  # restored under $HOME, outside every runtime authority; a staging tree is never restored
        if len(parts) >= 3 and parts[0] == "profiles":
            home = hermes_root / parts[0] / parts[1]
            if home.resolve().is_relative_to(root_res):
                homes.add(home)
        if pair_home(parts) is not None:
            continue  # restored as a pair under the cron store's own lock
        target = hermes_root / rel
        if target.suffix == ".db" and target.resolve().is_relative_to(root_res) and not session_file_place(parts):
            homes.update([target.absolute().parent, target.resolve().parent])  # a session file's folder is no home
    homes.update(keep_host.homes() if keep_host else ())
    with exclusive_maintenance(homes):
        if not keep_host:
            record_plain_restore_start()
        restore = keep_host.around(_import_members_exclusive) if keep_host else _import_members_exclusive
        return restore(zf, members, prefix, hermes_root, file_count, unchecked_records=unchecked_records, external=external)


def _import_external_member(
    zf: zipfile.ZipFile, member: str, external: ExternalPlan, new_file_mode: int, errors: list[str]
) -> bool:
    """Publish one ``_external/`` member under the user's home; False when the plan left it out as a proxy token, or
    (with ``errors`` appended) refused it, its folder changed since, or it cannot be written."""
    if member in external.skipped:
        return False
    try:
        target = external.confirm(member)
    except ValueError as exc:
        errors.append(external.refusal(member, exc))
        return False
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        _extract_member_atomically(zf, member, target, new_file_mode)
        # External provider configs commonly hold credentials.
        if target.suffix in {".json", ".env", ".conf"} or target.name in _SECRET_FILE_NAMES:
            try:
                os.chmod(target, 0o600)
            except OSError:
                pass
        return True
    except (OSError, *_ZIP_MEMBER_READ_ERRORS) as exc:
        errors.append(external.refusal(member, exc))
        return False


def _import_members_exclusive(
    zf: zipfile.ZipFile, members: list[str], prefix: str, hermes_root: Path, file_count: int, keep_host=None, *, unchecked_records=frozenset(), external: ExternalPlan,
) -> tuple[int, int, list[str], list[str], _ShrunkDbs, _ShrunkDbs]:
    """Publish every member; return ``(restored, restored_external, errors, skipped_runtime, db_shrunk, kanban_shrunk)``.

    ``db_shrunk`` holds ``(rel, live_counts, imported_counts)`` for every session database the
    import replaced with one holding fewer rows — allowed, but never silently (#100960).
    ``kanban_shrunk`` is the same for a Kanban board with fewer tasks or events (#137157).
    """
    errors = []
    restored = 0
    restored_external = 0
    skipped_runtime: list[str] = []
    db_shrunk: _ShrunkDbs = []
    kanban_shrunk: _ShrunkDbs = []
    from cron import store_pair
    from cron.store_pair import pair_home
    cron_pairs: dict[tuple[str, ...], dict[str, str]] = {}
    # Resolved once: every member is published via a temp file, and mkstemp
    # would otherwise create newly restored files as 0600.
    new_file_mode = _default_new_file_mode()
    live_here = set(unchecked_records) | _records_of_live_profiles(members, prefix, hermes_root)  # pre-flight's stay skipped
    session_files = SessionFileMembers(zf, hermes_root)  # folded into their state.db, never written into a home

    for member in members:
        # ``_external/`` provider state restores home-relative (e.g. ~/.honcho/config.json), NOT under HERMES_HOME.
        if member.startswith(_EXTERNAL_PREFIX):
            if not member[len(_EXTERNAL_PREFIX):]:
                continue
            if _import_external_member(zf, member, external, new_file_mode, errors):
                restored += 1
                restored_external += 1
            if restored % 500 == 0:
                print(f"  {restored}/{file_count} files ...")
            continue

        rel = member[len(prefix):] if prefix and member.startswith(prefix) else member

        if not rel:
            continue

        try:
            parts = tuple(normalize_archive_parts(rel))
        except ValueError:
            errors.append(f"  {rel}: path traversal blocked")
            continue

        # Match integrity preflight, also checking the resolved destination and keep-host policy.
        if _import_skipped(rel, hermes_root) or (keep_host is not None and keep_host.skips(parts)) or (
                archived_tombstone_name(parts) in live_here):
            skipped_runtime.extend(() if is_profile_staging(parts) else (rel,))  # left out, not this host's
            continue

        # I4 (t_82c613d9): a cron store pair is restored as ONE unit after the loop, under
        # that store's lock. A stray ``runtime_state.db.*`` copy is never installed.
        store_home = pair_home(parts)
        if store_home is not None:
            if parts[-1] in (store_pair.JOBS_NAME, store_pair.DB_NAME):
                cron_pairs.setdefault(store_home, {})[parts[-1]] = member
            else:
                skipped_runtime.append(rel)
            continue

        target = hermes_root.joinpath(*parts)

        try:
            target.resolve().relative_to(hermes_root.resolve())
        except ValueError:
            errors.append(f"  {rel}: path traversal blocked")
            continue

        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.suffix == ".db" or _is_database_member(zf, member):
                # Count before the write: afterwards the rows this import
                # drops are gone and there is nothing left to compare.
                before = _count_session_rows(target)
                kanban_before = None if before else _count_kanban_rows(target)
                # Count the staged bytes, not the live file a writer may refill after the restore.
                count = _count_session_rows if before else _count_kanban_rows if kanban_before else None
                after = _import_db_member(zf, member, target, new_file_mode, count_staged=count, session_files=session_files)
                if before and after and after[1] < before[1]:
                    db_shrunk.append((rel, before, after))
                if kanban_before and after and (after[0] < kanban_before[0] or after[1] < kanban_before[1]):
                    kanban_shrunk.append((rel, kanban_before, after))
            elif keep_host is None or not keep_host.publish(zf, member, parts, target, new_file_mode):
                _extract_member_atomically(zf, member, target, new_file_mode)
            if keep_host is not None:
                keep_host.record_published(parts)
            if target.name == "config.yaml":  # extraction keeps the live file's mode
                drop_other_access(target)
            if target.name in _SECRET_FILE_NAMES:
                os.chmod(target, 0o600)
            restored += 1
        except (OSError, *_ZIP_MEMBER_READ_ERRORS) as exc:
            if keep_host is not None and keep_host.messaging_off and target.name == "config.yaml":
                keep_host.failed_configs.add(target.parent)
            errors.append(f"  {rel}: {exc}")

        if restored % 500 == 0:
            print(f"  {restored}/{file_count} files ...")

    for store_home, pair_members in cron_pairs.items():
        label = "/".join((*store_home, store_pair.CRON_DIR))
        # Same destination containment as the per-file path, BEFORE anything is written
        # (Prism dbf3e89fdfa5): a cron dir (or store home) linked outside hermes_root refuses.
        pair_dir = hermes_root.joinpath(*store_home, store_pair.CRON_DIR)
        try:
            # BOTH live members, not only those in the archive (Prism 4c71a06241bb): a
            # json-only restore rewrites the live db too.
            for target in (pair_dir, *(pair_dir / name for name in store_pair.PAIR_NAMES)):
                target.resolve().relative_to(hermes_root.resolve())
        except ValueError:
            errors.append(f"  {label}: path traversal blocked")
            continue
        try:  # refuses a db with no jobs.json (rows without definitions), store untouched
            hermes_root.joinpath(*store_home).mkdir(parents=True, exist_ok=True)
            restored += len(store_pair.restore_members(
                {name: (lambda m=m: zf.open(m)) for name, m in pair_members.items()},
                hermes_root.joinpath(*store_home),
                prepare=keep_host.pair_pauser(store_home) if keep_host is not None else None))
        except (OSError, ValueError, RuntimeError, *_ZIP_MEMBER_READ_ERRORS) as exc:
            errors.append(f"  {label}: {exc}")

    return restored, restored_external, errors + session_files.not_folded(), skipped_runtime, db_shrunk, kanban_shrunk


def _revive_gateway_after_import(hermes_root: Path) -> None:
    """Start an installed gateway service after a restore, best-effort and prompt-free.

    Bot tokens and cron jobs are inert without a gateway (a platform-less gateway is supported, so
    this is safe for any backup); failures print a manual fallback, never fail the import. Only
    revived when the restore landed in the default home or no other install exists: a sandbox or
    profile restore must not install a second gateway on the default service name.
    """
    native_default = _get_platform_default_hermes_home()
    if hermes_root != native_default and (any((native_default / marker).exists() for marker in ("config.yaml", ".env")) or (
            store_exists(profile_scope(home=native_default)))):
        print("\nRestored into a non-default home; leaving the gateway service alone to avoid clashing "
              f"with the install at {native_default}.\n"
              "To start a gateway for this home, run:  hermes gateway run")
        return
    try:
        from hermes_cli.gateway import _is_service_running
        from hermes_cli.gateway_setup_service import ensure_gateway_service
        if not _is_service_running():
            print()
            ensure_gateway_service(context="import")
    except Exception:
        # Import boundary: the restore already succeeded; any service failure prints the
        # manual fallback instead of failing the import.
        logger.debug("gateway revive after import failed", exc_info=True)
        print("\nStart the gateway to activate cron jobs and messaging:\n  hermes gateway run")


# --- Quick state snapshots (used by /snapshot slash command and hermes backup --quick) ---

# Critical state files (relative to HERMES_HOME) for quick snapshots; everything else is
# regeneratable or managed separately (skills, repo, transcripts; session SQLite files are added). Files OR
# directories (recursive); missing entries are skipped. Pairing data lives in platform JSON blobs
# outside state.db, so it is listed explicitly — ``hermes update`` snapshots this set (#15733).
_QUICK_STATE_FILES = (
    "state.db", "config.yaml", ".env", "auth.json", "cron/jobs.json", "cron/executions.db",
    "cron/runtime_state.db",  # cron runtime fields (t_94e91559): jobs.json is definitions-only
    "gateway_state.json", "channel_directory.json", "channel_aliases.json", "processes.json",
    "gateway/discord_message_recovery.db",  # Discord reconnect replay ledger
    # Per-profile user stores, destroyed if the update flow replaces the file and the post-update
    # schema-init re-creates an empty one (#52889). Skipped when outside HERMES_HOME.
    "projects.db",                      # per-profile project store
    "response_store.db",                # gateway conversation history / tool payloads
    "memory_store.db",                  # holographic memory facts/entities
    "verification_evidence.db",         # agent verification audit trail
    "kanban.db",                        # default board (back-compat <root>/kanban.db)
    "kanban/boards",                    # non-default boards (workspaces/ + attachments/ skipped as regenerable)
    # Pairing stores (generic + per-platform JSONs outside state.db)
    "pairing",                          # legacy location (gateway/pairing.py)
    "platforms/pairing",                # new location (gateway/pairing.py)
    "feishu_comment_pairing.json",      # Feishu comment subscription pairings
)

_QUICK_DEFAULT_KEEP = 20


def _quick_snapshot_root(hermes_home: Optional[Path] = None) -> Path:
    home = hermes_home or get_hermes_home()
    return home / _QUICK_SNAPSHOTS_DIR


def _newest_first(root: Path, keep_entry) -> list[Path]:
    """Entries of *root* passing ``keep_entry``, newest (by name) first; ``[]`` if *root* is missing."""
    if not root.exists():
        return []
    return sorted(filter(keep_entry, root.iterdir()), key=lambda p: p.name, reverse=True)


# Kept in sync with ``_QUICK_STATE_FILES`` and ``cron/jobs.py``'s ``JOBS_FILE``.
_CRON_JOBS_REL = "cron/jobs.json"
_CRON_RUNTIME_REL = "cron/runtime_state.db"


def _split_cron_pairs(files: list[tuple[Path, Path]]) -> tuple[list[tuple[Path, Path]], list[tuple[str, ...]]]:
    """Take every cron store pair member (``[profiles/<n>/]cron/jobs.json`` and
    ``runtime_state.db*``) out of a full-backup file list; return ``(others, store_homes)``.
    The pairs are archived by :func:`_zip_cron_pairs` as one unit each (invariant I4,
    t_82c613d9: Prism 30138fa3c582 and duplicates)."""
    from cron.store_pair import pair_home

    others: list[tuple[Path, Path]] = []
    homes: list[tuple[str, ...]] = []
    for abs_path, rel_path in files:
        home = pair_home(tuple(Path(rel_path).parts))
        if home is None:
            others.append((abs_path, rel_path))
        elif home not in homes:
            homes.append(home)
    return others, homes


def _store_identity(hermes_root: Path, home: tuple[str, ...]) -> Optional[tuple]:
    """``(st_dev, st_ino)`` of *home*'s cron DIRECTORY (``os.lstat``), or ``None`` when missing.
    A profile rename keeps the directory inode, and atomic member saves (every jobs.json write
    replaces the file, Prism 1ac2e940806c) do not touch it; two distinct stores always have
    distinct cron dirs, even with hard-linked members (Prism fd3e5e76e488)."""
    from cron import store_pair

    try:
        st = os.lstat(hermes_root.joinpath(*home, store_pair.CRON_DIR))
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def _zip_cron_pairs(zf: zipfile.ZipFile, hermes_root: Path, homes: list[tuple[str, ...]],
                    out_path: Path, on_error, captured: Optional[dict] = None,
                    paused_names: Optional[list[str]] = None) -> int:
    """Capture each store's pair under its cron lock (``cron.store_pair.capture``) beside the
    output zip and archive both halves; return bytes archived. A refused capture is ONE error for
    the whole pair: neither half is archived alone. *captured*, when given, maps the
    :func:`_store_identity` (cron directory) of every store archived in full to the home it was
    archived from. A store is skipped only when its identity matches a captured store AND that
    store's original home no longer holds it, i.e. the same store moved (Prism dafc6732ca54:
    seen again under a renamed profile). A store still at its first path is a different store
    and is archived (Prism fd3e5e76e488).

    *paused_names*, when given (``hermes backup --routines-paused``), gets the name of every job that
    could fire: each is paused in the captured copy before it is archived, never in the live store."""
    from cron import store_pair

    total = 0
    for home in homes:
        rel_cron = Path(*home, store_pair.CRON_DIR)
        idents = _store_identity(hermes_root, home) if captured is not None else None
        first = captured.get(idents) if captured is not None and idents else None
        if first is not None and first != home \
                and _store_identity(hermes_root, first) != idents:
            logger.info("backup: skipping cron store %s, already archived as %s (renamed during "
                        "the backup)", rel_cron, Path(*first, store_pair.CRON_DIR))
            continue
        with tempfile.TemporaryDirectory(prefix=".cron-pair-", dir=str(out_path.parent)) as tmp:
            read_from: list[tuple] = []
            staged = Path(tmp) / store_pair.CRON_DIR
            try:
                names = store_pair.capture(hermes_root.joinpath(*home), staged, identity=read_from)
                if paused_names is not None and names:
                    from hermes_cli.backup_keep_host.policy import pause_staged_pair
                    names = pause_staged_pair(Path(tmp), paused_names, hermes_root.joinpath(*home))
            except (OSError, ValueError, RuntimeError) as exc:
                on_error(rel_cron / store_pair.JOBS_NAME, exc)  # neither half archived
                continue
            # Prism 077416e0ccaf: a write failure AFTER the first half landed would leave a
            # half pair in the zip. That aborts the archive; a failure on the first half (which
            # _write_zip_file already dropped) skips the pair as one error.
            archived = 0
            for name in names:
                try:
                    _write_zip_file(zf, staged / name, str(rel_cron / name))
                    # Prism 7edcf5c778ea: counted the moment it is IN the zip, so a failure after
                    # this point (the size stat) aborts instead of skipping a half-written pair.
                    archived += 1
                    total += (staged / name).stat().st_size
                except (OSError, ValueError) as exc:
                    if archived:
                        raise _PairArchiveError(
                            f"{rel_cron}: archiving {name} failed after {archived} pair member(s) "
                            f"were written ({exc}); refusing to publish a half cron store pair"
                        ) from exc
                    on_error(rel_cron / name, exc)
                    break
            if captured is not None and names and archived == len(names) and read_from:
                # Prism 268968d0f1f5 / a398ca30beda: record the identity of the cron directory
                # capture() actually read under its lock. The pre-capture sample can name a store
                # moved away before the lock, and a re-read of the path now can name a store that
                # replaced it while the members were zipped; either would skip an unarchived store.
                captured.setdefault(read_from[0], home)
    return total


class _PairArchiveError(OSError):
    """A cron store pair was half written into a zip: the archive must not be published."""


def _prune_oldest(newest_first: list[Path], keep: int, remove, what: str) -> int:
    """``remove(path)`` every entry past the first *keep*; return how many succeeded."""
    deleted = 0
    for p in newest_first[keep:]:
        try:
            remove(p)
            deleted += 1
        except OSError as exc:
            logger.warning("Failed to prune %s %s: %s", what, p.name, exc)
    return deleted


# --- Pre-update / pre-migration auto-backups ---

_PRE_UPDATE_BACKUPS_DIR = "backups"
_PRE_UPDATE_PREFIX = "pre-update-"
_PRE_UPDATE_DEFAULT_KEEP = 5
_PRE_MIGRATION_PREFIX = "pre-migration-"
_PRE_MIGRATION_DEFAULT_KEEP = 5


def _prune_prefixed_zips(backup_dir: Path, prefix: str, keep: int, what: str) -> int:
    """Remove oldest ``<prefix>*.zip`` in *backup_dir* beyond *keep*; return count deleted.

    Only prefix-matched files are touched, so hand-made zips or other backup kinds survive.
    """
    backups = _newest_first(backup_dir, lambda p: p.is_file() and p.name.startswith(prefix)
                            and p.suffix.lower() == ".zip"
                            and not p.name.lower().endswith(INCOMPLETE_ZIP_SUFFIX)
                            and not KEPT_INCOMPLETE_NAME.fullmatch(p.name))
    return _prune_oldest(backups, keep, Path.unlink, what)


def _prune_incomplete_zips(backup_dir: Path, prefix: str, what: str) -> int:
    """Keep only the newest ``<prefix>*.incomplete.zip`` salvage archive; return count deleted.

    Salvage archives never count toward normal retention, so repeated failing runs would
    otherwise pile up without bound.
    """
    salvage = _newest_first(backup_dir, lambda p: p.is_file() and p.name.startswith(prefix)
                            and p.name.lower().endswith(INCOMPLETE_ZIP_SUFFIX))
    return _prune_oldest(salvage, 1, Path.unlink, f"incomplete {what}")


def _create_prefixed_full_backup(
    hermes_home: Optional[Path], prefix: str, keep: int, what: str, prune_what: str) -> Optional[Path]:
    """Write ``<HERMES_HOME>/backups/<prefix><timestamp>.zip`` and prune older same-prefix zips.
    Returns the path, or ``None`` if nothing to back up, the write failed, or the archive is
    incomplete (kept as ``<prefix><timestamp>.incomplete.zip``, excluded from retention).
    Never raises."""
    hermes_root = hermes_home or get_default_hermes_root()
    if not hermes_root.is_dir():
        return None
    backup_dir = hermes_root / _PRE_UPDATE_BACKUPS_DIR
    try:
        backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        with suppress(OSError):
            os.chmod(backup_dir, 0o700)
    except OSError as exc:
        logger.warning("Could not create %s backup dir %s: %s", what, backup_dir, exc)
        return None
    out_path = backup_dir / f"{prefix}{datetime.now().strftime('%Y-%m-%d-%H%M%S')}.zip"
    if _write_full_zip_backup(out_path, hermes_root) is None:
        # Incomplete runs publish straight to ``*.incomplete.zip`` (all-failed runs are discarded);
        # cap those salvages at one without letting them rotate complete backups out.
        _prune_incomplete_zips(backup_dir, prefix, prune_what)
        return None
    _prune_prefixed_zips(backup_dir, prefix, keep, prune_what)
    return out_path


def create_pre_update_backup(
    hermes_home: Optional[Path] = None, keep: int = _PRE_UPDATE_DEFAULT_KEEP) -> Optional[Path]:
    """Full zip backup to ``backups/pre-update-<timestamp>.zip``, auto-pruned; ``None`` if nothing
    was found, the backup failed, or it was incomplete (salvage kept as ``*.incomplete.zip``).
    Never raises — ``hermes update`` continues anyway."""
    return _create_prefixed_full_backup(hermes_home, _PRE_UPDATE_PREFIX, max(keep, 1), "pre-update", "backup")


def create_pre_migration_backup(
    hermes_home: Optional[Path] = None, keep: int = _PRE_MIGRATION_DEFAULT_KEEP) -> Optional[Path]:
    """Full zip backup to ``backups/pre-migration-<timestamp>.zip`` before a plugin's agent import
    (``hermes import-agent openclaw``), so its name and signature are API; same dir as update backups
    so ``hermes import`` finds it. ``None`` if nothing was found, the write failed, or it was
    incomplete (salvage kept as ``*.incomplete.zip``). Never raises."""
    return _create_prefixed_full_backup(
        hermes_home, _PRE_MIGRATION_PREFIX, max(keep, 0), "pre-migration", "pre-migration backup")


# ---------------------------------------------------------------------------
# Quick state snapshots (used by /snapshot slash command and hermes backup --quick)
# ---------------------------------------------------------------------------

def create_quick_snapshot(
    label: Optional[str] = None,
    hermes_home: Optional[Path] = None,
    keep: Optional[int] = None,
    max_file_size: Optional[int] = None,
    failed_dbs: Optional[list[str]] = None,
    leave_out: Iterable[str] = (),
) -> Optional[str]:
    """Create one atomic quick snapshot while holding the shared backup slot. *failed_dbs* takes the name of each
    database it holds no good copy of, also when it kept nothing. *leave_out*: entries of ``_QUICK_STATE_FILES`` not
    to open or copy; ``ValueError``, before any work, for any other name."""
    skipped = names_to_leave_out(leave_out, _QUICK_STATE_FILES)
    home = hermes_home or get_hermes_home()
    if refusal := linked_session_files(home):
        print(f"  ✗ Snapshot: {refusal}. Nothing was written.")
        logger.error("Quick snapshot refused: %s", refusal)
        return None
    with _backup_operation_lock(home):
        return _create_quick_snapshot_locked(label=label, hermes_home=home, keep=keep, max_file_size=max_file_size,
                                             failed_dbs=[] if failed_dbs is None else failed_dbs, skipped=skipped)


def _snapshot_named(src: Path, dst: Path, rel: str, failed_dbs: list[str], left_out: list[str]) -> bool:
    """:func:`_snapshot_db`, a failure named in *failed_dbs*: the snapshot is then incomplete. True when there is a copy to
    keep. A database not named ``*.db`` is no live store but an old copy beside one (``kanban.db.corrupt.<hash>.bak``): it
    is named in *left_out* and not kept, since a restore refuses a whole snapshot that lists one damaged database."""
    if _snapshot_db(src, dst) and restorable_store_copy(src, dst):
        return True
    if src.suffix != ".db":
        dst.unlink(missing_ok=True)
        left_out.append(rel)
        print(f"  ⚠ Snapshot: {rel} cannot be read as a database and is left out; the file itself stays where it is")
        return False
    failed_dbs.append(rel)
    if dst.exists():
        return True
    print(f"  ⚠ Snapshot: SQLite safe copy FAILED for {rel} — file may be locked or corrupted")
    if is_zeroed_sqlite_file(src):
        print(f"  ⚠ Snapshot: {rel} looks ZEROED (no SQLite header; {src.stat().st_size} bytes)")
    return False


def _create_quick_snapshot_locked(
    label: Optional[str] = None,
    hermes_home: Optional[Path] = None,
    keep: Optional[int] = None,
    max_file_size: Optional[int] = None,
    *, failed_dbs: list[str],  # filled: present *.db that could not be snapshotted
    skipped: list[str],  # left out because the caller asked
) -> Optional[str]:
    """Create a quick state snapshot of critical files.

    Copies STATE_FILES to a timestamped directory under state-snapshots/, then
    prunes older ones (:mod:`hermes_cli.backup_snapshot_prune` states the rule for updates).

    Args:
        max_file_size: When set, individual files larger than this many bytes
            are skipped (with a printed warning) instead of copied. Used by
            the pre-update safety snapshot so a multi-GB ``state.db`` can
            never stall ``hermes update`` or silently eat disk — the small
            pairing/cron/config files the snapshot exists to protect are
            always captured. ``None`` (default) copies everything, which
            preserves manual ``/snapshot`` and ``hermes backup --quick``
            behavior.

    Returns:
        Snapshot ID (timestamp-based), or None if no files found.
    """
    home = hermes_home or get_hermes_home()
    root = _quick_snapshot_root(home)

    def _too_large(path: Path, rel_name: str) -> bool:
        """True (and warn) when ``path`` exceeds the max_file_size cap."""
        if max_file_size is None:
            return False
        try:
            size = path.stat().st_size
        except OSError:
            return False
        if size <= max_file_size:
            return False
        print(
            f"  ⚠ Snapshot: skipping {rel_name} "
            f"({_format_size(size)} exceeds {_format_size(max_file_size)} limit)"
        )
        logger.warning(
            "Quick snapshot skipped %s: %d bytes exceeds %d byte limit",
            rel_name,
            size,
            max_file_size,
        )
        return True

    ts = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    base_snap_id = f"{ts}-{label}" if label else ts
    snap_id = base_snap_id
    suffix = 2
    while (root / snap_id).exists():
        snap_id = f"{base_snap_id}-{suffix}"
        suffix += 1
    snap_dir = root / snap_id
    staging_dir = root / f".{snap_id}.{os.getpid()}.partial"
    shutil.rmtree(staging_dir, ignore_errors=True)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name != "nt":
        os.chmod(root, 0o700)
    staging_dir.mkdir(mode=0o700, exist_ok=False)
    with contained(root):  # runs even when this snapshot ends incomplete and skips the prune
        _sweep_stale_partials(root)
    logger.info("quick snapshot phase=copy status=started id=%s", snap_id)

    manifest: dict[str, int] = {}  # rel_path -> file size
    left_out: list[str] = []  # unreadable old copies beside a database: named, and no fault of the snapshot
    # #68805: track protected DB files skipped for size — they are snapshot
    # incompleteness just like a failed copy, so pruning must be suppressed
    # to preserve the older complete snapshot that may contain the only
    # recoverable database.
    oversized_skipped: list[str] = []

    if skipped:
        print(f"  Snapshot: left out on request: {', '.join(skipped)}")
    wanted = [rel for rel in _QUICK_STATE_FILES if rel not in skipped]
    for rel in quick_snapshot_entries(wanted, home, manifest, failed_dbs):  # then what sessions/ holds
        if rel == _CRON_RUNTIME_REL:
            continue  # captured with jobs.json, below
        if rel == _CRON_JOBS_REL:
            # I4 (t_82c613d9): the pair is captured as ONE unit under the cron store lock.
            from cron import store_pair
            try:
                for name in store_pair.capture(home, staging_dir / store_pair.CRON_DIR):
                    pair_rel = f"{store_pair.CRON_DIR}/{name}"
                    manifest[pair_rel] = (staging_dir / pair_rel).stat().st_size
                failed_dbs.extend(unrestorable_copies(home, staging_dir, [_CRON_RUNTIME_REL]))  # counted like any copy
            except (store_pair.PairRefused, OSError, RuntimeError) as exc:
                # Prism 5aa2d785f5af: keep jobs.json (restore_cron_jobs_if_emptied depends on
                # it) and name the db as failed, so a restore keeps the live rows instead of
                # reading this as a json-only snapshot (72fe227c70de).
                failed_dbs.append(_CRON_RUNTIME_REL)
                kept = "this snapshot holds no cron jobs"
                try:
                    if store_pair.capture_definitions(home, staging_dir / store_pair.CRON_DIR):
                        manifest[_CRON_JOBS_REL] = (staging_dir / _CRON_JOBS_REL).stat().st_size
                        kept = "jobs.json only"
                except (store_pair.PairRefused, OSError, RuntimeError) as exc2:
                    logger.warning("Could not snapshot %s: %s", _CRON_JOBS_REL, exc2)
                print(f"  ⚠ Snapshot: cron runtime db NOT captured ({kept}): {exc}")
            continue
        src = home / rel
        if not src.exists():
            continue
        if src.is_dir():
            # Walk the directory and record each file individually in the
            # manifest so restore can treat them uniformly.  Empty dirs are
            # skipped (nothing to snapshot).
            for sub, sub_rel in quick_walk(src, home, _live_db_of_rollback_copy, manifest, failed_dbs):
                if _too_large(sub, sub_rel):
                    if sub.suffix == ".db":
                        oversized_skipped.append(sub_rel)
                    continue
                dst = staging_dir / sub_rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                try:
                    # Through backup(): the gateway may hold the board open, with a WAL.
                    if is_database_file(sub):
                        if not _snapshot_named(sub, dst, sub_rel, failed_dbs, left_out):
                            continue
                    else:
                        shutil.copy2(sub, dst)
                    manifest[sub_rel] = dst.stat().st_size
                except (OSError, PermissionError) as exc:
                    logger.warning("Could not snapshot %s: %s", sub_rel, exc)
            continue

        if not src.is_file():
            continue

        if _too_large(src, rel):
            if src.suffix == ".db":
                oversized_skipped.append(rel)
            continue

        dst = staging_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)

        try:
            if src.suffix == ".db":
                if not _snapshot_named(src, dst, rel, failed_dbs, left_out):
                    continue
            else:
                shutil.copy2(src, dst)
            manifest[rel] = dst.stat().st_size
        except (OSError, PermissionError) as exc:
            logger.warning("Could not snapshot %s: %s", rel, exc)

    drop_when_linked(home, manifest, failed_dbs)
    if failed_dbs:
        # Critical: update path used to log-and-continue with exit 0, so a
        # missing state.db backup looked like a successful pre-update snapshot
        # (#68474). Surface this on stdout where operators actually look.
        print("  ⚠ CRITICAL: could not snapshot DB file(s): " + ", ".join(failed_dbs))
        print(f"  ⚠ If sessions disappear after the update, check {root}. {_snapshot_recovery_hint()}")
        logger.error("Quick snapshot failed to capture DB file(s): %s", ", ".join(failed_dbs))

    if not manifest:
        shutil.rmtree(staging_dir, ignore_errors=True)
        if failed_dbs:
            # Distinguish "nothing to snapshot" from "state.db present but unreadable"
            print(
                "  ⚠ Snapshot aborted: no files captured "
                f"(failed DBs: {', '.join(failed_dbs)})"
            )
        return None

    # Write manifest
    meta = {
        "id": snap_id,
        "timestamp": ts,
        "label": label,
        "rotated": keep is not None,  # taken by an automatic rotation, not by a person
        "file_count": len(manifest),
        "total_size": sum(manifest.values()),
        "files": manifest, "session_files": [],  # state.db names none: what it named was folded into its copy
        "databases": [rel for rel in manifest if is_database_file(staging_dir / rel)],  # a damaged header says it no more
        "failed_dbs": failed_dbs, "unrestorable": named_snapshot_faults(staging_dir, manifest),
        "oversized_skipped": oversized_skipped, "left_out": left_out, **manifest_record(skipped),
    }
    with open(staging_dir / "manifest.json", "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=2)

    # Make the staged quick snapshot owner-only, durable, then visible (update auto-restore trusts
    # a published snapshot, so its files must not read back as zeros after a crash).
    publish_private_tree(staging_dir, snap_dir)

    with contained(root):  # the snapshot is saved: nothing from here on may lose its id
        _rotate_quick_snapshots(root, snap_id, label, keep, failed_dbs, oversized_skipped)
        logger.info("quick snapshot phase=copy status=complete id=%s files=%d bytes=%d",
                    snap_id, len(manifest), sum(manifest.values()))
    return snap_id


def list_quick_snapshots(
    limit: int = 20,
    hermes_home: Optional[Path] = None,
) -> list[dict[str, Any]]:
    """List existing quick state snapshots, most recent first."""
    root = _quick_snapshot_root(hermes_home)
    if not root.exists():
        return []

    results = []
    for d in sorted(root.iterdir(), reverse=True):
        if not d.is_dir() or d.name.startswith(".") or d.name.endswith(".partial"):
            continue
        manifest_path = d / "manifest.json"
        if manifest_path.exists():
            try:
                with open(manifest_path, encoding="utf-8-sig") as f:
                    results.append(json.load(f))
            except (json.JSONDecodeError, OSError):
                results.append({"id": d.name, "file_count": 0, "total_size": 0})
        if len(results) >= limit:
            break

    return results


def _contained(path: Path, root: Path) -> bool:
    """True when *path* resolves (links followed) inside *root*."""
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return True


def _snapshot_cron_db_failed(meta: Any) -> bool:
    """True when the snapshot's runtime db was present but NOT captured (failed or skipped), as
    opposed to a json-only snapshot taken before #2287 (Prism 72fe227c70de)."""
    if not isinstance(meta, dict):
        return False
    return any(_CRON_RUNTIME_REL in (meta.get(k) or ())
               for k in ("failed_dbs", "oversized_skipped"))


def _is_trusted_root_auth_alias(path: Path, home: Path) -> bool:
    """True only for a file symlink resolving to this restore home's default-root auth store."""
    if not path.is_symlink():
        return False
    try:
        root = get_default_hermes_root(home=home).resolve(strict=False)
        if home.resolve(strict=False) == root:
            return False
        trusted = (root / "auth.json").resolve(strict=False)
        trusted.relative_to(root)
        return path.resolve(strict=False) == trusted
    except (OSError, RuntimeError, ValueError):
        return False


def restore_quick_snapshot(
    snapshot_id: str,
    hermes_home: Optional[Path] = None,
) -> bool:
    """Restore the whole snapshot offline, or refuse before changing any file.

    Overwrites current state files with the snapshot's copies.
    Returns True if at least one file was restored and none the manifest lists was left out
    (the cron store included); a file that was not restored is printed by name.
    """
    from gateway.runtime_ownership import OwnershipConflict, exclusive_maintenance
    require_file_tooling("Snapshot restore")
    home = hermes_home or get_hermes_home()
    try:
        with exclusive_maintenance([home]):
            return _restore_quick_snapshot_exclusive(snapshot_id, home)
    except OwnershipConflict as exc:
        logger.error("%s", exc)
        return False


def quick_snapshot_dir(snapshot_id: str, hermes_home: Optional[Path] = None) -> Optional[Path]:
    """The directory of a restorable quick snapshot, or None for an invalid or missing id."""
    root = _quick_snapshot_root(hermes_home)
    # Security: reject snapshot_id values that contain path separators or
    # traversal sequences so that `root / snapshot_id` stays inside root.
    if not snapshot_id or "/" in snapshot_id or "\\" in snapshot_id or snapshot_id in (".", ".."):
        logger.error("Invalid snapshot_id: %s", snapshot_id)
        return None
    snap_dir = root / snapshot_id
    # Confirm the resolved path is still inside root (handles symlinks etc.)
    try:
        snap_dir.resolve().relative_to(root.resolve())
    except ValueError:
        logger.error("Snapshot path traversal blocked for id: %s", snapshot_id)
        return None
    if not snap_dir.is_dir() or not (snap_dir / "manifest.json").exists():
        return None
    return snap_dir


def _restore_quick_snapshot_exclusive(snapshot_id: str, home: Path) -> bool:
    """Restore state from a quick snapshot while ``home`` is reserved."""
    from gateway.runtime_ownership import exclusive_maintenance
    snap_dir = quick_snapshot_dir(snapshot_id, home)
    if snap_dir is None:
        return False
    with open(snap_dir / "manifest.json", encoding="utf-8-sig") as f:
        meta = json.load(f)

    files = without_listed_sidecars(snap_dir, meta.get("files", {}))
    snap_res, home_res = snap_dir.resolve(), home.resolve()

    def _entry_paths(rel: str) -> Optional[tuple[Path, Path]]:
        # Security: reject absolute paths and traversals in manifest entries
        src, dst = snap_dir / rel, home / rel
        if not src.resolve().is_relative_to(snap_res):
            return None
        if not dst.resolve().is_relative_to(home_res):
            # Named profiles may deliberately share the machine-root auth store via an
            # auth.json symlink. Let only that exact trusted alias reach _restore_auth_json;
            # every other manifest destination outside the profile remains a traversal.
            if rel != "auth.json" or not _is_trusted_root_auth_alias(dst, home):
                return None
        return src, dst

    homes = {home}
    for rel in files:
        if rel == _CRON_RUNTIME_REL:
            continue  # restored with jobs.json under the cron store's own lock
        entry = _entry_paths(rel)
        if entry and entry[1].suffix == ".db" and not is_session_file(rel):  # a session file's home is ``home``
            homes.update([entry[1].absolute().parent, entry[1].resolve().parent])
    with exclusive_maintenance(homes), restored_snapshot_state(files, _entry_paths, "session_files" in meta) as state:
        # Epoch safety is a whole-profile preflight: copying config first would
        # both partially roll back the profile and report a refused DB as success.
        if not (state.whole and snapshot_restorable(files, _entry_paths, state.source, home, snap_dir,
                                                       meta.get("databases", ()))):
            return False

        restored, incomplete, state_restored = 0, False, False
        if _CRON_JOBS_REL in files or _CRON_RUNTIME_REL in files:
            # I4 (t_82c613d9): the pair is restored as ONE unit under the cron store lock. A snapshot
            # without runtime_state.db (taken before #2287) clears the live rows: its jobs.json
            # carries the runtime it was taken with, adopted on the next load.
            from cron import store_pair
            try:
                # Same containment as the per-file restore below, for BOTH members on both sides,
                # before the pair lock is taken (Prism dd8a638040cd); store_pair.restore then refuses
                # any link in the live store or the source.
                for member in (_CRON_JOBS_REL, _CRON_RUNTIME_REL):
                    if not (_contained(snap_dir / member, snap_dir)
                            and _contained(home / member, home)):
                        raise store_pair.PairRefused(f"{member}: path traversal blocked")
                restored += len(store_pair.restore(snap_dir / store_pair.CRON_DIR, home,
                                                   db_failed=_snapshot_cron_db_failed(meta),
                                                   root=snap_dir))
            except (store_pair.PairRefused, OSError, RuntimeError) as exc:
                logger.error("Failed to restore the cron store pair from %s: %s", snapshot_id, exc)
                print(f"  ⚠ Snapshot restore: the cron store (cron/) was NOT restored: {exc}")
                incomplete = True
        for rel in files:
            if rel in (_CRON_JOBS_REL, _CRON_RUNTIME_REL) or is_session_file(rel):
                continue  # a session file is never written into a home: restored_snapshot_state folded it into state.db
            entry = _entry_paths(rel)  # None, or a failure below, only for what changed after snapshot_restorable passed it
            if entry and _restore_snapshot_entry(rel, state.source(rel, entry[0]), entry[1], snap_dir):
                restored += 1
                state_restored = state_restored or rel == "state.db"
            else:
                incomplete = True  # whatever the file is: a restore that left one out is not a restore of the snapshot
                print(f"  ⚠ Snapshot restore: {rel} was NOT restored (see logs)")
        sessions_failed = state.set_aside() if state_restored else state.files_without_state(files)
    say_left_alone(meta)

    logger.info("Restored %d files from snapshot %s", restored, snapshot_id)
    return restored > 0 and not incomplete and not sessions_failed


def restore_cron_jobs_if_emptied(
    snapshot_id: str,
    hermes_home: Optional[Path] = None,
) -> Optional[dict[str, Any]]:
    """Safety net for silent cron-job loss across ``hermes update``.

    Config-version migrations have been observed to leave ``cron/jobs.json``
    valid-but-empty after an update, silently dropping every scheduled job
    (issue #34600). The desktop scheduler can also overwrite the file with its
    own small set of internally-tracked crons, causing partial loss (issue
    #52144).

    This compares the *current* job count against the pre-update snapshot. If
    the live file now has **fewer** jobs than the snapshot, the snapshot copy
    of ``cron/jobs.json`` is restored in place.

    The check is deliberately conservative — it only ever restores when there
    is unambiguous evidence of loss (snapshot had more jobs than live file),
    so a user who genuinely deleted jobs during/after the update is never
    second-guessed, and an unreadable live file (count ``None``) is left
    untouched so real corruption still surfaces.

    Args:
        snapshot_id: The pre-update quick-snapshot id (from
            :func:`create_quick_snapshot`).
        hermes_home: Override for the Hermes home directory (tests).

    Returns:
        ``None`` when nothing was lost (the common, healthy path). On a restore, ``{"restored": True,
        "job_count": N, "snapshot_id": ...}``. When jobs were lost and could NOT be put back,
        ``{"restored": False, "lost": N, "reason": ..., "snapshot_id": ...}``: the caller must tell the user.
    """
    if not snapshot_id:
        return None

    home = hermes_home or get_hermes_home()
    live_path = home / _CRON_JOBS_REL

    live_count = _count_cron_jobs(live_path)
    # ``None`` (missing or unparseable) is intentionally left alone — that's a
    # different failure mode the user should see rather than have papered over.
    if live_count is None:
        return None

    snap_path = _quick_snapshot_root(home) / snapshot_id / _CRON_JOBS_REL
    snap_count = _count_cron_jobs(snap_path)
    if not snap_count:  # None or 0 — nothing worth restoring
        return None

    # Restore when live has FEWER jobs than the pre-update snapshot.
    # Catches both total loss (0 vs N) and partial loss (1 vs 19) — the
    # desktop scheduler can overwrite jobs.json with its own small set of
    # internally-tracked crons after an update/restart.
    if live_count >= snap_count:
        return None

    try:
        # I4 (t_82c613d9, Prism 10c3c30e47f6): the snapshot's PAIR, never jobs.json alone.
        from cron import store_pair
        meta: dict[str, Any] = {}
        with suppress(OSError, ValueError):
            meta = json.loads((snap_path.parent.parent / "manifest.json").read_text(
                encoding="utf-8-sig"))
        store_pair.restore(snap_path.parent, home, db_failed=_snapshot_cron_db_failed(meta),
                           root=_quick_snapshot_root(home) / snapshot_id)
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        logger.error("Cron jobs were emptied during update but auto-restore failed: %s", exc)
        return {"restored": False, "lost": snap_count - live_count, "reason": str(exc), "snapshot_id": snapshot_id}

    logger.warning(
        "Restored %d cron job(s) from pre-update snapshot %s "
        "(live file had %d job(s), snapshot had %d — jobs were lost during migration)",
        snap_count,
        snapshot_id,
        live_count,
        snap_count,
    )
    return {"restored": True, "job_count": snap_count, "snapshot_id": snapshot_id}


def _sibling_profile_homes(invoking_home: Path, *, strict: bool = False) -> list[tuple[str, Path]]:
    """Other profiles on this install. Best-effort for snapshots; ``strict=True`` raises on probe errors."""
    def directory(path: Path, *, allow_non_dir: bool = False) -> bool:
        if not strict:
            return path.is_dir()
        try:
            lst = path.lstat()
            st = path.stat() if stat.S_ISLNK(lst.st_mode) else lst
        except FileNotFoundError:
            if allow_non_dir or not path.is_symlink():
                return False  # absent, or a profile entry linked to a missing folder: no saved state there
            raise
        if not stat.S_ISDIR(st.st_mode) and not allow_non_dir:
            raise NotADirectoryError(f"{path} is not a directory")
        return stat.S_ISDIR(st.st_mode)

    homes: list[tuple[str, Path]] = []
    try:
        from hermes_cli.profiles import _PROFILE_ID_RE, _get_default_hermes_home, _get_profiles_root
        invoking, default_home = invoking_home.resolve(), _get_default_hermes_home()
        if directory(default_home) and default_home.resolve() != invoking:
            homes.append(("default", default_home))
        if directory(root := _get_profiles_root()):
            for entry in sorted(root.iterdir()):
                named = entry.name != "default" and _PROFILE_ID_RE.match(entry.name)
                if named and directory(entry, allow_non_dir=True) and entry.resolve() != invoking:
                    homes.append((entry.name, entry))
    except Exception as exc:
        if strict:
            raise
        logger.debug("Sibling profile enumeration failed: %s", exc)
    return homes


def create_pre_update_snapshots_all_profiles(
    invoking_home: Optional[Path] = None,
    keep: Optional[int] = None,
    max_file_size: Optional[int] = None,
) -> dict[str, str]:
    """Pre-update quick snapshots for every SIBLING profile (#66140).

    Same snapshot set, same per-file size cap, same keep policy as the
    invoking profile's snapshot — identical semantics per profile, no
    partial-tier coherence class. Each sibling's snapshot lands under its
    OWN ``<home>/state-snapshots/`` so per-profile restore tooling finds
    it where it expects. Returns ``{profile_name: snapshot_id}`` for the
    siblings that snapshotted successfully. Never raises.
    """
    results: dict[str, str] = {}
    home = invoking_home or get_hermes_home()
    for name, profile_home in _sibling_profile_homes(home):
        try:
            snap_id = create_quick_snapshot(
                label="pre-update",
                hermes_home=profile_home,
                keep=keep,
                max_file_size=max_file_size,
            )
            if snap_id:
                results[name] = snap_id
        except Exception as exc:
            logger.log(snapshot_failure_level(exc), "Pre-update snapshot for profile %s failed: %s", name, exc)
    return results


# Config paths that the update flow must never change (#64160): the model
# routing keys and the Mixture-of-Agents section are consumed machine-wide
# (gateway, cron, desktop), so an update/repair cycle that rewrites them
# silently redirects paid inference. Each entry is a dotted path into the raw
# config.yaml document; a single-element tuple protects the whole section.
_PROTECTED_CONFIG_PATHS: tuple[tuple[str, ...], ...] = (
    ("model", "provider"),
    ("model", "default"),
    ("model", "base_url"),
    ("model", "api_key"),
    ("moa",),
)


def _read_raw_yaml_dict(path: Path) -> Optional[dict[str, Any]]:
    """Parse ``path`` as a YAML mapping. ``None`` = missing/unreadable/non-dict."""
    if not path.is_file():
        return None
    try:
        import hermes_yaml as yaml

        with open(path, "r", encoding="utf-8-sig") as f:
            data = yaml.safe_load(f)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def restore_config_model_settings_if_rewritten(
    snapshot_id: str,
    hermes_home: Optional[Path] = None,
) -> Optional[dict[str, Any]]:
    """Safety net for silent config.yaml model/MoA loss across ``hermes update``.

    Desktop update/repair cycles have been observed to rewrite user-set
    ``model.provider``/``model.default`` and drop the ``moa:`` section
    entirely (issue #64160; the macOS repair/relaunch variant rewrote a
    pinned ``model.default`` to a transient composer pick). These keys are
    consumed by the gateway and unattended cron jobs too, so a rewrite
    silently changes paid inference behavior machine-wide.

    Mirrors :func:`restore_cron_jobs_if_emptied`: compare the *current*
    config against the pre-update snapshot taken minutes earlier by this
    same update run, and restore only the protected keys — never the whole
    file — when a value the user had set was changed or dropped. Everything
    the update legitimately wrote (version stamps, new sections) is left in
    place.

    Args:
        snapshot_id: The pre-update quick-snapshot id (from
            :func:`create_quick_snapshot`).
        hermes_home: Override for the Hermes home directory (tests/siblings).

    Returns:
        ``None`` when no action was taken (the common, healthy path). On a
        successful restore, ``{"restored": True, "keys": [...],
        "snapshot_id": ...}`` so the caller can warn the user.
    """
    if not snapshot_id:
        return None
    if not supports_file_tooling():  # Remote Config: never write a LOCAL snapshot's values to the plane
        return None

    home = hermes_home or get_hermes_home()
    live_path = home / "config.yaml"
    snap_path = _quick_snapshot_root(home) / snapshot_id / "config.yaml"

    snap = _read_raw_yaml_dict(snap_path)
    if not snap:
        return None  # no snapshot copy — nothing to compare against
    live = _read_raw_yaml_dict(live_path)
    if live is None:
        # Missing or unparseable live config is a different failure mode the
        # user should see rather than have papered over (matches the cron net).
        return None

    restored_keys: list[str] = []
    for dotted in _PROTECTED_CONFIG_PATHS:
        snap_val = _get_config_path_value(snap, dotted)
        if snap_val in (None, "", {}, []):
            continue  # user never set it — nothing to protect
        live_val = _get_config_path_value(live, dotted)
        if live_val == snap_val:
            continue
        _set_config_path_value(live, dotted, snap_val)
        restored_keys.append(".".join(dotted))

    if not restored_keys:
        return None

    try:
        from hermes_cli.config import atomic_config_write

        atomic_config_write(live_path, live)
    except (OSError, PermissionError) as exc:
        logger.error(
            "config.yaml model settings were rewritten during update but "
            "auto-restore failed: %s",
            exc,
        )
        return None

    logger.warning(
        "Restored user config value(s) %s from pre-update snapshot %s — "
        "the update flow rewrote them (#64160)",
        ", ".join(restored_keys),
        snapshot_id,
    )
    return {"restored": True, "keys": restored_keys, "snapshot_id": snapshot_id}


def restore_config_model_settings_all_profiles(
    profile_snapshots: dict[str, str],
    invoking_home: Optional[Path] = None,
) -> list[dict[str, Any]]:
    """Run the config model-settings safety net for every sibling profile.

    Same contract as :func:`restore_cron_jobs_all_profiles`: each profile's
    live ``config.yaml`` is compared against ITS OWN same-generation
    pre-update snapshot. Returns one result dict per restored profile, each
    with a ``profile`` key added. Never raises.
    """
    restored: list[dict[str, Any]] = []
    if not profile_snapshots:
        return restored
    home = invoking_home or get_hermes_home()
    by_name = dict(_sibling_profile_homes(home))
    for name, snap_id in profile_snapshots.items():
        profile_home = by_name.get(name)
        if profile_home is None:
            continue
        try:
            result = restore_config_model_settings_if_rewritten(
                snap_id, hermes_home=profile_home
            )
        except Exception as exc:
            logger.debug(
                "Config model-settings restore check for profile %s failed: %s",
                name,
                exc,
            )
            continue
        if result:
            result["profile"] = name
            restored.append(result)
    return restored


def restore_cron_jobs_all_profiles(
    profile_snapshots: dict[str, str],
    invoking_home: Optional[Path] = None,
) -> list[dict[str, Any]]:
    """Run the cron-jobs safety net for every sibling profile (#66140).

    ``profile_snapshots`` is the map returned by
    :func:`create_pre_update_snapshots_all_profiles`. Each profile's live
    ``cron/jobs.json`` is compared against ITS OWN snapshot — restores are
    same-generation by construction (the snapshot was taken minutes ago by
    this update run). Returns one result dict per profile that lost jobs (``restored`` False: not
    put back), each with a ``profile`` key added. Never raises.
    """
    restored: list[dict[str, Any]] = []
    if not profile_snapshots:
        return restored
    home = invoking_home or get_hermes_home()
    by_name = dict(_sibling_profile_homes(home))
    for name, snap_id in profile_snapshots.items():
        profile_home = by_name.get(name)
        if profile_home is None:
            continue
        try:
            result = restore_cron_jobs_if_emptied(snap_id, hermes_home=profile_home)
        except Exception as exc:
            logger.debug("Cron restore check for profile %s failed: %s", name, exc)
            continue
        if result:
            result["profile"] = name
            restored.append(result)
    return restored


_QUICK_PARTIAL_MAX_AGE_S = 24 * 3600
_QUICK_PARTIAL_RE = re.compile(r"^\.(?P<id>.+)\.(?P<pid>\d+)\.partial$")


def _pid_alive(pid: int) -> bool:
    """True when the pid exists or cannot be checked (fail closed: keep the partial)."""
    try:
        import psutil

        return bool(psutil.pid_exists(pid))
    except Exception:
        return True


def _sweep_stale_partials(root: Path, max_age_s: float = _QUICK_PARTIAL_MAX_AGE_S, now: Optional[float] = None) -> int:
    """Remove ``.<id>.<pid>.partial`` staging dirs left by a killed quick snapshot. Returns count deleted.

    create_quick_snapshot only clears a staging dir with its own name, so a run killed mid-copy (SIGKILL,
    reboot, OOM) leaves a full-size orphan nothing else removes: 5 partials / 15.2 GiB sat in the Studio's
    state-snapshots for weeks (t_8ca3f9a1). A partial goes only when ALL hold: it is not the newest partial
    (that may be the run in progress), its writer pid is gone, and nothing under it was written for
    ``max_age_s`` (default 24 h). An unreadable tree is kept.
    """
    if not root.is_dir():
        return 0
    now = time.time() if now is None else now
    found: list[tuple[float, Path, int]] = []
    for d in root.iterdir():
        m = _QUICK_PARTIAL_RE.match(d.name)
        if not m or d.is_symlink() or not d.is_dir():
            continue
        newest = _newest_mtime(d)
        if newest is None:
            continue  # unreadable: keep
        found.append((newest, d, int(m.group("pid"))))
    found.sort(key=lambda t: t[0])
    found = found[:-1]  # never the newest partial: it may be the run in progress
    deleted = 0
    for newest, d, pid in found:
        if now - newest < max_age_s or _pid_alive(pid):
            continue
        try:
            shutil.rmtree(d)
            deleted += 1
            logger.info("Removed stale quick-snapshot staging dir %s", d.name)
        except OSError as exc:
            logger.warning("Failed to remove stale staging dir %s: %s", d.name, exc)
    return deleted


def _prune_quick_snapshots(root: Path, keep: int = _QUICK_DEFAULT_KEEP, new_id: Optional[str] = None) -> list[str]:
    """Remove the oldest quick snapshots beyond ``keep`` sound ones (``beyond_slots``), whoever took them; return their ids.
    A folder without a manifest is no snapshot: it takes no slot and stays. ``new_id``, just saved, has the first slot."""
    _sweep_stale_partials(root)  # staging dirs from killed runs, not in the returned ids
    dirs = _newest_first(root, lambda d: d.is_dir() and not d.name.startswith(".") and not d.name.endswith(".partial")
                         and (d / "manifest.json").exists())
    dirs.sort(key=lambda d: d.name != new_id)  # stable; by name alone a renamed snapshot sorts before every date
    deleted = []
    for d in beyond_slots(dirs, keep):
        try:
            shutil.rmtree(d)
            deleted.append(d.name)
        except OSError as exc:
            logger.warning("Failed to prune snapshot %s: %s", d.name, exc)
    return deleted


def _rotate_quick_snapshots(root: Path, new_id: str, label: Optional[str], keep: Optional[int],
                            failed_dbs: list[str], oversized: list[str]) -> None:
    """Prune after ``new_id`` was saved. An incomplete or unrestorable one takes no sound snapshot's place: an older
    one may hold the only recoverable database (#68805). An explicit ``keep`` is an automatic rotation, which spares a person's snapshots."""
    if failed_dbs or oversized:
        if oversized:
            print("  ⚠ Snapshot is incomplete, older complete ones are kept: DB file(s) skipped for size: " + ", ".join(oversized))
        logger.warning("Snapshot is incomplete: DB(s) failed to capture: %s; oversized: %s — preserving older "
                       "complete snapshots as recovery source", failed_dbs, oversized)
    if keep is None:
        _prune_quick_snapshots(root, new_id=new_id)
    else:
        prune_automatic_snapshots(root, new_id, label, keep)


def prune_quick_snapshots(keep: int = _QUICK_DEFAULT_KEEP, hermes_home: Optional[Path] = None) -> int:
    """Manually prune quick snapshots. Returns count deleted."""
    return len(_prune_quick_snapshots(_quick_snapshot_root(hermes_home), keep=keep))


def cmd_backup(args) -> None:
    """``hermes backup``: a full backup, or ``--quick`` a state snapshot."""
    if getattr(args, "quick", False):
        run_quick_backup(args)
    elif getattr(args, "leave_out", None):
        print("hermes backup: --leave-out needs --quick; nothing was backed up", file=sys.stderr)
        raise SystemExit(2)
    elif not run_backup(args):
        raise SystemExit(1)  # archive written but incomplete: never shell-success for a timer


def run_quick_backup(args) -> None:
    """CLI entry point for hermes backup --quick. Exits 1 when a database was left out; the rest is kept."""
    failed_dbs: list[str] = []
    refuse_linked_session_files(get_hermes_home())
    snap_id = create_quick_snapshot(label=getattr(args, "label", None), failed_dbs=failed_dbs,
                                    leave_out=getattr(args, "leave_out", None) or ())
    if snap_id:
        print(f"State snapshot created: {snap_id}")
        snaps = list_quick_snapshots()
        print(f"  {len(snaps)} snapshot(s) stored in {display_hermes_home()}/state-snapshots/")
        print(f"  Restore with: /backup snapshot restore {snap_id}")
    elif not failed_dbs:
        print("No state files found to snapshot.")
    if failed_dbs:
        print(f"Quick backup incomplete, no good copy of database(s): {', '.join(failed_dbs)}", file=sys.stderr)
        raise SystemExit(1)


# ---------------------------------------------------------------------------
# Shared full-zip backup helper
# ---------------------------------------------------------------------------

def _write_full_zip_backup(out_path: Path, hermes_root: Path, extra: list[tuple[Path, Path]] = ()) -> Optional[Path]:
    """Single-flight wrapper for automatic full zip backups; ``extra``: ``(path, arcname)`` outside the home."""
    if refusal := linked_session_files(hermes_root, profiles=True):
        print(f"  ✗ Backup: {refusal}. Nothing was written.")
        logger.error("Full-zip backup refused: %s", refusal)
        return None
    try:
        with _backup_operation_lock(hermes_root):
            return _write_full_zip_backup_locked(out_path, hermes_root, list(extra))
    except BackupInProgressError as exc:
        logger.warning("Full-zip backup skipped: %s", exc)
        return None


def _write_full_zip_backup_locked(out_path: Path, hermes_root: Path, extra: list[tuple[Path, Path]]) -> Optional[Path]:
    scan_started = time.monotonic()
    logger.info("automatic backup phase=scan status=started")
    try:
        files_to_add = list(_iter_backup_files(hermes_root, out_path)) + extra
    except OSError as exc:
        logger.warning("Full-zip backup: walk failed: %s", exc)
        return None
    if not files_to_add:
        return None
    logger.info("automatic backup phase=scan status=complete duration_ms=%.1f files=%d",
                (time.monotonic() - scan_started) * 1000, len(files_to_add))

    def _db_failure(rel_path: Path) -> None:
        logger.warning("Full-zip backup aborted: SQLite snapshot failed for %s", rel_path)
        raise _SQLiteSnapshotError(str(rel_path))

    errors: list[str] = (linked := linked_store_errors(hermes_root))[:]  # no entry of files_to_add: not counted as a failed one

    def _capped_errors() -> str:
        # Cap the logged list: a broken tree can fail thousands of entries in one run.
        shown = "; ".join(errors[:10])
        return f"{shown} (+{len(errors) - 10} more)" if len(errors) > 10 else shown

    # Salvage name keeps an incomplete archive out of normal retention (otherwise the next
    # complete run would prune the last complete backups by count) and, because the partial is
    # published straight there, never clobbers a previous good backup at ``out_path``. A run where
    # every entry failed salvages nothing, so its empty archive is discarded rather than kept.
    published: Optional[Path] = None

    def _publish_path() -> Optional[Path]:
        # Decide clean/salvage/discard once; the post-publish stat and return reuse it.
        nonlocal published
        if not errors:
            published = out_path
        elif len(errors) - len(linked) < len(files_to_add):
            published = salvage_path(out_path)
        return published

    archive_started = time.monotonic()
    plain_files, cron_homes = _split_cron_pairs(files_to_add)
    try:
        with _atomic_output_path(out_path, _publish_path) as archive_path, zipfile.ZipFile(
                archive_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            zf.comment = left_out_record(hermes_root)
            _write_zip_entries(
                zf, plain_files, out_path, on_db_failure=_db_failure, track_bytes=False,
                on_error=lambda rel, exc: errors.append(f"{rel}: {exc}"),
                on_progress=lambda i: logger.info(
                    "automatic backup phase=archive status=progress completed=%d total=%d", i, len(files_to_add)))
            _zip_cron_pairs(zf, hermes_root, cron_homes, out_path,
                            lambda rel, exc: errors.append(f"{rel}: {exc}"))
            for error in linked_while_copied(hermes_root, profiles=True):
                print(f"  ✗ Backup: {error}.")
                linked.append(error)
                errors.append(error)
    except (OSError, _SQLiteSnapshotError) as exc:
        # The hidden partial is already gone; ``out_path`` may be a previous valid backup: keep it.
        logger.warning("Full-zip backup: zip write failed: %s", exc)
        return None

    if published is None:
        logger.warning("Full-zip backup: every entry failed, nothing salvaged: %s", _capped_errors())
        return None
    zip_size = published.stat().st_size
    if published != out_path:
        logger.warning(
            "automatic backup phase=archive status=incomplete duration_ms=%.1f files=%d errors=%d "
            "bytes=%d salvage=%s skipped=%s",
            (time.monotonic() - archive_started) * 1000, len(files_to_add), len(errors), zip_size,
            published, _capped_errors())
        return None

    logger.info("automatic backup phase=archive status=complete duration_ms=%.1f files=%d bytes=%d",
                (time.monotonic() - archive_started) * 1000, len(files_to_add), zip_size)
    return out_path


# ---------------------------------------------------------------------------
