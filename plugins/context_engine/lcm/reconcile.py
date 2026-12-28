"""Ingest-cursor reconciliation and replay-identity for the LCM engine (WS5 Seam 4).

The ``ReconcileMixin`` holds the machinery that reconciles the persisted store
tail against the active message list after a process restart, plus the stable
replay-identity primitives it relies on. These methods were lifted verbatim out
of ``LCMEngine`` and continue to run bound to the engine instance (``self`` is
the ``LCMEngine``), so they read the engine's runtime state (``_store``,
``_session_id``, ``_config``, ``_ingest_cursor`` is written by the engine from
the value these return) and call back into engine helpers through normal
attribute lookup. ``LCMEngine`` mixes this in, so no call site and no test
changes.

``_PRESERVED_OBJECTIVE_CONTEXT_PREFIX`` lives here (used by the reconciliation
scan) and is re-exported to ``engine.py``; the two tool-call-identity
staticmethods reference the mixin class directly rather than ``LCMEngine`` to
avoid an import cycle (staticmethod resolution is identical).
"""

from __future__ import annotations

import contextlib
import json
import re
import sqlite3
from collections import Counter
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Sequence

from session_rules.turns import stamp_message_uid

from . import host_uid
from .externalize import (
    extract_externalized_ref,
    externalized_tool_result_has_persisted_output_marker,
    find_externalized_tool_result_content_for_call,
    load_externalized_payload,
)
from .ingest_protection import (
    _add_inline_persisted_output_generation_metadata,
    _add_inline_persisted_output_identity_metadata,
    _expected_persisted_output_chars,
    _has_inline_persisted_output_generation_metadata,
    _has_lossy_sensitive_redaction,
    _is_hermes_persisted_output_marker,
    _json_has_duplicate_object_keys,
    _persisted_output_marker_identity_digest,
    _persisted_output_saved_path,
    recover_hermes_persisted_output_with_file_stat,
    redact_sensitive_value,
)
from .message_content import normalize_content_value, scrub_surrogates, text_content_for_pattern_matching
from .sanitize import _clean_active_assistant_message

import logging

if TYPE_CHECKING:
    from .engine import LCMEngine

logger = logging.getLogger(__name__)

_PRESERVED_OBJECTIVE_CONTEXT_PREFIX = "[Current user objective preserved from compacted history]"
# Each wrapper with the one separator the gateway puts after it ("\n\n" after
# the note, gateway/run.py; " " after the timestamp, message_timestamps.py).
_USER_ROW_SYSTEM_NOTE_PREFIX = re.compile(r"^\[System note: [^\]]*\](?:\n\n)?")
_USER_ROW_TIMESTAMP_PREFIX = re.compile(r"^\[(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun) \d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} [A-Z]{2,5}\] ?")
# gateway/run_inbound.py discord_triggering_note + the "\n\n" it is joined with.
_USER_ROW_DISCORD_NOTE_PREFIX = re.compile(
    r"^\[Triggering message id: `[^`\n]*` — use as `message_id` for reply/react/pin via the discord tools\.\](?:\n\n)?"
)
# Lines ingest_protection adds before </persisted-output> on the write path.
_INLINE_PERSISTED_OUTPUT_METADATA_LINES = re.compile(
    r"\r?\n\[LCM persisted-output (?:marker identity: preview_sha256=[0-9a-f]{64}"
    r"|file generation: size=\d+; mtime_ns=\d+; ctime_ns=\d+)\](?=\r?\n(?:\[LCM persisted-output [^\r\n]*\]\r?\n)*</persisted-output>\s*$)"
)
_USER_ROW_WRAPPER_PREFIXES = (
    _USER_ROW_SYSTEM_NOTE_PREFIX,
    _USER_ROW_TIMESTAMP_PREFIX,
    _USER_ROW_DISCORD_NOTE_PREFIX,
)


class ReconcileMixin:
    @staticmethod
    def _canonicalize_tool_call_identity_value(value: Any) -> Any:
        if isinstance(value, dict):
            return {
                key: ReconcileMixin._canonicalize_tool_call_identity_value(val)
                for key, val in value.items()
            }
        if isinstance(value, list):
            return [ReconcileMixin._canonicalize_tool_call_identity_value(item) for item in value]
        if isinstance(value, str):
            stripped = value.strip()
            if stripped and stripped[0] in "[{":
                if _json_has_duplicate_object_keys(value):
                    return value
                try:
                    parsed = json.loads(value)
                except (TypeError, ValueError, json.JSONDecodeError):
                    return value
                if isinstance(parsed, (dict, list)):
                    canonical = ReconcileMixin._canonicalize_tool_call_identity_value(parsed)
                    return json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            return value
        return value

    @staticmethod
    def _stable_tool_calls_identity(tool_calls: Any) -> str:
        if not tool_calls:
            return ""
        try:
            canonical = ReconcileMixin._canonicalize_tool_call_identity_value(tool_calls)
            return json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        except (TypeError, ValueError):
            return str(tool_calls)

    def _has_durable_persisted_output_replay_identity(self, msg: Dict[str, Any]) -> bool:
        role = str(msg.get("role") or "unknown")
        content = normalize_content_value(msg.get("content")) or ""
        if role != "tool" or not _is_hermes_persisted_output_marker(content):
            return False
        expected_chars = _expected_persisted_output_chars(content)
        persisted_output_source_path = _persisted_output_saved_path(content)
        persisted_output_preview_sha256, allow_redacted_preview_match = self._persisted_output_marker_replay_proof(content)
        if (
            expected_chars is None
            or not persisted_output_source_path
            or not persisted_output_preview_sha256
        ):
            return False
        recovered_with_stat = recover_hermes_persisted_output_with_file_stat(content)
        if recovered_with_stat is None:
            return False
        require_live_file_freshness = True
        durable_content = find_externalized_tool_result_content_for_call(
            tool_call_id=str(msg.get("tool_call_id") or ""),
            session_id=str(msg.get("session_id") or self._session_id or ""),
            expected_chars=expected_chars,
            persisted_output_source_path=persisted_output_source_path,
            persisted_output_preview_sha256=persisted_output_preview_sha256,
            require_persisted_output_file_not_newer=require_live_file_freshness,
            allow_redacted_preview_match=allow_redacted_preview_match,
            config=self._config,
            hermes_home=self._hermes_home,
        )
        if durable_content is None:
            return False
        if recovered_with_stat is not None:
            recovered_content, _file_stat = recovered_with_stat
            if not self._recovered_content_matches_durable_identity(recovered_content, durable_content):
                return False
        return True

    @contextlib.contextmanager
    def _replay_identity_memo_scope(self):
        """Memoise replay identities for the duration of one reconcile pass.

        An identity is a pure function of the message dict (plus files that are
        only ever appended while NEW rows are persisted, which happens after this
        scope closes).  Turn-start reconciliation asks for the identity of the
        same incoming message up to ~6 times and of every stored-tail row again
        for the stale-snapshot probe; memoising by object identity makes the
        pass O(rows) identity computations.  Nested scopes reuse the outer memo.
        """
        if getattr(self, "_replay_identity_memo", None) is not None:
            yield
            return
        self._replay_identity_memo = {}
        try:
            yield
        finally:
            self._replay_identity_memo = None

    def _message_replay_identity(self, msg: Dict[str, Any], *, stored_row: bool = False) -> tuple[str, str, str, str]:
        memo = getattr(self, "_replay_identity_memo", None)
        if memo is None:
            return self._compute_message_replay_identity(msg, stored_row=stored_row)
        key = (id(msg), stored_row)
        hit = memo.get(key)
        # Hold a reference to ``msg`` so its id() cannot be recycled mid-scope.
        if hit is not None and hit[0] is msg:
            return hit[1]
        identity = self._compute_message_replay_identity(msg, stored_row=stored_row)
        memo[key] = (msg, identity)
        return identity

    def _compute_message_replay_identity(self, msg: Dict[str, Any], *, stored_row: bool = False) -> tuple[str, str, str, str]:
        role = str(msg.get("role") or "unknown")
        content = normalize_content_value(msg.get("content")) or ""
        if (
            role == "tool"
            and _is_hermes_persisted_output_marker(content)
            and bool(getattr(self._config, "large_output_externalization_enabled", True))
        ):
            expected_chars = _expected_persisted_output_chars(content)
            persisted_output_source_path = _persisted_output_saved_path(content)
            persisted_output_preview_sha256, allow_redacted_preview_match = self._persisted_output_marker_replay_proof(content)
            durable_content = None
            recovered_with_stat = recover_hermes_persisted_output_with_file_stat(content) if not stored_row else None
            recovered_content = recovered_with_stat[0] if recovered_with_stat is not None else None
            recovered_identity_content = None
            if recovered_content is not None:
                recovered_identity_content = normalize_content_value(
                    redact_sensitive_value(
                        recovered_content,
                        self._config,
                        parse_json_strings=False,
                    )
                )
            require_live_file_freshness = recovered_with_stat is not None

            def live_file_generation_identity() -> str:
                try:
                    live_stat = Path(str(persisted_output_source_path)).stat()
                    return (
                        "[LCM persisted-output live file: "
                        f"path={persisted_output_source_path}; "
                        f"mtime_ns={live_stat.st_mtime_ns}; "
                        f"chars={expected_chars}]"
                    )
                except OSError:
                    return (
                        "[LCM persisted-output live file: "
                        f"path={persisted_output_source_path}; "
                        f"chars={expected_chars}]"
                    )

            if (
                not stored_row
                and expected_chars is not None
                and persisted_output_source_path
                and persisted_output_preview_sha256
                and recovered_with_stat is not None
            ):
                durable_content = find_externalized_tool_result_content_for_call(
                    tool_call_id=str(msg.get("tool_call_id") or ""),
                    session_id=str(msg.get("session_id") or self._session_id or ""),
                    expected_chars=expected_chars,
                    persisted_output_source_path=persisted_output_source_path,
                    persisted_output_preview_sha256=persisted_output_preview_sha256,
                    require_persisted_output_file_not_newer=require_live_file_freshness,
                    allow_redacted_preview_match=allow_redacted_preview_match,
                    config=self._config,
                    hermes_home=self._hermes_home,
                )
            if durable_content is not None and (
                recovered_content is None or self._recovered_content_matches_durable_identity(recovered_content, durable_content)
            ):
                content = durable_content
            elif recovered_content is not None:
                stale_durable_content = find_externalized_tool_result_content_for_call(
                    tool_call_id=str(msg.get("tool_call_id") or ""),
                    session_id=str(msg.get("session_id") or self._session_id or ""),
                    expected_chars=expected_chars,
                    persisted_output_source_path=persisted_output_source_path,
                    persisted_output_preview_sha256=persisted_output_preview_sha256,
                    allow_redacted_preview_match=allow_redacted_preview_match,
                    config=self._config,
                    hermes_home=self._hermes_home,
                )
                if (
                    stale_durable_content is not None
                    and self._recovered_content_matches_durable_identity(recovered_content, stale_durable_content)
                    and not _has_lossy_sensitive_redaction(stale_durable_content)
                    and not _has_lossy_sensitive_redaction(recovered_identity_content)
                ):
                    content = stale_durable_content
                elif stale_durable_content is not None:
                    content = live_file_generation_identity()
                elif recovered_with_stat is not None:
                    content = _add_inline_persisted_output_generation_metadata(
                        _add_inline_persisted_output_identity_metadata(
                            content,
                            _persisted_output_marker_identity_digest(content),
                        ),
                        recovered_with_stat[1],
                    )
                elif recovered_identity_content is not None:
                    content = recovered_identity_content
        tool_calls = scrub_surrogates(msg.get("tool_calls"))
        if stored_row:
            session_id = str(msg.get("session_id") or self._session_id or "")
            content = self._restore_ingest_payload_placeholders_in_content_identity(
                content,
                session_id=session_id,
            )
            tool_calls = self._restore_ingest_payload_placeholders_in_value(tool_calls, session_id=session_id)
        ref = extract_externalized_ref(content)
        if ref and "quarantined_assistant_output" not in content:
            payload = load_externalized_payload(
                ref,
                config=self._config,
                hermes_home=self._hermes_home,
            )
            if payload is not None and isinstance(payload.get("content"), str):
                content = payload["content"]
        tool_calls_identity = self._stable_tool_calls_identity(tool_calls)
        return (
            role,
            content,
            scrub_surrogates(str(msg.get("tool_call_id") or "")),
            tool_calls_identity,
        )

    @staticmethod
    def _matches_store_tail_suffix(
        stored_tail: list[tuple[str, str, str, str]],
        candidate_prefix: list[tuple[str, str, str, str]],
    ) -> bool:
        if not candidate_prefix:
            return True
        width = len(candidate_prefix)
        if width > len(stored_tail):
            return False
        # Compare from the END: the reconcile scan calls this once per candidate
        # cursor and a mismatch almost always shows at the newest row, so this
        # fails in O(1) instead of slicing and comparing O(width) rows.
        for offset in range(1, width + 1):
            if stored_tail[-offset] != candidate_prefix[-offset]:
                return False
        return True

    @staticmethod
    def _strip_inline_persisted_output_generation_identity(
        identity: tuple[str, str, str, str],
    ) -> tuple[str, str, str, str]:
        role, content, tool_call_id, tool_calls = identity
        if role != "tool" or not isinstance(content, str):
            return identity
        stripped = re.sub(
            r"\n?\[LCM persisted-output file generation: "
            r"size=\d+; mtime_ns=\d+; ctime_ns=\d+\]\n?(?=</persisted-output>)",
            "\n",
            content,
        )
        return (role, stripped, tool_call_id, tool_calls)

    def _stored_row_has_durable_persisted_output_marker(self, row: Dict[str, Any]) -> bool:
        if str(row.get("role") or "") != "tool":
            return False
        content = normalize_content_value(row.get("content")) or ""
        ref = extract_externalized_ref(content)
        if not ref:
            return False
        return externalized_tool_result_has_persisted_output_marker(
            ref,
            config=self._config,
            hermes_home=self._hermes_home,
        )

    @staticmethod
    def _persisted_output_durable_wildcard_identity(
        identity: tuple[str, str, str, str],
    ) -> tuple[str, str, str, str]:
        role, _content, tool_call_id, tool_calls = identity
        return (role, "[LCM persisted-output durable replay]", tool_call_id, tool_calls)

    def _matches_persisted_output_durable_full_replay(
        self,
        candidate_messages: list[Dict[str, Any]],
        candidate_prefix: list[tuple[str, str, str, str]],
        stored_tail: list[tuple[str, str, str, str]],
        stored_tail_rows: list[Dict[str, Any]] | None,
    ) -> bool:
        if not stored_tail_rows or len(candidate_prefix) != len(stored_tail) or len(candidate_messages) != len(candidate_prefix):
            return False
        transformed_candidate: list[tuple[str, str, str, str]] = []
        transformed_stored: list[tuple[str, str, str, str]] = []
        saw_persisted_output = False
        for candidate_msg, candidate_identity, stored_identity, stored_row in zip(
            candidate_messages,
            candidate_prefix,
            stored_tail,
            stored_tail_rows,
        ):
            candidate_content = normalize_content_value(candidate_msg.get("content")) or ""
            candidate_is_persisted_marker = (
                str(candidate_msg.get("role") or "") == "tool"
                and _is_hermes_persisted_output_marker(candidate_content)
            )
            stored_is_persisted_output = self._stored_row_has_durable_persisted_output_marker(stored_row)
            if candidate_is_persisted_marker or stored_is_persisted_output:
                if (
                    not candidate_is_persisted_marker
                    or not stored_is_persisted_output
                    or not self._has_durable_persisted_output_replay_identity(candidate_msg)
                ):
                    return False
                saw_persisted_output = True
                transformed_candidate.append(self._persisted_output_durable_wildcard_identity(candidate_identity))
                transformed_stored.append(self._persisted_output_durable_wildcard_identity(stored_identity))
                continue
            transformed_candidate.append(candidate_identity)
            transformed_stored.append(stored_identity)
        return saw_persisted_output and transformed_candidate == transformed_stored

    @classmethod
    def _identity_content_for_active_cleanup(cls, content: str) -> Any:
        """Decode canonical stored JSON content before active-cleanup checks.

        Structured assistant content is persisted as deterministic JSON. Active
        replay cleanup sees the original list/dict shape, so restart
        reconciliation has to decode the stored identity before deciding whether
        a durable assistant row could be absent from sanitized active context.
        """
        if not isinstance(content, str):
            return content
        try:
            decoded = json.loads(content)
        except (TypeError, ValueError, json.JSONDecodeError):
            return content
        if isinstance(decoded, (list, dict)) and normalize_content_value(decoded) == content:
            return decoded
        return content

    @classmethod
    def _active_cleanup_replay_identity(
        cls,
        identity: tuple[str, str, str, str],
    ) -> tuple[str, str, str, str] | None:
        role, content, tool_call_id, tool_calls = identity
        if role != "assistant":
            return identity
        msg: dict[str, Any] = {
            "role": role,
            "content": cls._identity_content_for_active_cleanup(content),
        }
        if tool_calls:
            try:
                decoded_tool_calls = json.loads(tool_calls)
            except (TypeError, ValueError, json.JSONDecodeError):
                decoded_tool_calls = tool_calls
            msg["tool_calls"] = decoded_tool_calls
        cleaned = _clean_active_assistant_message(msg)
        if cleaned is None:
            return None
        return (
            role,
            normalize_content_value(cleaned.get("content")) or "",
            tool_call_id,
            tool_calls,
        )

    @staticmethod
    def _is_quarantined_assistant_replay_identity(identity: tuple[str, str, str, str]) -> bool:
        role, content, _tool_call_id, _tool_calls = identity
        if role != "assistant":
            return False
        text = str(content or "").strip()
        return bool(
            re.fullmatch(
                r"\[Externalized LCM ingest payload: assistant output quarantined; "
                r"kind=quarantined_assistant_output; "
                r"reason=[A-Za-z0-9_.:/-]+; "
                r"field=[A-Za-z0-9_.:/<>\[\]-]+; "
                r"chars=\d+; bytes=\d+; "
                r"ref=[^\]\s]+\]",
                text,
            )
            or re.fullmatch(
                r"\[LCM active replay placeholder: assistant output quarantined; "
                r"kind=quarantined_assistant_output; "
                r"reason=[A-Za-z0-9_.:/-]+; "
                r"scope=ignored_message_pattern; field=content; "
                r"chars=\d+; bytes=\d+; "
                r"sha256=[0-9a-f]{16}\]",
                text,
            )
        )

    def _stored_tail_for_sanitized_active_replay(
        self,
        stored_tail: list[tuple[str, str, str, str]],
    ) -> list[tuple[str, str, str, str]]:
        """Mirror active-context cleanup for restart replay reconciliation.

        Raw storage remains lossless. This view is used only to reconcile a
        restarted process when the host replays sanitized active context where
        assistant rows may be removed or have internal content stripped.
        """
        sanitized_tail: list[tuple[str, str, str, str]] = []
        for identity in stored_tail:
            cleaned_identity = self._active_cleanup_replay_identity(identity)
            if cleaned_identity is not None:
                sanitized_tail.append(cleaned_identity)
        return sanitized_tail

    def _find_reconciled_cursor_for_store_tail(
        self,
        messages: List[Dict[str, Any]],
        stored_tail: list[tuple[str, str, str, str]],
        *,
        stored_tail_rows: list[Dict[str, Any]] | None = None,
        allow_empty_prefix: bool,
        session_count: int,
        raw_session_count: int,
    ) -> int | None:
        sanitized_replay_tail = self._stored_tail_for_sanitized_active_replay(stored_tail)
        effective_session_count = len(sanitized_replay_tail)
        sanitized_tail_collapsed = len(sanitized_replay_tail) < len(stored_tail)
        boundary_messages = list(stored_tail_rows or [])
        if not boundary_messages:
            for role, content, tool_call_id, tool_calls in stored_tail:
                try:
                    decoded_tool_calls = json.loads(tool_calls) if tool_calls else []
                except (TypeError, ValueError, json.JSONDecodeError):
                    decoded_tool_calls = []
                boundary_messages.append({
                    "role": role,
                    "content": content,
                    "tool_call_id": tool_call_id,
                    "tool_calls": decoded_tool_calls,
                })
        effective_fresh_tail_count = self._fresh_tail_boundary(boundary_messages).count
        empty_prefix_cursor: int | None = None

        # Turn-start cost contract (t_49c1f7d7): every per-message predicate and
        # replay identity below is a pure function of ONE message, so compute it
        # ONCE per message and answer each candidate cursor from prefix counts.
        # The previous shape rebuilt every filtered list and recomputed every
        # identity for messages[:cursor] at EACH cursor -- O(n^2) identity
        # computations (JSON canonicalisation + externalized-payload reads) on
        # the post-compaction replay shape, which scans all the way to cursor 0.
        # Semantics are unchanged: each derived value is the same expression the
        # old loop evaluated, just memoised by index.
        n_msgs = len(messages)
        compiled_ignore = bool(self._compiled_ignore_message_patterns)
        identities: list[tuple[str, str, str, str]] = []
        contents: list[str] = []
        is_scaffold: list[bool] = []
        is_visible: list[bool] = []
        is_dropped: list[bool] = []
        is_quarantined: list[bool] = []
        is_marker: list[bool] = []
        is_unrecoverable_marker: list[bool] = []
        is_inline_generation_marker: list[bool] = []
        is_preserved_objective: list[bool] = []
        for msg in messages:
            identity = self._message_replay_identity(msg)
            identities.append(identity)
            scaffold = self._is_replayed_context_scaffold_message(msg)
            is_scaffold.append(scaffold)
            is_visible.append(not scaffold and not self._matches_ignore_message_patterns(msg))
            pattern_text = text_content_for_pattern_matching(msg.get("content")) or ""
            quarantined = self._is_quarantined_assistant_replay_identity(identity)
            is_quarantined.append(quarantined)
            is_dropped.append(
                self._is_volatile_ignored_quarantine_placeholder(msg, pattern_text)
                or self._is_ignored_active_replay_placeholder(msg, pattern_text)
                or (
                    compiled_ignore
                    and quarantined
                    and self._matches_ignore_message_patterns(msg, stored_row=True)
                )
            )
            content = normalize_content_value(msg.get("content")) or ""
            contents.append(content)
            role_text = str(msg.get("role") or "")
            marker = role_text == "tool" and _is_hermes_persisted_output_marker(content)
            is_marker.append(marker)
            is_unrecoverable_marker.append(
                marker and recover_hermes_persisted_output_with_file_stat(content) is None
            )
            is_inline_generation_marker.append(
                marker and _has_inline_persisted_output_generation_metadata(content)
            )
            is_preserved_objective.append(
                role_text != "system"
                and content.lstrip().startswith(_PRESERVED_OBJECTIVE_CONTEXT_PREFIX)
            )

        visible_idx = [i for i in range(n_msgs) if is_visible[i]]
        # "Identity messages" == visible rows that are not dropped placeholders.
        # (The old fallback to the visible list only applied when both lists
        # were empty, so it is the same list.)
        identity_idx = [i for i in visible_idx if not is_dropped[i]]
        visible_ids = [identities[i] for i in visible_idx]
        identity_ids = [identities[i] for i in identity_idx]

        def _prefix_counts(flags: list[bool]) -> list[int]:
            counts = [0] * (n_msgs + 1)
            running = 0
            for i, flag in enumerate(flags):
                if flag:
                    running += 1
                counts[i + 1] = running
            return counts

        identity_member = [False] * n_msgs
        for i in identity_idx:
            identity_member[i] = True
        cnt_visible = _prefix_counts(is_visible)
        cnt_identity = _prefix_counts(identity_member)
        cnt_scaffold = _prefix_counts(is_scaffold)
        cnt_quarantined = _prefix_counts(is_quarantined)
        cnt_dropped = _prefix_counts(is_dropped)
        cnt_objective = _prefix_counts(is_preserved_objective)
        cnt_identity_marker = _prefix_counts(
            [identity_member[i] and is_marker[i] for i in range(n_msgs)]
        )
        cnt_identity_unrecoverable = _prefix_counts(
            [identity_member[i] and is_unrecoverable_marker[i] for i in range(n_msgs)]
        )
        cnt_identity_inline_generation = _prefix_counts(
            [identity_member[i] and is_inline_generation_marker[i] for i in range(n_msgs)]
        )
        cnt_identity_system = _prefix_counts(
            [identity_member[i] and identities[i][0] == "system" for i in range(n_msgs)]
        )
        cnt_identity_user = _prefix_counts(
            [identity_member[i] and identities[i][0] == "user" for i in range(n_msgs)]
        )
        marker_idx = [i for i in range(n_msgs) if is_marker[i]]
        durable_marker_memo: dict[int, bool] = {}

        def _durable_marker(i: int) -> bool:
            if i not in durable_marker_memo:
                durable_marker_memo[i] = self._has_durable_persisted_output_replay_identity(messages[i])
            return durable_marker_memo[i]

        generationless_sanitized_tail: list[tuple[str, str, str, str]] | None = None
        generationless_identity_ids: list[tuple[str, str, str, str]] | None = None
        cleanup_needed_memo: dict[int, bool] = {}

        def _raw_suffix_needs_cleanup(k: int) -> bool:
            if k not in cleanup_needed_memo:
                cleanup_needed_memo[k] = any(
                    self._active_cleanup_replay_identity(identity) != identity
                    for identity in (stored_tail[-k:] if k else [])
                )
            return cleanup_needed_memo[k]

        for cursor in range(n_msgs, -1, -1):
            k_visible = cnt_visible[cursor]
            k_identity = cnt_identity[cursor]
            filtered_candidate_placeholders = k_identity < k_visible
            candidate_has_scaffold_evidence = cnt_scaffold[cursor] > 0
            candidate_has_quarantined_replay_evidence = cnt_quarantined[cursor] > 0
            candidate_prefix = identity_ids[:k_identity]
            if not candidate_prefix:
                empty_prefix_cursor = cursor
                if allow_empty_prefix and (
                    not filtered_candidate_placeholders
                    or candidate_has_scaffold_evidence
                    or candidate_has_quarantined_replay_evidence
                ):
                    return cursor
                continue

            matches_sanitized_tail = (
                len(candidate_prefix) <= len(sanitized_replay_tail)
                and self._matches_store_tail_suffix(sanitized_replay_tail, candidate_prefix)
            )
            matches_raw_tail = self._matches_store_tail_suffix(stored_tail, candidate_prefix)
            matches_visible_sanitized_tail = False
            matches_visible_raw_tail = False
            if filtered_candidate_placeholders and k_visible:
                candidate_visible_prefix = visible_ids[:k_visible]
                matches_visible_sanitized_tail = (
                    len(candidate_visible_prefix) <= len(sanitized_replay_tail)
                    and self._matches_store_tail_suffix(sanitized_replay_tail, candidate_visible_prefix)
                )
                matches_visible_raw_tail = self._matches_store_tail_suffix(
                    stored_tail, candidate_visible_prefix
                )
            candidate_has_unrecoverable_persisted_marker = cnt_identity_unrecoverable[cursor] > 0
            if (
                (matches_visible_sanitized_tail or matches_visible_raw_tail)
                and not candidate_has_unrecoverable_persisted_marker
            ):
                return cursor
            candidate_has_persisted_marker = cnt_identity_marker[cursor] > 0
            matches_durable_persisted_output_full_replay = bool(
                stored_tail_rows
                and len(candidate_prefix) == len(stored_tail)
                and self._matches_persisted_output_durable_full_replay(
                    [messages[i] for i in identity_idx[:k_identity]],
                    candidate_prefix,
                    stored_tail,
                    stored_tail_rows,
                )
            )
            matches_inline_generation_cleanup_tail = False
            if candidate_has_unrecoverable_persisted_marker:
                if generationless_sanitized_tail is None:
                    generationless_sanitized_tail = [
                        self._strip_inline_persisted_output_generation_identity(identity)
                        for identity in sanitized_replay_tail
                    ]
                    generationless_identity_ids = [
                        self._strip_inline_persisted_output_generation_identity(identity)
                        for identity in identity_ids
                    ]
                matches_inline_generation_cleanup_tail = self._matches_store_tail_suffix(
                    generationless_sanitized_tail,
                    generationless_identity_ids[:k_identity],
                )
            raw_suffix_needs_cleanup_equivalence = (
                _raw_suffix_needs_cleanup(len(candidate_prefix)) if matches_raw_tail else False
            )
            if (
                not matches_sanitized_tail
                and not matches_raw_tail
                and not matches_inline_generation_cleanup_tail
                and not matches_durable_persisted_output_full_replay
            ):
                continue

            # Matching a stored suffix is not enough evidence by itself.  A
            # gateway restart may provide only newly arrived delta messages; if
            # the first delta happens to repeat the durable tail, treating that
            # row as replay silently loses it.  Only advance the cursor when the
            # incoming prefix proves replay by covering the full durable session.
            # A system prompt is a strong anchor. Older/minimal transcripts can
            # start directly with user/assistant turns, so multi-row full replay
            # is accepted only when active cleanup did not collapse the durable
            # tail; otherwise a fresh delta can repeat the remaining visible
            # suffix and must be preserved.
            candidate_has_system = cnt_identity_system[cursor] > 0
            candidate_dropped_quarantine_replay_placeholder = cnt_dropped[cursor] > 0
            has_quarantined_singleton_replay = (
                matches_sanitized_tail
                and len(candidate_prefix) == 1
                and effective_session_count == 1
                and self._is_quarantined_assistant_replay_identity(candidate_prefix[0])
                and self._is_quarantined_assistant_replay_identity(sanitized_replay_tail[0])
            )
            candidate_singleton_original_content = (
                contents[identity_idx[0]] if k_identity == 1 else ""
            )
            has_externalized_singleton_replay = (
                matches_raw_tail
                and len(candidate_prefix) == 1
                and raw_session_count == 1
                and bool(extract_externalized_ref(candidate_singleton_original_content))
                and candidate_prefix == stored_tail
            )
            has_persisted_marker_singleton_replay = (
                matches_raw_tail
                and not candidate_has_unrecoverable_persisted_marker
                and len(candidate_prefix) == 1
                and raw_session_count == 1
                and candidate_prefix == stored_tail
                and candidate_prefix[0][0] == "tool"
                and _is_hermes_persisted_output_marker(candidate_singleton_original_content)
            )
            has_durable_persisted_marker_suffix_replay = (
                (matches_sanitized_tail or matches_raw_tail)
                and any(_durable_marker(i) for i in marker_idx if i < cursor)
            )
            has_filtered_full_replay = (
                matches_sanitized_tail
                and candidate_dropped_quarantine_replay_placeholder
                and len(candidate_prefix) >= effective_session_count
                and effective_session_count > 0
            )
            has_inline_generation_cleanup_replay = (
                matches_inline_generation_cleanup_tail
                and candidate_has_unrecoverable_persisted_marker
                and len(candidate_prefix) >= effective_session_count
                and effective_session_count > 0
            )
            has_inline_persisted_generation_suffix_replay = (
                matches_sanitized_tail
                and cnt_identity_inline_generation[cursor] > 0
            )
            if candidate_has_unrecoverable_persisted_marker:
                continue
            has_raw_persisted_marker_exact_replay = (
                candidate_has_persisted_marker
                and not candidate_has_unrecoverable_persisted_marker
                and matches_raw_tail
                and candidate_prefix == stored_tail[-len(candidate_prefix) :]
            )
            has_persisted_marker_specific_replay_evidence = (
                not candidate_has_persisted_marker
                or has_durable_persisted_marker_suffix_replay
                or matches_durable_persisted_output_full_replay
                or has_inline_generation_cleanup_replay
                or has_inline_persisted_generation_suffix_replay
                or has_persisted_marker_singleton_replay
                or has_raw_persisted_marker_exact_replay
            )
            has_effective_full_replay = (
                has_persisted_marker_specific_replay_evidence
                and matches_sanitized_tail
                and len(candidate_prefix) >= effective_session_count
                and (
                    candidate_has_system
                    or (effective_session_count > 1 and not sanitized_tail_collapsed)
                    or has_quarantined_singleton_replay
                    or has_filtered_full_replay
                )
            )

            has_scaffold_evidence = candidate_has_scaffold_evidence
            has_raw_full_replay = (
                has_persisted_marker_specific_replay_evidence
                and matches_raw_tail
                and not has_scaffold_evidence
                and cursor >= raw_session_count
                and raw_session_count > 1
            )
            has_preserved_objective_scaffold = cnt_objective[cursor] > 0
            candidate_suffix_has_user_turn = cnt_identity_user[cursor] > 0
            has_scaffold_suffix_replay = (
                has_persisted_marker_specific_replay_evidence
                and matches_sanitized_tail
                and has_preserved_objective_scaffold
                and not candidate_suffix_has_user_turn
            )
            has_raw_cleanup_replay = (
                has_persisted_marker_specific_replay_evidence
                and matches_raw_tail
                and has_scaffold_evidence
                and cursor < n_msgs
                and len(candidate_prefix) >= max(1, effective_fresh_tail_count)
                and raw_suffix_needs_cleanup_equivalence
            )
            if (
                has_effective_full_replay
                or has_externalized_singleton_replay
                or has_persisted_marker_singleton_replay
                or has_durable_persisted_marker_suffix_replay
                or matches_durable_persisted_output_full_replay
                or has_inline_generation_cleanup_replay
                or has_inline_persisted_generation_suffix_replay
                or has_raw_full_replay
                or has_scaffold_suffix_replay
                or has_raw_cleanup_replay
            ):
                return cursor
        return empty_prefix_cursor if allow_empty_prefix else None

    def _record_ingest_reconciliation(
        self,
        *,
        action: str,
        reason: str,
        cursor: int,
        incoming: int,
        session_count: int,
        stored_tail_count: int,
        effective_incoming: int | None = None,
    ) -> None:
        self._last_ingest_reconciliation = {
            "action": action,
            "reason": reason,
            "cursor": cursor,
            "incoming": incoming,
            "session_count": session_count,
            "stored_tail_count": stored_tail_count,
        }
        if effective_incoming is not None:
            self._last_ingest_reconciliation["effective_incoming"] = effective_incoming

    def _effective_replay_identities(
        self,
        messages: List[Dict[str, Any]],
    ) -> list[tuple[str, str, str, str]]:
        return [
            self._message_replay_identity(msg)
            for msg in messages
            if not self._is_replayed_context_scaffold_message(msg)
            and not self._matches_ignore_message_patterns(msg)
        ]

    def _is_suspicious_stale_no_overlap_snapshot(
        self,
        incoming_identities: list[tuple[str, str, str, str]],
        stored_tail: list[tuple[str, str, str, str]],
        stored_head: list[tuple[str, str, str, str]],
    ) -> bool:
        """Return true for short stale snapshots with no durable-tail overlap.

        A restarted gateway can hand LCM a stale, short in-memory snapshot from
        the beginning of a longer session.  When that snapshot has no overlap
        with the durable tail, appending it as a delta creates duplicate rows.
        Fail closed only when the short batch is proven stale by matching the
        contiguous durable-store prefix; singleton no-overlap deltas remain
        ambiguous and are preserved.
        """
        if len(incoming_identities) <= 1:
            return False
        if incoming_identities[0][0] != "system":
            return False
        if not stored_tail or len(incoming_identities) >= len(stored_tail):
            return False
        if set(incoming_identities).intersection(stored_tail):
            return False
        if len(incoming_identities) > len(stored_head):
            return False
        return stored_head[: len(incoming_identities)] == incoming_identities

    def _reconcile_ingest_cursor_from_store(self, messages: List[Dict[str, Any]]) -> int:
        """Infer the in-memory cursor for an existing session after process restart."""
        if not self._session_id or not messages:
            return 0

        try:
            session_count = self._store.get_session_count(self._session_id)
        except Exception as exc:  # pragma: no cover - defensive only
            logger.debug("LCM ingest cursor reconciliation count failed: %s", exc)
            return 0
        if session_count <= 0:
            placeholder_budget = self._load_generated_ignored_placeholder_hash_counts()
            placeholder_ordinals = self._load_generated_ignored_placeholder_hash_ordinals()
            if placeholder_budget and placeholder_ordinals:
                consumed: dict[str, int] = {}
                cursor = 0
                for msg in messages:
                    text = text_content_for_pattern_matching(msg.get("content")) or ""
                    digest = self._active_replay_placeholder_digest(text)
                    if not digest:
                        break
                    consumed[digest] = consumed.get(digest, 0) + 1
                    ordinal = consumed[digest]
                    remaining = int(placeholder_budget.get(digest, 0) or 0)
                    if remaining <= 0 or ordinal not in placeholder_ordinals.get(digest, set()):
                        break
                    cursor += 1
                if cursor > 0:
                    self._record_ingest_reconciliation(
                        action="advanced cursor",
                        reason="replayed generated placeholders in empty session",
                        cursor=cursor,
                        incoming=len(messages),
                        session_count=session_count,
                        stored_tail_count=0,
                        effective_incoming=cursor,
                    )
                    return cursor
            return 0

        tail_limit = min(max(len(messages) * 4, 64), session_count)
        stored_rows = self._store.get_session_tail(self._session_id, limit=tail_limit)
        if not stored_rows:
            return 0
        stored_tail_rows = [
            row
            for row in stored_rows
            if not self._matches_ignore_message_patterns(row, stored_row=True)
        ]
        stored_tail = [
            self._message_replay_identity(row, stored_row=True)
            for row in stored_tail_rows
        ]
        cursor = self._find_reconciled_cursor_for_store_tail(
            messages,
            stored_tail,
            stored_tail_rows=stored_tail_rows,
            allow_empty_prefix=True,
            session_count=len(stored_tail),
            raw_session_count=session_count,
        )
        if cursor is not None and cursor > 0:
            reason = (
                "skipped scaffold-only prefix"
                if not self._effective_replay_identities(messages[:cursor])
                else "replayed durable tail"
            )
            if reason == "skipped scaffold-only prefix":
                # A restarted gateway resumes a compacted session as
                # [preserved-objective scaffold] + the stored tail it kept
                # (t_17732be2: 13 of 18 sessions at the 10:39 boot). The
                # scaffold proves nothing about the rows after it, so prove
                # those the same way as a scaffold-free resume.
                anchored = self._tool_call_anchored_replay_cursor(messages[cursor:], stored_rows)
                if anchored > 0:
                    cursor += anchored
                    reason = "replayed history anchored on stored tool calls"
            self._record_ingest_reconciliation(
                action="advanced cursor",
                reason=reason,
                cursor=cursor,
                incoming=len(messages),
                session_count=session_count,
                stored_tail_count=len(stored_tail),
                effective_incoming=len(self._effective_replay_identities(messages)),
            )
            logger.debug(
                "LCM reconciled ingest cursor after existing-session bind: session=%s cursor=%d incoming=%d stored_tail=%d session_count=%d reason=%s",
                self._session_id,
                cursor,
                len(messages),
                len(stored_tail),
                session_count,
                reason,
            )
            return cursor

        incoming_identities = self._effective_replay_identities(messages)
        stored_head_rows = self._store.get_session_messages(
            self._session_id,
            limit=tail_limit,
        )
        stored_head = [self._message_replay_identity(row, stored_row=True) for row in stored_head_rows]
        # Stale-snapshot proof uses the raw durable prefix.  Ignore-message
        # filters may suppress noisy rows for tail reconciliation, but filtered
        # history alone must not create replay evidence for skipping a batch.
        incoming_has_unproofed_raw_persisted_marker = any(
            str(msg.get("role") or "") == "tool"
            and _is_hermes_persisted_output_marker(normalize_content_value(msg.get("content")) or "")
            and recover_hermes_persisted_output_with_file_stat(
                normalize_content_value(msg.get("content")) or ""
            )
            is None
            for msg in messages
        )
        if (
            not incoming_has_unproofed_raw_persisted_marker
            and self._is_suspicious_stale_no_overlap_snapshot(
                incoming_identities,
                stored_tail,
                stored_head,
            )
        ):
            self._record_ingest_reconciliation(
                action="skipped batch",
                reason="skipped stale no-overlap snapshot",
                cursor=len(messages),
                incoming=len(messages),
                session_count=session_count,
                stored_tail_count=len(stored_tail),
                effective_incoming=len(incoming_identities),
            )
            logger.warning(
                "LCM skipped stale no-overlap snapshot after existing-session bind: session=%s incoming=%d effective_incoming=%d stored_tail=%d session_count=%d",
                self._session_id,
                len(messages),
                len(incoming_identities),
                len(stored_tail),
                session_count,
            )
            return len(messages)

        cursor = self._tool_call_anchored_replay_cursor(messages, stored_rows)
        if cursor > 0:
            self._record_ingest_reconciliation(
                action="advanced cursor",
                reason="replayed history anchored on stored tool calls",
                cursor=cursor,
                incoming=len(messages),
                session_count=session_count,
                stored_tail_count=len(stored_tail),
                effective_incoming=len(incoming_identities),
            )
            return cursor

        self._record_ingest_reconciliation(
            action="persisted batch",
            reason="persisted ambiguous delta",
            cursor=0,
            incoming=len(messages),
            session_count=session_count,
            stored_tail_count=len(stored_tail),
            effective_incoming=len(incoming_identities),
        )
        return 0

    def _skip_stored_replay_tail(
        self: LCMEngine,
        messages: List[Dict[str, Any]],
        replay_messages: List[Dict[str, Any]],
        cursor: int,
        *,
        reconciled_this_call: bool,
        reconcile_consumed_durable_tail: bool,
    ) -> int:
        """The cursor moved past the leading rows from ``cursor`` on that are the stored tail of a compacted replay.

        Compacted-replay suffix-overlap guard (dup-on-replay fix). After a compaction the active context replayed on
        a restart/re-bind is [scaffold/summary head] + [fresh tail of already-stored rows]. The scaffold head breaks
        prefix-based replay proof, so the cursor only skips the head and the (already-stored) fresh tail gets
        re-ingested as duplicates. When, and ONLY when, the head carries scaffold evidence (proving this is a
        post-compaction replay, never a genuinely-new tail-only delta), drop the leading run that already exists as
        the stored tail. Gating on scaffold evidence preserves the deliberate dup-over-loss guarantee for anchorless
        deltas.

        FORK GUARD RETAINED (not superseded). An earlier merge disabled it, believing
        ``_find_reconciled_cursor_for_store_tail`` subsumed it. It does NOT (test_dup_on_replay_fix fails without it):
        a replay whose reconcile only skipped the scaffold head (no durable rows consumed) still re-ingests the tail.
        Double-counting is avoided by suppressing the guard when the reconcile already consumed the durable tail.
        """
        new_messages = replay_messages[cursor:]
        if not new_messages or reconcile_consumed_durable_tail:
            return cursor
        overlap = self._compacted_replay_stored_tail_overlap(new_messages, messages[cursor:], replay_messages)
        if overlap == 0 and reconciled_this_call:
            # Re-bind replay whose fresh tail is not an exact stored suffix
            # (store-only rows interleaved): match it against the stored rows
            # since its anchor instead (t_0877ab8b).
            overlap = self._rebind_replay_stored_window_overlap(new_messages, replay_messages)
        if overlap > 0:
            self._record_ingest_reconciliation(
                action="skipped overlap",
                reason="skipped already-stored compacted tail",
                cursor=cursor + overlap,
                incoming=len(messages),
                session_count=self._store.get_session_count(self._session_id),
                stored_tail_count=overlap,
            )
            logger.debug(
                "LCM skipped %d already-stored rows after compacted replay: session=%s",
                overlap,
                self._session_id,
            )
        return cursor + overlap

    # -- The host's message ids (fork-only; docs/ontology/a1-providers-messages-cron.md, section 5) ----------

    @contextlib.contextmanager
    def _comparison_guard(self: LCMEngine, what: str) -> Iterator[None]:
        """Everything ``shadow`` does beyond ``content`` runs in here, so no error in it can change, lose or stop what
        is stored. Logged once per session and error type; only SQLite's own text, as another error may quote a
        message."""
        try:
            yield
        except Exception as exc:  # health: allow BLE001 -- a diagnostic never fails an ingest; a traceback may quote a message
            with contextlib.suppress(Exception):
                if host_uid.first_time(self._store, "failed", what, self._session_id, type(exc).__name__):
                    logger.warning("LCM host id %s failed, today's answer stands: session=%s error=%s %s", what,
                                   self._session_id, type(exc).__name__, exc if isinstance(exc, sqlite3.Error) else "")

    def _known_host_uids(self: LCMEngine, messages: List[Dict[str, Any]]) -> Optional[dict[str, host_uid.Known]]:
        """In mode ``uid``, the stored row of each host id on ``messages``; ``None`` when text alone decides this
        call: another mode, no ids, a list that may hold stored rows without an id (a mixed history can store rows
        again), or a failed lookup (which must never read as "stored" or as "new")."""
        if self._config.replay_identity != "uid":
            return None
        uids = [uid for msg in messages for uid in host_uid.uids_of(msg)]
        if not uids:
            return None
        try:
            known = host_uid.known(self._store, self._session_id, uids)
            self._emitted_uids.update(uid for uid, hit in known.items() if hit.via == "emitted")
            if not host_uid.has_unbound_rows(self._store, self._session_id):
                return known
            places = [
                min((known[uid].store_id for uid in own), default=None) if known.keys() >= set(own) else None
                for own in (host_uid.uids_of(msg) for msg in messages if not self._is_left_out_of_the_store(msg, known))
            ]
            if not self._may_hold_unbound_rows(places):
                return known
            # On a resume the rows are about to be bound, and this is asked again.
            if not self._ingest_cursor_needs_reconcile and host_uid.first_time(
                self._store, "refused", self._session_id
            ):
                logger.warning("lcm.replay_identity=uid is refused for session=%s: it has stored rows without a "
                               "host id. This session compares text, as in content.", self._session_id)
            return None
        except (sqlite3.Error, ValueError) as exc:
            logger.warning("LCM host id lookup failed, this call compares text: session=%s error=%s: %s",
                           self._session_id, type(exc).__name__, exc)
            return None

    def _may_hold_unbound_rows(self: LCMEngine, places: List[Optional[int]]) -> bool:
        """In a session that has stored rows without an id: whether an unknown id may be one of theirs. ``places`` has the stored row
        of each live row, or None. Both are in the same order, so a stored copy of an unknown row that follows every
        known one is newer than the last known one's. An unknown row before a known one, or no known row, proves
        nothing."""
        while places and places[-1] is None:
            places.pop()
        return not places or None in places or host_uid.has_unbound_rows(
            self._store, self._session_id, after=places[-1] or 0)

    def _ids_decide(
        self: LCMEngine, messages: List[Dict[str, Any]], known: Optional[dict[str, host_uid.Known]]
    ) -> bool:
        """Whether no row of the list needs its text compared to know if it is stored."""
        return known is not None and all(
            host_uid.uids_of(msg) or self._is_left_out_of_the_store(msg, known) for msg in messages
        )

    def _first_unknown_row(
        self: LCMEngine, messages: List[Dict[str, Any]], replay_messages: List[Dict[str, Any]],
        known: dict[str, host_uid.Known],
    ) -> int:
        """The ingest cursor of a resume the ids decide: the first row to store."""
        cursor = min(self._rows_missed_by_text(messages, range(len(messages)), known), default=len(messages))
        self._count_changed_texts(replay_messages, list(range(cursor)), known)
        self._record_ingest_reconciliation(
            action="advanced cursor", reason="matched by host id", cursor=cursor, incoming=len(messages),
            session_count=self._store.get_session_count(self._session_id), stored_tail_count=0,
        )
        return cursor

    def _bind_stored_rows(
        self: LCMEngine, messages: List[Dict[str, Any]], compared: List[Dict[str, Any]], text_start: int
    ) -> None:
        """A resume, in every mode: stored rows from before the ids get theirs. Text says that ``messages`` up to
        ``text_start`` are stored; ``proven_pairs`` says which row each one is. ``compared`` are the same rows as the
        text matcher read them. A row that is not proven keeps no id. Each unknown id is tried once per process."""
        with self._comparison_guard("binding"):
            if not text_start or not host_uid.has_unbound_rows(self._store, self._session_id):
                return
            uids = {idx: own for idx, msg in enumerate(messages) if (own := host_uid.uids_of(msg))}
            known = host_uid.known(self._store, self._session_id, [uid for own in uids.values() for uid in own])
            rows = [idx for idx, msg in enumerate(messages) if not self._is_left_out_of_the_store(msg, known)]
            # A merged row has several ids and its stored copy could take only one.
            wanted = {idx: uids[idx][0] for idx in rows
                      if idx < text_start and len(uids.get(idx, ())) == 1 and uids[idx][0] not in known}
            if not [uid for uid in wanted.values()
                    if host_uid.first_time(self._store, "unproven", self._session_id, uid)]:
                return
            stored = self._store.get_session_tail(self._session_id, limit=max(len(messages) * 4, 64))
            place = {row["store_id"]: at for at, row in enumerate(stored)}
            strip = self._strip_inline_persisted_output_metadata
            with self._replay_identity_memo_scope():
                host_texts = [strip(self._message_replay_identity(compared[idx])) for idx in rows]
                stored_texts = [strip(self._message_replay_identity(row, stored_row=True)) for row in stored]

            def alike(at: int, pos: int) -> bool:
                host, kept = host_texts[at], stored_texts[pos]
                return host == kept or (
                    host[0] == kept[0] == "user" and self._user_row_rerenders_stored(host[1], kept[1])
                    and not self._user_row_stamps_differ(host[1], kept[1])
                )

            fixed = {at: place[hit.store_id] for at, idx in enumerate(rows)
                     if (own := uids.get(idx)) and (hit := known.get(own[0])) and hit.store_id in place}
            pairs = host_uid.proven_pairs(host_texts, stored_texts, fixed, alike)
            bound = host_uid.bind(self._store, self._session_id, [
                (stored[pos]["store_id"], wanted[rows[at]]) for at, pos in sorted(pairs.items()) if rows[at] in wanted
            ])
            logger.info("LCM bound stored rows to host ids: session=%s bound=%d unproven=%d",
                        self._session_id, bound, len(wanted) - bound)

    def _emit_row(self: LCMEngine, row: Dict[str, Any], kind: str, node_ids: Sequence[int] = ()) -> Dict[str, Any]:
        """``row``, which the engine itself puts into the live context; in mode ``uid`` it gets its id now and is
        listed under it. The host would give it one only when it saves the compacted list, and the engine never hears
        which. ``getattr``: tests and recovery paths build the engine without ``__init__``."""
        if getattr(getattr(self, "_config", None), "replay_identity", None) == "uid":
            with self._comparison_guard("record of an emitted row"):
                uid = stamp_message_uid(row)
                host_uid.record_emitted(self._store, self._session_id, uid, kind, node_ids)
                self._emitted_uids.add(uid)
        return row

    def _is_emitted_row(self: LCMEngine, msg: Dict[str, Any]) -> bool:
        """Whether the engine wrote the row into the live context itself, by its id. False says nothing: only mode
        ``uid`` lists them, and rows from before that are known by their wording."""
        return bool(emitted := getattr(self, "_emitted_uids", None)) and msg.get("message_uid") in emitted

    def _is_left_out_of_the_store(self: LCMEngine, msg: Dict[str, Any], known: dict[str, host_uid.Known]) -> bool:
        """A row the engine wrote into the live context itself, or one the ignore patterns drop. The host gives it an
        id like any other, and the store never gets that id. An engine row the host merged a new message into is not
        left out: it holds that person's words."""
        engine_row = self._is_replayed_context_scaffold_message(msg) or self._is_preserved_todo_context_message(msg)
        return (engine_row and all(uid in known for uid in host_uid.uids_of(msg)[1:])) or self._is_ignored_row(msg)

    def _is_ignored_row(self: LCMEngine, msg: Dict[str, Any]) -> bool:
        text = text_content_for_pattern_matching(msg.get("content")) or ""
        return (
            self._matches_ignore_message_patterns(msg)
            or self._is_ignored_active_replay_placeholder(msg, text)
            or self._is_volatile_ignored_quarantine_placeholder(msg, text)
        )

    def _rows_missed_by_text(
        self: LCMEngine, messages: List[Dict[str, Any]], indexes: Iterable[int], known: dict[str, host_uid.Known]
    ) -> list[int]:
        """Rows of ``indexes``, which today counts as stored, whose id no stored row has."""
        return [
            idx for idx in indexes
            if not all(uid in known for uid in host_uid.uids_of(messages[idx]))
            and not self._is_left_out_of_the_store(messages[idx], known)
        ]

    def _host_uid_scan_start(
        self: LCMEngine, messages: List[Dict[str, Any]], cursor: int, known: Optional[dict[str, host_uid.Known]]
    ) -> int:
        """Where masking and payload checks treat rows as incoming: the cursor, or an earlier row ``uid`` stores."""
        if known is None:
            return cursor
        return min([cursor, *self._rows_missed_by_text(messages, range(cursor), known)])

    def _rows_to_store(
        self: LCMEngine,
        messages: List[Dict[str, Any]],
        replay_messages: List[Dict[str, Any]],
        start: int,
        known: Optional[dict[str, host_uid.Known]],
        *,
        ignored: List[bool],
        reconciled_this_call: bool,
    ) -> list[int]:
        """Indexes of the rows to store. Today's answer is every row from ``start``. The ids answer for each row that
        has one; ``uid`` uses their answer, ``shadow`` uses today's and logs each difference. ``ignored`` marks the
        rows this ingest drops, also those only their stored copy shows to match an ignore pattern."""
        todays = list(range(start, len(messages)))
        if self._config.replay_identity == "shadow":
            if reconciled_this_call:
                self._host_uid_seen = None
            with self._comparison_guard("comparison"):
                self._log_id_differences(messages, replay_messages, start, ignored)
        if known is None:
            return todays
        with_id = self._rows_missed_by_text(messages, range(start), known)
        with_id += [idx for idx in todays if host_uid.uids_of(messages[idx]) and not self._is_ignored_row(messages[idx])]
        # An ignored row is never stored, so its id must not make a later row with that id a repeat.
        with_id = [idx for idx in with_id if not ignored[idx]]
        new = {with_id[at] for at in host_uid.new_rows([messages[idx] for idx in with_id], known)}
        again = [idx for idx in with_id if idx not in new]
        self._count_changed_texts(replay_messages, [idx for idx in again if idx >= start], known)
        return sorted(new.union(todays).difference(again))

    def _log_id_differences(
        self: LCMEngine, messages: List[Dict[str, Any]], replay_messages: List[Dict[str, Any]], start: int,
        ignored: List[bool],
    ) -> None:
        """``shadow``: log each row where the ids and today's answer differ. Compares the rows today stores and the
        earlier ones not compared since the last rebind."""
        seen = self._host_uid_seen
        if seen is None or seen.session_id != self._session_id:
            seen = self._host_uid_seen = host_uid.Seen(self._session_id)
        uids = {
            idx: own for idx, msg in enumerate(messages)
            if (own := host_uid.uids_of(msg)) and (idx >= start or not seen.compared.issuperset(own))
        }
        if not uids:
            return
        known = host_uid.known(self._store, self._session_id, [uid for own in uids.values() for uid in own], seen)
        missed = self._rows_missed_by_text(messages, [idx for idx in uids if idx < start], known)
        if missed and host_uid.has_unbound_rows(self._store, self._session_id, seen):
            missed = []  # the unknown id may be that row's: stored before the ids, or before the host gave it one
        with_id = missed + [idx for idx in uids if idx >= start and not self._is_ignored_row(messages[idx])]
        with_id = [idx for idx in with_id if not ignored[idx]]
        new = {with_id[at] for at in host_uid.new_rows([messages[idx] for idx in with_id], known)}
        again = [idx for idx in with_id if idx >= start and idx not in new]
        self._count_changed_texts(replay_messages, again, known)
        for idx in sorted([*again, *new.intersection(missed)]):
            uid = uids[idx][0]
            if host_uid.first_time(self._store, "mismatch", self._session_id, uid):
                hit = known.get(uid)
                logger.info(
                    "record_mismatch name=lcm_replay_identity key=%s session=%s today=%s by_id=%s role=%s "
                    "via=%s store_id=%s",
                    uid, self._session_id, *(("new", "stored") if idx >= start else ("stored", "new")),
                    messages[idx].get("role"), hit.via if hit else None, hit.store_id if hit else None,
                )
        for own in uids.values():
            seen.compared.update(own)

    def _count_changed_texts(
        self: LCMEngine, replay_messages: List[Dict[str, Any]], again: list[int], known: dict[str, host_uid.Known]
    ) -> None:
        """Count rows of ``again`` whose text differs from the first row with their id, once per id. The first text
        stays: the host shortens old tool results in place, and the store exists to keep the original. A merged row
        differs from its first part by design and is not counted."""
        hits = {idx: known.get(uids[0]) for idx in again if len(uids := host_uid.uids_of(replay_messages[idx])) == 1}
        if not hits:
            return
        with self._comparison_guard("text comparison"):  # only the count is lost, never a new row
            stored = self._store.get_batch([hit.store_id for hit in hits.values() if hit and hit.via == "uid"])
            with self._replay_identity_memo_scope():
                for idx, hit in hits.items():
                    self._count_changed_text(replay_messages, idx, hit, stored)

    def _count_changed_text(
        self: LCMEngine, replay_messages: List[Dict[str, Any]], idx: int, hit: Optional[host_uid.Known],
        stored: dict[int, Dict[str, Any]],
    ) -> None:
        msg = replay_messages[idx]
        uid = msg["message_uid"]
        if hit is None:  # the first row with this id is in the same list
            kept = self._message_replay_identity(next(m for m in replay_messages if m.get("message_uid") == uid))
        elif hit.store_id in stored and hit.via == "uid":
            kept = self._message_replay_identity(stored[hit.store_id], stored_row=True)
        else:
            return
        strip = self._strip_inline_persisted_output_metadata
        if strip(kept) != strip(self._message_replay_identity(msg)) and host_uid.first_time(
            self._store, "changed", self._session_id, uid
        ):
            self._uid_text_changed_count += 1
            logger.info("uid_text_changed key=%s session=%s role=%s count=%d",
                        uid, self._session_id, msg.get("role"), self._uid_text_changed_count)

    def _record_compaction_child(self: LCMEngine, parent: str, child: str) -> None:
        """Remember that ``child`` continues ``parent``, whose raw rows stay where they are."""
        if self._config.replay_identity not in ("shadow", "uid"):
            return
        self._host_uid_seen = None
        with self._comparison_guard("compaction chain write"):
            host_uid.extend_chain(self._store, parent, child)

    def _tool_call_anchored_replay_cursor(
        self,
        messages: List[Dict[str, Any]],
        stored_rows: List[Dict[str, Any]],
    ) -> int:
        """Cursor past the leading host rows proven to be stored, row by row.

        A rebuilt agent's first ingest hands LCM the host's in-memory history:
        a trailing slice of the session that starts mid-turn, has no system row
        or compaction scaffold, and may carry host rewrites of earlier user rows
        (a timestamp prefix, emptied content). No exact-suffix rule accepts it,
        so each agent rebuild re-appended the whole slice under fresh
        timestamps (t_73572f17: one session 552,644 rows / 10,848 contents).

        The first host tool result whose full identity is stored fixes the
        alignment between host rows and stored rows. From host row 0 the rows
        are then compared position by position: assistant/tool/system rows must
        be identical, user rows must be equal under ``_user_row_rerender_key``
        (the host re-renders them) and must not carry a different gateway
        timestamp. A user row matched only through that key (or emptied) is
        provisional: the cursor passes it only when a later row
        in the run matches by full identity, so a run that ends right after it
        leaves it to be appended. Where the store holds rows the host does not
        (an interrupted turn's residue, turns left between moved dedup copies),
        the walk re-aligns forward on the next once-stored tool call and
        re-checks the host row there; a host tool row whose call the store
        holds here with other content counts as stored when the store holds
        it verbatim elsewhere. Otherwise the run ends at the first row that
        does not match, so the cursor never passes a row that is not shown to
        be stored:
        a gap in the store (rows the host holds that were never written, e.g.
        the store-free compaction fallback marks its raw tail ingested) ends
        the run at its first row, whether the gap shows on an assistant row, a
        tool row or a user row (turns whose assistant reply repeats), and a
        reused call id with new arguments fails on its assistant row. A call id
        that occurs more than once among the stored rows neither anchors nor
        counts: it cannot tell a new polling turn from an old one. Two distinct
        once-stored tool-call ids must be matched inside the run, so a short
        delta keeps dup-over-loss.

        Accepted limit: a gap row is still skipped when its user row equals its
        stored neighbour's apart from the re-render variance AND the rows after
        it are identical to the neighbour's (same prompt, same reply, e.g. a
        repeated "[<timestamp>] proceed" answered identically). Nothing in the
        rows tells such a turn from a re-render of the stored one.
        """
        stored_ids = [
            self._strip_inline_persisted_output_metadata(self._message_replay_identity(row, stored_row=True))
            for row in stored_rows
        ]
        id_uses: dict[str, int] = {}
        for row in stored_rows:
            if str(row.get("role") or "") == "tool" and row.get("tool_call_id"):
                call_id = str(row.get("tool_call_id"))
                id_uses[call_id] = id_uses.get(call_id, 0) + 1
        # A call id stored more than once (providers that number calls per
        # turn) cannot say which occurrence a host row is: never anchor on it.
        unique_ids = {call_id for call_id, uses in id_uses.items() if uses == 1}
        stored_tool_pos: dict[tuple[Any, ...], int] = {}
        for pos, (row, identity) in enumerate(zip(stored_rows, stored_ids)):
            if str(row.get("role") or "") == "tool" and str(row.get("tool_call_id") or "") in unique_ids:
                stored_tool_pos[identity] = pos
        host_ids = [
            self._strip_inline_persisted_output_metadata(self._message_replay_identity(msg)) for msg in messages
        ]
        # Stored position of each host tool row whose once-stored call id is
        # stored with this full identity; None for every other host row.
        anchor_pos = [
            stored_tool_pos.get(identity)
            if str(msg.get("role") or "") == "tool" and str(msg.get("tool_call_id") or "") in unique_ids
            else None
            for msg, identity in zip(messages, host_ids)
        ]
        offset = next((pos - idx for idx, pos in enumerate(anchor_pos) if pos is not None), None)
        if offset is None or offset < 0:
            return 0
        # A host tool row's identity counts as stored elsewhere only while the
        # store holds a copy that no host row has passed yet (Prism cb28d89fa826).
        unused_stored: dict[tuple[Any, ...], int] = {}
        for identity in stored_ids:
            unused_stored[identity] = unused_stored.get(identity, 0) + 1
        cursor = 0
        matched_ids: set[str] = set()
        idx = 0
        while idx < len(messages):
            msg = messages[idx]
            pos = idx + offset
            identity = host_ids[idx]
            role = str(msg.get("role") or "")
            # The store can hold one user turn twice in a row, once per
            # rendering, where the host holds it once (t_ca2c9470, session
            # 20261023_031240_9df89e67: "[ts] <text>" then "<text>"). Step over
            # the stored copy unless the host row is that user row itself;
            # every host row still has to match.
            while (
                0 < pos < len(stored_rows)
                and identity != stored_ids[pos]
                and role != "user"
                and str(stored_rows[pos].get("role") or "") == "user"
                and str(stored_rows[pos - 1].get("role") or "") == "user"
                and self._user_row_rerenders_stored(stored_ids[pos][1], stored_ids[pos - 1][1])
            ):
                offset += 1
                pos += 1
            if pos >= len(stored_rows):
                break
            stored_role = str(stored_rows[pos].get("role") or "")
            if role != stored_role or identity != stored_ids[pos]:
                if role == stored_role == "user" and (
                    self._user_row_rerender_key(identity[1]) == ""
                    or (
                        self._user_row_rerenders_stored(identity[1], stored_ids[pos][1])
                        and not self._user_row_stamps_differ(identity[1], stored_ids[pos][1])
                    )
                ):
                    # Provisional: the cursor passes it only when a later row
                    # in the run matches by full identity.
                    idx += 1
                    continue
                merged = (
                    self._stored_user_run_merged_by_host(identity[1], stored_ids, pos)
                    if role == stored_role == "user"
                    else 0
                )
                if merged:
                    # The host merged consecutive stored user rows into this one
                    # (t_eebb04bf: a reboot's "[System note: ...interrupted...]"
                    # resume row after the prompt it interrupted). Provisional
                    # as above, over all the stored rows it absorbed.
                    offset += merged - 1
                    idx += 1
                    continue
                if (
                    role == stored_role == "tool"
                    and str(msg.get("tool_call_id") or "") == str(stored_rows[pos].get("tool_call_id") or "")
                    and unused_stored.get(identity, 0) >= host_ids[idx:].count(identity)
                ):
                    # The store holds this tool row verbatim elsewhere, and here
                    # the same call with other content: a restart rewrote the
                    # result (t_99e38df0, session 20261109_011227_2e109b: host
                    # "[Command interrupted]", stored "[Orphan recovery: ...]").
                    # Every host copy of it from here on needs its own unused
                    # stored copy, so none of them is passed unstored.
                    unused_stored[identity] -= 1
                    cursor = idx + 1
                    idx += 1
                    continue
                # The store holds rows here the host does not (an interrupted
                # turn's residue, or turns stored between two moved dedup
                # copies; t_99e38df0). Re-align on the next host row that is a
                # once-stored tool call, only forward: stored rows are skipped,
                # host rows never, and each one still has to match. A user row
                # passed provisionally under the old offset keeps that match:
                # under the new one it lands on the residue (Prism cb28d89fa826,
                # head 6f864616). A re-sent prompt is never provisional, since
                # its gateway timestamp differs from the stored one.
                anchor = next(
                    (at - j for j, at in enumerate(anchor_pos[idx:], start=idx) if at is not None),
                    None,
                )
                if anchor is not None and anchor > offset:
                    offset = anchor
                    continue
                break
            if role == "tool" and str(msg.get("tool_call_id") or "") in unique_ids:
                matched_ids.add(str(msg.get("tool_call_id")))
            unused_stored[identity] -= 1
            cursor = idx + 1
            idx += 1
        if len(matched_ids) < 2:
            return 0
        return cursor

    @staticmethod
    def _strip_inline_persisted_output_metadata(
        identity: tuple[str, str, str, str],
    ) -> tuple[str, str, str, str]:
        """A tool row's identity without the lines the store's write path adds.

        With large-output externalization off, the write path appends
        ``[LCM persisted-output marker identity: preview_sha256=...]`` (a digest
        of the marker's own preview) and may append a file-generation line to a
        persisted-output marker (ingest_protection.py). The history a restarted
        gateway resumes from carries the marker without them (t_17732be2,
        session ..63465a4e at the 10:39 boot), so the anchored walk compares
        both sides with those lines removed. The marker text itself, preview
        included, must still be identical.
        """
        role, content, tool_call_id, tool_calls = identity
        if role != "tool" or not isinstance(content, str) or "</persisted-output>" not in content:
            return identity
        stripped = _INLINE_PERSISTED_OUTPUT_METADATA_LINES.sub("", content)
        return (role, stripped, tool_call_id, tool_calls)

    @staticmethod
    def _user_row_rerender_key(content: Any) -> str:
        """A user row's content with the host's re-render variance removed.

        Measured on the live store (session 20261108_093540_fa4b70b9, store_ids
        13007493, 12999747, 12993102, 12990342 and their later copies), the host
        re-renders a stored user row in three ways only: trailing whitespace
        dropped, a leading ``[System note: ...]`` block added or dropped, and a
        leading ``[Wed 2026-11-11 23:57:30 PST]`` timestamp added or dropped.
        A gateway restart adds a fourth (t_17732be2, session
        20261112_092254_4cd44442): the stored row carries the Discord
        ``[Triggering message id: ...]`` note after the timestamp, and the
        history the restarted gateway resumes from has it stripped. The
        wrappers stack in either order: after a restart the host row reads
        ``[ts] [System note: ...interrupted by a gateway shutdown...]\\n\\n[ts]
        <text>`` against a stored ``[ts] <text>`` (session
        20261108_093540_fa4b70b9 at the 10:39 boot), so leading wrappers are
        removed in whatever order they appear, each at most once, except that
        a system note opens room for one more timestamp (the gateway stamps the
        note and the text after it). A second timestamp with no note between
        is the user's own text and stays in the key.
        Each wrapper goes with the one separator the gateway writes after it;
        leading whitespace of the text itself is kept (indentation is content).
        Anything else is a different row. An empty key means the host emptied
        the row: skipping it drops no content, so the caller accepts it.

        """
        return ReconcileMixin._strip_user_row_wrappers(str(content or "").rstrip())

    @staticmethod
    def _user_row_rerenders_stored(host: Any, stored: Any) -> bool:
        """Whether a host user row is a re-render of a stored user row.

        Equal under ``_user_row_rerender_key``, or a merged turn re-rendered
        part by part (t_ca2c9470, session 20261113_202135_169c983f at the 21:22
        boot): the host joins consecutive user rows with "\\n\\n"
        (agent_runtime_helpers._merge_consecutive_users), the live row was
        stored as ``[ts] <a>\\n\\n[ts] [Triggering ...]\\n\\n<b>``, and the
        restarted gateway rebuilds it from the clean parts as ``<a>\\n\\n<b>``.
        Parts are compared in order. A later stored part equal to the host part
        matches as is; otherwise it matches only after losing one gateway
        timestamp opening it and the triggering note after that. So a stamp
        both rows carry (a pasted log line) matches, a stamp only the host row
        carries or a changed one does not, and any other added or changed
        paragraph, a ``[System note: ...]`` one included, ends the match.
        """
        host_part, host_sep, host_rest = ReconcileMixin._user_row_rerender_key(host).partition("\n\n")
        part, sep, rest = ReconcileMixin._user_row_rerender_key(stored).partition("\n\n")
        if part != host_part:
            return False
        while sep:
            if not host_sep:
                return False
            host_part, host_sep, host_rest = host_rest.partition("\n\n")
            part, next_sep, next_rest = rest.partition("\n\n")
            if part != host_part:
                stamped = _USER_ROW_TIMESTAMP_PREFIX.sub("", rest, count=1)
                if stamped == rest:
                    return False
                part, next_sep, next_rest = _USER_ROW_DISCORD_NOTE_PREFIX.sub("", stamped, count=1).partition("\n\n")
                if part != host_part:
                    return False
            sep, rest = next_sep, next_rest
        return not host_sep

    @staticmethod
    def _user_row_stamps_differ(host: Any, stored: Any) -> bool:
        """Whether both user rows carry a gateway timestamp on their text and they differ.

        The host re-renders a stored row by adding or dropping its timestamp,
        never by changing it, so two different stamps are two sends: a re-sent
        prompt after an interrupted turn, not a re-render of the old one (Prism
        cb28d89fa826). The stamp compared is the one right before the text; a
        restart's ``[ts] [System note: ...]`` opening carries its own.
        """

        def text_stamp(content: Any) -> str:
            text, stamp = str(content or ""), ""
            left = {wrapper: 1 for wrapper in _USER_ROW_WRAPPER_PREFIXES}
            while True:
                for wrapper in _USER_ROW_WRAPPER_PREFIXES:
                    found = wrapper.match(text) if left[wrapper] else None
                    if found and found.end():
                        text = text[found.end():]
                        left[wrapper] -= 1
                        if wrapper is _USER_ROW_SYSTEM_NOTE_PREFIX:
                            left[_USER_ROW_TIMESTAMP_PREFIX] = 1
                        elif wrapper is _USER_ROW_TIMESTAMP_PREFIX:
                            stamp = found.group(0).strip()
                        break
                else:
                    return stamp

        host_stamp, stored_stamp = text_stamp(host), text_stamp(stored)
        return bool(host_stamp and stored_stamp and host_stamp != stored_stamp)

    @staticmethod
    def _stored_user_run_merged_by_host(
        host: Any,
        stored_ids: List[tuple[Any, ...]],
        pos: int,
    ) -> int:
        """How many consecutive stored user rows from ``pos`` the host row merges, or 0.

        The host joins consecutive user rows with "\\n\\n" when it rebuilds its
        history (agent_runtime_helpers._merge_consecutive_users), while the
        store keeps each row it was given. Session 20261017_083333_13cf5395 at
        the 00:52:04 boot (t_eebb04bf): store_ids 13918005 (the prompt) and
        13918006 (the reboot's "[System note: ...interrupted...]" resume row)
        came back as one host row, the walk stopped there and 225 stored rows
        were appended again. Only runs of two or more stored user rows count,
        compared under the single-row re-render rules.
        """
        parts: list[str] = []
        end = pos
        while end < len(stored_ids) and stored_ids[end][0] == "user":
            parts.append(str(stored_ids[end][1] or ""))
            end += 1
            if len(parts) < 2:
                continue
            joined = "\n\n".join(parts)
            if ReconcileMixin._user_row_rerenders_stored(host, joined) and not ReconcileMixin._user_row_stamps_differ(
                host, joined
            ):
                return len(parts)
        return 0

    @staticmethod
    def _strip_user_row_wrappers(text: str) -> str:
        left = {wrapper: 1 for wrapper in _USER_ROW_WRAPPER_PREFIXES}
        while True:
            for wrapper in _USER_ROW_WRAPPER_PREFIXES:
                if not left[wrapper]:
                    continue
                rest = wrapper.sub("", text, count=1)
                if rest != text:
                    text = rest
                    left[wrapper] -= 1
                    if wrapper is _USER_ROW_SYSTEM_NOTE_PREFIX:
                        left[_USER_ROW_TIMESTAMP_PREFIX] = 1
                    break
            else:
                return text

    def _raw_externalized_placeholder_replay_identity(self, msg: Dict[str, Any]) -> tuple[str, str, str, str]:
        return (
            str(msg.get("role") or "unknown"),
            normalize_content_value(msg.get("content")) or "",
            self._stable_tool_calls_identity(msg.get("tool_calls")),
            str(msg.get("tool_call_id") or ""),
        )

    def _cached_stored_row_identities(
        self,
        stored: Dict[str, Any],
        previous_cache: dict[int, tuple[tuple[Any, ...], tuple[Any, ...], Optional[tuple[Any, ...]]]],
        next_cache: dict[int, tuple[tuple[Any, ...], tuple[Any, ...], Optional[tuple[Any, ...]]]],
    ) -> tuple[tuple[Any, ...], Optional[tuple[Any, ...]]]:
        """Return (replay identity, active-cleanup identity) for one stored row.

        A stored row's identity is a pure function of its own fields unless its
        content or tool calls carry an externalized/ingest placeholder or a
        persisted-output marker; those rows resolve payload files and are always
        recomputed. Every other row is reused when the fields it was computed
        from are unchanged, so a GC rewrite or reassigned row recomputes.
        """
        content = stored.get("content")
        tool_calls = stored.get("tool_calls")
        uncacheable = (isinstance(content, str) and ("xternalized" in content or "persisted-output" in content)) or (
            bool(tool_calls) and "xternalized" in repr(tool_calls)
        )
        if uncacheable:
            identity = self._message_replay_identity(stored, stored_row=True)
            return identity, self._active_cleanup_replay_identity(identity)
        key = (
            self._session_id,
            stored.get("session_id"),
            stored.get("role"),
            content,
            stored.get("tool_call_id"),
            tool_calls,
        )
        store_id = stored.get("store_id")
        hit = previous_cache.get(store_id)
        if hit is not None and hit[0] == key:
            next_cache[store_id] = hit
            return hit[1], hit[2]
        identity = self._message_replay_identity(stored, stored_row=True)
        cleanup_identity = self._active_cleanup_replay_identity(identity)
        next_cache[store_id] = (key, identity, cleanup_identity)
        return identity, cleanup_identity

    def _get_store_id_map_for_messages(self, messages: List[Dict[str, Any]]) -> dict[int, int]:
        """Map live rows (by ``id()``) to their stored rows after the compaction frontier. ``uid`` takes the row with
        the message's id, and compares text only for rows the ids cannot decide; ``shadow`` logs the differences."""
        mode = self._config.replay_identity
        by_id: dict[int, int] = {}
        if mode == "uid":
            with self._comparison_guard("row map"):
                by_id, undecided = self._store_id_map_by_host_uid(messages)
                if not undecided:
                    self._count_placeholder_identities(messages)
                    return by_id
        # Each active message's identity is needed up to three times per call.
        with self._replay_identity_memo_scope():
            by_text = self._compute_store_id_map_for_messages(messages)
        if mode == "shadow":
            with self._comparison_guard("row map"):
                self._log_row_map_differences(messages, by_text)
        taken = set(by_id.values())
        return {**{at: store_id for at, store_id in by_text.items() if store_id not in taken}, **by_id}

    def _store_id_map_by_host_uid(self: LCMEngine, messages: List[Dict[str, Any]]) -> tuple[dict[int, int], bool]:
        """The rows found by id, and whether another row of the list may be stored without one. An id on two rows of
        the list names neither."""
        stored = host_uid.stored_ids(self._store, self._session_id, self._last_compacted_store_id)
        uids = {id(msg): host_uid.uids_of(msg) for msg in messages}
        uses = Counter(own[0] for own in uids.values() if own)
        by_id = {at: stored[own[0]] for at, own in uids.items() if own and own[0] in stored and uses[own[0]] == 1}
        rest = [msg for msg in messages if id(msg) not in by_id and not self._is_emitted_row(msg)]
        undecided = any(not (own := uids[id(msg)]) or uses[own[0]] > 1 for msg in rest) or (
            bool(rest) and host_uid.has_unbound_rows(self._store, self._session_id)
            and self._may_hold_unbound_rows([by_id.get(id(msg)) for msg in messages]))
        return by_id, undecided

    def _log_row_map_differences(self: LCMEngine, messages: List[Dict[str, Any]], by_text: dict[int, int]) -> None:
        """``shadow``: log once each message the ids map to another stored row than its text does."""
        by_id, undecided = self._store_id_map_by_host_uid(messages)
        for msg in messages:
            today, found = by_text.get(id(msg)), by_id.get(id(msg))
            uids = host_uid.uids_of(msg)
            if today == found or not uids or (found is None and undecided):
                continue
            if host_uid.first_time(self._store, "map", self._session_id, uids[0]):
                logger.info("record_mismatch name=lcm_store_id_map key=%s session=%s today=%s by_id=%s role=%s",
                            uids[0], self._session_id, today, found, msg.get("role"))

    def _count_placeholder_identities(self, messages: List[Dict[str, Any]]) -> dict[tuple[str, str, str, str], int]:
        counts: dict[tuple[str, str, str, str], int] = {}
        for msg in messages:
            msg_content = normalize_content_value(msg.get("content")) or ""
            if msg.get("store_id") is None and self._content_has_externalized_placeholder_ref(msg_content):
                raw_identity = self._raw_externalized_placeholder_replay_identity(msg)
                counts[raw_identity] = counts.get(raw_identity, 0) + 1
        self._current_compress_placeholder_identity_counts = counts
        return counts

    def _compute_store_id_map_for_messages(self, messages: List[Dict[str, Any]]) -> dict[int, int]:
        """Map current raw message objects back to store_ids in stable order.

        Matching starts strictly after ``_last_compacted_store_id`` so repeated
        content from older already-compacted history cannot hijack the mapping.
        Synthetic summary messages simply fail to match and are skipped.  When
        active context has more occurrences of an identical replay identity than
        the store has, the surplus earliest active occurrences are treated as
        synthetic/carry-over and left unmapped so they cannot steal later stored
        literal copies with the same content.
        """
        candidates: list[Dict[str, Any]] = []
        next_candidate_after = self._last_compacted_store_id
        while True:
            page = self._store.get_session_messages_after(
                self._session_id,
                after_store_id=next_candidate_after,
            )
            if not page:
                break
            candidates.extend(page)
            next_candidate_after = page[-1]["store_id"]
        active_identity_counts: dict[tuple[Any, ...], int] = {}
        for msg in messages:
            identity = self._message_replay_identity(msg)
            active_identity_counts[identity] = active_identity_counts.get(identity, 0) + 1
        stored_identity_counts: dict[tuple[Any, ...], int] = {}
        stored_cleanup_identity_counts: dict[tuple[Any, ...], int] = {}
        # Capture each candidate's identity (and its cleanup variant) here - both
        # are already computed for the counts below, so this adds no work. The
        # match-probe loops reuse them instead of recomputing
        # _message_replay_identity(stored_row=True) for every (message, probe)
        # pair. That call is expensive when a stored row carries an externalized
        # payload (JSON canonicalization + a payload-file read), so eliminating
        # the O(candidates^2) recomputes removes repeated disk reads on
        # tool-output-heavy histories. Raw-placeholder identities stay lazy (see
        # the memo below) since most rows never need them.
        stored_identities: list[tuple[Any, ...]] = []
        stored_cleanup_identities: list[Optional[tuple[Any, ...]]] = []
        # Callers re-map the whole uncompacted backlog several times per turn,
        # so stored-row identities are kept across calls (see
        # _cached_stored_row_identities); the dict is rebuilt from this call's
        # candidates so it never outgrows the live backlog.
        previous_stored_cache = getattr(self, "_stored_row_identity_cache", None) or {}
        next_stored_cache: dict[int, tuple[tuple[Any, ...], tuple[Any, ...], Optional[tuple[Any, ...]]]] = {}
        for stored in candidates:
            identity, cleanup_identity = self._cached_stored_row_identities(
                stored,
                previous_stored_cache,
                next_stored_cache,
            )
            stored_identities.append(identity)
            stored_cleanup_identities.append(cleanup_identity)
            stored_identity_counts[identity] = stored_identity_counts.get(identity, 0) + 1
            if cleanup_identity is not None:
                stored_cleanup_identity_counts[cleanup_identity] = (
                    stored_cleanup_identity_counts.get(cleanup_identity, 0) + 1
                )
        self._stored_row_identity_cache = next_stored_cache

        # Lazily memoize raw-placeholder identities: only the placeholder-ref
        # paths need them, and most histories have few (or none), so computing
        # them on demand keeps the common case free.
        _raw_placeholder_identity_cache: dict[int, tuple[str, str, str, str]] = {}

        def stored_raw_placeholder_identity(probe_idx: int) -> tuple[str, str, str, str]:
            cached = _raw_placeholder_identity_cache.get(probe_idx)
            if cached is None:
                cached = self._raw_externalized_placeholder_replay_identity(candidates[probe_idx])
                _raw_placeholder_identity_cache[probe_idx] = cached
            return cached
        active_surplus_skips: dict[tuple[Any, ...], int] = {}
        generated_surplus_skip_message_ids: set[int] = set()
        generated_placeholder_message_ids = getattr(
            self,
            "_generated_ignored_active_replay_placeholder_message_ids",
            set(),
        )
        for identity, active_count in active_identity_counts.items():
            wanted_cleanup_identity = self._active_cleanup_replay_identity(identity)
            stored_exact = stored_identity_counts.get(identity, 0)
            stored_cleanup = 0
            if wanted_cleanup_identity is not None:
                stored_cleanup = stored_cleanup_identity_counts.get(wanted_cleanup_identity, 0)
            stored_available = max(stored_exact, stored_cleanup)
            if active_count > stored_available:
                surplus_count = active_count - stored_available
                for msg in messages:
                    if surplus_count <= 0:
                        break
                    if id(msg) not in generated_placeholder_message_ids:
                        continue
                    if self._message_replay_identity(msg) != identity:
                        continue
                    generated_surplus_skip_message_ids.add(id(msg))
                    surplus_count -= 1
                if surplus_count > 0:
                    active_surplus_skips[identity] = surplus_count

        placeholder_identity_counts = self._count_placeholder_identities(messages)

        def find_raw_placeholder_match_index(
            raw_identity: tuple[str, str, str, str],
            start_idx: int,
        ) -> int | None:
            probe_idx = start_idx
            while probe_idx < len(candidates):
                if stored_raw_placeholder_identity(probe_idx) == raw_identity:
                    return probe_idx
                probe_idx += 1
            return None

        def find_message_match_index(msg: Dict[str, Any], start_idx: int) -> int | None:
            msg_content = normalize_content_value(msg.get("content")) or ""
            if msg.get("store_id") is None and self._content_has_externalized_placeholder_ref(msg_content):
                raw_identity = self._raw_externalized_placeholder_replay_identity(msg)
                raw_match_idx = find_raw_placeholder_match_index(raw_identity, start_idx)
                if raw_match_idx is not None:
                    return raw_match_idx

            message_identity = self._message_replay_identity(msg)
            wanted_cleanup_identity = self._active_cleanup_replay_identity(message_identity)
            probe_idx = start_idx
            while probe_idx < len(candidates):
                stored_identity = stored_identities[probe_idx]
                if stored_identity == message_identity:
                    return probe_idx
                if (
                    wanted_cleanup_identity is not None
                    and stored_cleanup_identities[probe_idx] == wanted_cleanup_identity
                ):
                    return probe_idx
                probe_idx += 1
            return None

        def matched_remaining_message_ids(
            message_start_idx: int,
            start_store_idx: int,
            surplus_skips: dict[tuple[Any, ...], int],
        ) -> set[int]:
            matched_message_ids: set[int] = set()
            local_surplus_skips = dict(surplus_skips)
            probe_idx = start_store_idx
            for remaining_msg in messages[message_start_idx:]:
                msg_content = normalize_content_value(remaining_msg.get("content")) or ""
                if (
                    remaining_msg.get("store_id") is None
                    and self._content_has_externalized_placeholder_ref(msg_content)
                ):
                    raw_identity = self._raw_externalized_placeholder_replay_identity(remaining_msg)
                    raw_match_idx = find_raw_placeholder_match_index(raw_identity, probe_idx)
                    if raw_match_idx is not None:
                        matched_message_ids.add(id(remaining_msg))
                        probe_idx = raw_match_idx + 1
                        continue
                message_identity = self._message_replay_identity(remaining_msg)
                if id(remaining_msg) in generated_surplus_skip_message_ids:
                    continue
                surplus = local_surplus_skips.get(message_identity, 0)
                if surplus > 0:
                    local_surplus_skips[message_identity] = surplus - 1
                    continue
                match_idx = find_message_match_index(remaining_msg, probe_idx)
                if match_idx is None:
                    continue
                matched_message_ids.add(id(remaining_msg))
                probe_idx = match_idx + 1
            return matched_message_ids

        ids_by_message_id: dict[int, int] = {}
        store_idx = 0
        for msg_idx, msg in enumerate(messages):
            msg_content = normalize_content_value(msg.get("content")) or ""
            if msg.get("store_id") is None and self._content_has_externalized_placeholder_ref(msg_content):
                raw_identity = self._raw_externalized_placeholder_replay_identity(msg)
                if placeholder_identity_counts.get(raw_identity, 0) > 1:
                    match_idx = find_raw_placeholder_match_index(raw_identity, store_idx)
                    if match_idx is not None:
                        ids_by_message_id[id(msg)] = candidates[match_idx]["store_id"]
                        store_idx = match_idx + 1
                else:
                    # Prefer a later duplicate only when it does not orphan
                    # later active messages that still need monotonic mapping.
                    first_match_idx = find_raw_placeholder_match_index(raw_identity, store_idx)
                    if first_match_idx is not None:
                        baseline_suffix_ids = matched_remaining_message_ids(
                            msg_idx + 1,
                            first_match_idx + 1,
                            active_surplus_skips,
                        )
                    else:
                        baseline_suffix_ids = set()
                    probe_idx = len(candidates) - 1
                    while first_match_idx is not None and probe_idx >= first_match_idx:
                        stored = candidates[probe_idx]
                        if stored_raw_placeholder_identity(probe_idx) == raw_identity:
                            candidate_suffix_ids = matched_remaining_message_ids(
                                msg_idx + 1,
                                probe_idx + 1,
                                active_surplus_skips,
                            )
                            if not baseline_suffix_ids.issubset(candidate_suffix_ids):
                                probe_idx -= 1
                                continue
                            ids_by_message_id[id(msg)] = stored["store_id"]
                            store_idx = probe_idx + 1
                            break
                        probe_idx -= 1
                if id(msg) in ids_by_message_id:
                    continue
            message_identity = self._message_replay_identity(msg)
            if id(msg) in generated_surplus_skip_message_ids:
                continue
            surplus = active_surplus_skips.get(message_identity, 0)
            if surplus > 0:
                active_surplus_skips[message_identity] = surplus - 1
                continue
            match_idx = find_message_match_index(msg, store_idx)
            if match_idx is not None:
                ids_by_message_id[id(msg)] = candidates[match_idx]["store_id"]
                store_idx = match_idx + 1

        return ids_by_message_id
