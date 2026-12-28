"""Arm-B two-pass capture router for the Track A-lite drain worker (Phase 2.5).

FLAG-GATED, default OFF (`mem0_capture_router.enabled` in mem0.json). When OFF the drain worker's
behavior is byte-identical to today — this module is never invoked.

When ON, the router runs ADDITIVELY on top of the unchanged mem0 write path:

  drain_once():
    self._add(messages, kwargs)          <- UNCHANGED: mem0 server-side extraction + gate writes the
                                            preference/ops_state facts to the store, exactly as today
                                            (certified gate, exactly-once reconcile, post-write scrub
                                            all preserved). This IS "the existing mem0 write path".
    router.route_turn(...)               <- NEW, best-effort, never breaks the turn: two DEDICATED
                                            extraction passes run CONCURRENTLY (armB-prefs + armB-world),
                                            codex-bridge PRIMARY, gemini-bridge FALLBACK on error/timeout;
                                            then the deterministic class router:
                                              preference / ops_state -> "mem0" destination (already
                                                  written by _add above; the router does NOT re-write them)
                                              world_entity / event   -> DEDUPED against the prefs-pass
                                                  output (the benchmark's leak fix), then written as
                                                  STAGED markdown to the staging dir with frontmatter.

STAGING (the Phase 2.5 gate): while `staging_mode` is true (default), world/event facts are written to
~/.hermes/state/capture-router-staged/<date>/<turn_id>.md — NOT to mem0, NOT to the brain repo/inbox.
Flipping `staging_mode` false (a config flip, not a code change) redirects those same writes to the
gbrain capture inbox (`brain_inbox_dir`) which the nightly sync ingests. Go-live is a knob, not a diff.

The bridge URLs, their secret refs and `brain_inbox_dir` have NO default (config_schema.REQUIRED):
an enabled block missing one logs a MissingConfigKey naming it and the router stays off.

The benchmark (benchmark-report.md) chose Arm B: two dedicated passes beat one merged prompt on the
world domain (+16 F1). Its wiring notes: run the two passes CONCURRENTLY, and dedup the world pass
against the prefs pass (B's world pass leaks user-ops junk as low-value world candidates).
"""

from __future__ import annotations

import glob
import json
import logging
import os
import re
import threading
import time
from pathlib import Path
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from agent.only_model_endpoint import require_model_endpoint

try:
    from .config_schema import REQUIRED, MissingConfigKey, require
except ImportError:  # loaded as a top-level module (tests / live_e2e harness)
    from config_schema import REQUIRED, MissingConfigKey, require  # type: ignore

logger = logging.getLogger(__name__)

# The four capture classes plus the "nothing worth capturing" sentinel.
PREFS_CLASSES = ("preference", "ops_state")
WORLD_CLASSES = ("world_entity", "event")
ALL_CLASSES = PREFS_CLASSES + WORLD_CLASSES + ("none",)

_DEFAULT_STAGING_DIR = "~/.hermes/state/capture-router-staged"

# Prompt assets live alongside the plugin (copied from the benchmark harness so the live wiring does
# not depend on a path under ~/.hermes/plans, which is not shipped with the plugin).
_PROMPT_DIR = os.path.join(os.path.dirname(__file__), "assets")
_PREFS_PROMPT_FILE = "capture_router_armB_prefs.md"
_WORLD_PROMPT_FILE = "capture_router_armB_world.md"


# ---------------------------------------------------------------------------
# Candidate parsing (shared shape with bench/run_arms.py)
# ---------------------------------------------------------------------------

def parse_candidates(text: str) -> Optional[List[Dict[str, Any]]]:
    """Best-effort parse of a model extraction response into a candidate list, or None if unparseable.
    Mirrors bench/run_arms.py so the live path and the benchmark agree on output shape."""
    t = (text or "").strip()
    if t.startswith("```"):
        t = t.split("```")[1]
        if t.startswith("json"):
            t = t[4:]
    try:
        d = json.loads(t)
    except Exception:
        try:
            d = json.loads(t[t.index("{"):t.rindex("}") + 1])
        except Exception:
            return None
    c = d.get("candidates")
    if not isinstance(c, list):
        return None
    out: List[Dict[str, Any]] = []
    for x in c:
        if isinstance(x, dict) and x.get("content"):
            cand = {
                "content": str(x["content"]),
                "class": str(x.get("class", "")).strip(),
                "confidence": x.get("confidence"),
            }
            # experience-lane fields (capture_experience.py); absent from the prefs/world shapes
            for k in ("ids", "outcome", "occurred"):
                if k in x:
                    cand[k] = x[k]
            out.append(cand)
    return out


# ---------------------------------------------------------------------------
# Dedup (the benchmark's leak fix)
# ---------------------------------------------------------------------------

_WORD_RE = re.compile(r"[a-z0-9]+")


def _tokens(text: str) -> set:
    return set(_WORD_RE.findall((text or "").lower()))


def dedup_world_against_prefs(
    world_cands: List[Dict[str, Any]],
    prefs_cands: List[Dict[str, Any]],
    *,
    overlap_threshold: float = 0.6,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Drop world-pass candidates that are really the SAME fact as a prefs-pass candidate — B's world
    pass leaks the user's own config/ops as low-value world_entity/event candidates (benchmark
    secondary finding). Deterministic Jaccard-style token overlap: a world candidate whose token set
    overlaps a prefs candidate at >= threshold (relative to the smaller set) is a duplicate.

    Returns (kept, dropped). Order-preserving and side-effect free (pure) so it is trivially testable.
    """
    prefs_token_sets = [_tokens(c.get("content", "")) for c in prefs_cands]
    kept: List[Dict[str, Any]] = []
    dropped: List[Dict[str, Any]] = []
    for wc in world_cands:
        wt = _tokens(wc.get("content", ""))
        is_dup = False
        if wt:
            for pt in prefs_token_sets:
                if not pt:
                    continue
                inter = len(wt & pt)
                denom = min(len(wt), len(pt))
                if denom and (inter / denom) >= overlap_threshold:
                    is_dup = True
                    break
        (dropped if is_dup else kept).append(wc)
    return kept, dropped


# ---------------------------------------------------------------------------
# Two-pass extraction with primary/fallback provider
# ---------------------------------------------------------------------------

# Primary-lane cooldown gate. When codex-bridge (CLIProxyAPI) answers 429 it names how long its
# credentials are cooling down (`{"error": {"code": "model_cooldown", "reset_seconds": N}}`). Every
# capture fired two passes straight into that 429 (94 wasted calls / 50 min on 2026-09-25, codex
# capped for days) before falling back. While the reset window is open, route straight to the
# fallback. Process-wide and keyed by primary URL so every extractor instance (one per mem0 provider
# instance) shares one view of the lane. Capped so an early recovery (a new credential) is re-probed.
_COOLDOWN_DEFAULT_S = 60.0
_COOLDOWN_MAX_S = 1800.0
_primary_cooldown_until: Dict[str, float] = {}
_primary_cooldown_lock = threading.Lock()


def _cooldown_seconds_from_429(err: urllib.error.HTTPError) -> Tuple[float, str]:
    """Seconds to skip the primary after a 429, and where that number came from.

    Order: the bridge's `error.reset_seconds` (CLIProxyAPI model_cooldown body), then a numeric
    Retry-After header, then a short default. Always clamped to (0, _COOLDOWN_MAX_S]."""
    secs: Optional[float] = None
    source = "default"
    try:
        body = err.read()
        payload = json.loads(body.decode("utf-8", "replace")) if body else {}
        inner = payload.get("error") if isinstance(payload, dict) else None
        if isinstance(inner, dict) and inner.get("reset_seconds") is not None:
            secs = float(inner["reset_seconds"])
            source = str(inner.get("code") or "reset_seconds")
    except Exception:
        secs = None
    if secs is None:
        try:
            ra = (err.headers or {}).get("Retry-After")
            if ra is not None:
                secs = float(ra)
                source = "retry-after"
        except Exception:
            secs = None
    if secs is None or secs <= 0:
        secs, source = _COOLDOWN_DEFAULT_S, "default"
    return min(secs, _COOLDOWN_MAX_S), source


def primary_cooldown_remaining(url: str, now: Optional[float] = None) -> float:
    """Seconds left on the primary's cooldown gate (0.0 when the primary may be tried)."""
    with _primary_cooldown_lock:
        until = _primary_cooldown_until.get(url, 0.0)
    return max(0.0, until - (time.time() if now is None else now))


def reset_primary_cooldowns() -> None:
    """Clear every cooldown gate (tests / operator)."""
    with _primary_cooldown_lock:
        _primary_cooldown_until.clear()


# gemini-bridge records these as CLAIMED fields only (attribution SPEC I5): they never decide auth
# or consumer. Charset/length match the bridge's claim sanitizer. Sent on the fallback leg only.
_CLAIM_RE = re.compile(r"[^A-Za-z0-9_.:/-]")


def _reply_shape(text: Any) -> str:
    """A model reply described by length and (for a JSON object) its top-level keys only."""
    if not isinstance(text, str):
        return f"type={type(text).__name__}"
    shape = f"len={len(text)}"
    try:
        obj = json.loads(text)
    except Exception:
        return shape
    if isinstance(obj, dict):
        shape += f" keys={sorted(str(k)[:40] for k in obj)[:10]}"
    else:
        shape += f" json={type(obj).__name__}"
    return shape


def active_home() -> str:
    """The HERMES_HOME of the CALLER's context (per-request override included), as an absolute
    path. Stamped on each queued turn so the drain can read the queuing home's own config: the
    profile label cannot name homes outside the profiles layout ("custom"). Never raises ("")."""
    try:
        from hermes_constants import get_hermes_home
        return str(Path(get_hermes_home()).expanduser().absolute())
    except Exception:
        return ""


def active_profile_name() -> str:
    """The active profile name in the CALLER's context, raw. Never raises ("" on failure).

    Resolve this on the turn thread (where the per-request home ContextVar is set) and carry it
    with the turn: the drain thread and its extraction pool do not inherit that ContextVar, so a
    lookup there reports the process-default profile for an in-process profile override."""
    try:
        from hermes_cli.profiles import get_active_profile_name
        profile = str(get_active_profile_name() or "")
    except Exception:
        profile = ""
    return profile


def fallback_claim_headers(profile: Optional[str] = None) -> Dict[str, str]:
    """Claim headers for the gemini-bridge fallback leg. Never raises.

    `profile` is the turn's originating profile, captured at enqueue time. None (legacy queue rows
    that predate the stamp) falls back to resolving in the current context."""
    if profile is None:
        profile = active_profile_name()
    profile = _CLAIM_RE.sub("-", str(profile).strip())[:64] or "default"
    return {"x-hermes-aux-task": "mem0_capture", "x-hermes-profile": profile}


# t_52ac3307: the codex primary is CLIProxyAPI (:18812, key class mem0-capture -> harness hermes in
# subs lanes.CPA_CALLER_KEYS). X-Fleet-Caller names the profile whose turn this capture is for; the
# proxy records it on the usage record (a CLAIM: never routed on, never forwarded upstream).
# Grammar is the proxy's: keys allowlisted, values [A-Za-z0-9._:-]{1,64} (no '/', unlike _CLAIM_RE).
_FLEET_CLAIM_RE = re.compile(r"[^A-Za-z0-9._:-]")


def primary_claim_headers(profile: Optional[str] = None) -> Dict[str, str]:
    """X-Fleet-Caller for the codex (CLIProxyAPI) primary leg. Never raises; {} when disabled."""
    if os.environ.get("HERMES_ATTRIBUTION_HEADER", "on").strip().lower() in ("off", "0", "false", "no"):
        return {}
    if profile is None:
        profile = active_profile_name()
    agent = _FLEET_CLAIM_RE.sub("-", str(profile).strip())[:64] or "default"
    return {"X-Fleet-Caller": f"harness=hermes;agent={agent};kind=aux;task=mem0-capture"}


# Process-wide secret cache for the default 1Password reader (see BridgeExtractor.__init__).
_PROCESS_SECRET_CACHE: Dict[str, Tuple[str, float]] = {}
_PROCESS_SECRET_LOCKS: Dict[str, threading.Lock] = {}
_PROCESS_SECRET_LOCKS_GUARD = threading.Lock()


class BridgeExtractor:
    """Runs one extraction pass against codex-bridge (PRIMARY); on ANY error/timeout falls back to
    gemini-bridge. Both are OpenAI-compatible /v1/chat/completions endpoints behind a bearer secret.

    The secret is resolved the same way the bridges' own launchers do — `op read` from 1Password
    (fleet service-account token), no new env var, no secret on disk. A caller may inject an
    `auth_fn`/`http_fn` for tests so no network or 1Password access is needed.
    """

    def __init__(
        self,
        *,
        primary_url: str,
        fallback_url: str,
        primary_secret_ref: str,
        fallback_secret_ref: str,
        model: str = "astra",
        fallback_model: Optional[str] = None,
        timeout_s: float = 180.0,
        http_fn: Optional[Callable[[str, bytes, Dict[str, str], float], str]] = None,
        auth_fn: Optional[Callable[[str], str]] = None,
    ):
        self._primary_url = primary_url
        self._fallback_url = fallback_url
        self._model = model
        # gemini-bridge advertises different model ids; a caller can pin one. Default: let the bridge
        # pick its default model by omitting an id it doesn't know when the passthrough model is unknown.
        # The fallback bridge (gemini) does NOT share the primary's (codex) model namespace, so
        # passing the primary id through 400s every fallback ("unknown model 'gpt-…'") — the
        # fallback leg was structurally dead until 2026-09-07. Default to the bridge's own
        # family alias, which gemini-bridge re-resolves to the newest live Flash tier.
        self._fallback_model = fallback_model or "gemini-flash"
        self._primary_ref = primary_secret_ref
        self._fallback_ref = fallback_secret_ref
        self._timeout_s = timeout_s
        self._http = http_fn or self._default_http
        self._auth = auth_fn or self._op_read
        # ref -> (secret, fetched_at). TTL'd so a rotated 1Password token recovers without a
        # process restart (Greptile #250 P2); per-ref locks so concurrent first-turn passes
        # don't spawn duplicate `op read` subprocesses (Greptile #250 P2).
        # The default (1Password) reader shares ONE cache per process (t_f32095d5): every mem0
        # provider builds its own extractor, and a per-instance cache re-read both refs on each
        # new provider / drain-owner handover across the gateway's agents.
        if auth_fn is None:
            self._secret_cache = _PROCESS_SECRET_CACHE
            self._secret_locks = _PROCESS_SECRET_LOCKS
            self._secret_locks_guard = _PROCESS_SECRET_LOCKS_GUARD
        else:
            self._secret_cache: Dict[str, Tuple[str, float]] = {}
            self._secret_locks: Dict[str, threading.Lock] = {}
            self._secret_locks_guard = threading.Lock()
        self._secret_ttl_s = 3600.0
        # A failed read ("") is retried after this; an auth failure re-reads at most this often
        # (t_8ca13fd0: a bridge 401ing every call forked `op read` once per capture).
        self._secret_retry_s = 60.0

    # -- provider plumbing --------------------------------------------------
    @staticmethod
    def _op_binary() -> str:
        """The real 1Password CLI, skipping any ``gh-shim`` PATH dir.

        Agent processes carry a fleet shim dir (``var/gh-shim``) first on PATH whose ``op``
        refuses ``read`` under ``HERMES_AGENT`` (exit 77) to stop tool-call probe loops. This
        router is the gateway's own sanctioned secret read, not a tool call, so it must reach the
        real binary: ``OP_BIN`` if set, else the first executable ``op`` outside a gh-shim dir.
        """
        explicit = os.environ.get("OP_BIN", "").strip()
        if explicit:
            return explicit
        for d in os.environ.get("PATH", "").split(os.pathsep):
            if not d or "gh-shim" in d:
                continue
            candidate = os.path.join(d, "op")
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
        return "op"

    @staticmethod
    def _op_cached_read() -> Optional[str]:
        """The fleet's cached 1Password reader (``<fleet root>/scripts/op-cached-read``), or None.

        It shares one disk cache + refresh lease across every process, serves the last-known-good
        value on a 429, and maps a vault name to its ID. A raw ``op read`` per process re-spent
        the account bucket on every read and failed outright once the bucket was empty
        (t_f32095d5: ~8.7 reads/min from the gateways against a 3.5/min budget)."""
        try:
            from hermes_constants import get_default_hermes_root
            path = get_default_hermes_root() / "scripts" / "op-cached-read"
        except Exception:
            return None
        return str(path) if path.is_file() else None

    @staticmethod
    def _op_read(ref: str) -> str:
        import subprocess
        import sys
        cached = BridgeExtractor._op_cached_read()
        cmd = [sys.executable, cached, ref] if cached else [BridgeExtractor._op_binary(), "read", ref]
        try:
            out = subprocess.run(
                cmd,
                capture_output=True,
                text=True, encoding="utf-8", errors="replace",
                timeout=20,
                stdin=subprocess.DEVNULL,
            )
            if out.returncode == 0:
                return out.stdout.strip()
            # op's stderr names the cause (unknown vault, no account, rate limit); t_f913395e
            # spent a probe recovering it because this line used to drop it.
            logger.warning("capture-router: op read %s failed rc=%s: %s", ref, out.returncode,
                           ((out.stderr or "").strip().splitlines() or [""])[-1][:300])
        except Exception as e:
            logger.warning("capture-router: op read %s error: %s", ref, e)
        return ""

    def _cached_secret(self, ref: str) -> Optional[str]:
        hit = self._secret_cache.get(ref)
        if hit is None:
            return None
        # failed fetch ("") is cached briefly so a down `op` doesn't stampede
        ttl = self._secret_ttl_s if hit[0] else self._secret_retry_s
        return hit[0] if (time.time() - hit[1]) < ttl else None

    def _secret(self, ref: str) -> str:
        hit = self._cached_secret(ref)
        if hit is not None:
            return hit
        with self._secret_locks_guard:
            lock = self._secret_locks.setdefault(ref, threading.Lock())
        with lock:
            # double-check under the lock — the other pass may have minted while we waited
            hit = self._cached_secret(ref)
            if hit is not None:
                return hit
            secret = self._auth(ref) or ""
            self._secret_cache[ref] = (secret, time.time())
            return secret

    def invalidate_secret(self, ref: str) -> bool:
        """Drop a cached secret (called on auth-shaped errors so rotation heals mid-process).
        Refused (False) when the value was read less than `_secret_retry_s` ago: a fresh re-read
        would return the same value, so the caller must fail instead of forking `op` again."""
        hit = self._secret_cache.get(ref)
        if hit is not None and (time.time() - hit[1]) < self._secret_retry_s:
            return False
        self._secret_cache.pop(ref, None)
        return True

    @staticmethod
    def _default_http(url: str, body: bytes, headers: Dict[str, str], timeout: float) -> str:
        require_model_endpoint(url, "capture call")
        from agent.fork_ext import lane_door
        req = urllib.request.Request(url, data=body, headers=headers)
        with lane_door.urlopen(req, timeout=timeout) as r:
            return r.read().decode("utf-8")

    def _call(self, url: str, secret_ref: str, model: str, system_prompt: str,
              user: str, assistant: str,
              extra_headers: Optional[Dict[str, str]] = None,
              ) -> Tuple[List[Dict[str, Any]], Dict[str, Any], float]:
        user_content = f"USER MESSAGE:\n{user}\n\nASSISTANT REPLY:\n{assistant}"
        body = json.dumps({
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
        }).encode("utf-8")
        headers = {"Content-Type": "application/json",
                   "Authorization": f"Bearer {self._secret(secret_ref)}"}
        if extra_headers:
            headers.update(extra_headers)
        t0 = time.time()
        raw = self._http(url, body, headers, self._timeout_s)
        latency = time.time() - t0
        resp = json.loads(raw)
        text = resp["choices"][0]["message"]["content"]
        usage = resp.get("usage", {}) or {}
        cands = parse_candidates(text)
        if cands is None:
            # Never the reply text: it can echo a credential and this message reaches warning logs.
            raise ValueError(f"unparseable extraction output: {_reply_shape(text)}")
        return cands, usage, latency

    def _call_with_auth_retry(self, url: str, secret_ref: str, model: str, system_prompt: str,
                              user: str, assistant: str,
                              extra_headers: Optional[Dict[str, str]] = None,
                              ) -> Tuple[List[Dict[str, Any]], Dict[str, Any], float]:
        """_call, but on an auth-shaped failure (401/403) drop the cached secret and retry once —
        so a rotated 1Password token heals mid-process instead of failing until restart."""
        try:
            return self._call(url, secret_ref, model, system_prompt, user, assistant, extra_headers)
        except urllib.error.HTTPError as e:
            if e.code in (401, 403) and self.invalidate_secret(secret_ref):
                logger.warning("capture-router: auth-shaped %s from %s — refreshing secret and retrying",
                               e.code, url)
                return self._call(url, secret_ref, model, system_prompt, user, assistant,
                                  extra_headers)
            raise

    def extract(self, system_prompt: str, user: str, assistant: str,
                profile: Optional[str] = None) -> Dict[str, Any]:
        """One pass. Returns {candidates, usage, latency, provider} or {error, ...}. codex PRIMARY,
        gemini FALLBACK on any exception/timeout. Never raises (fail-soft — a pass failure yields no
        candidates rather than breaking the turn)."""
        cooldown_left = primary_cooldown_remaining(self._primary_url)
        try:
            if cooldown_left > 0:
                raise _PrimaryCoolingDown(cooldown_left)
            cands, usage, latency = self._call_with_auth_retry(
                self._primary_url, self._primary_ref, self._model, system_prompt, user, assistant,
                primary_claim_headers(profile))
            return {"candidates": cands, "usage": usage, "latency": latency, "provider": "codex-bridge"}
        except Exception as primary_err:
            if isinstance(primary_err, _PrimaryCoolingDown):
                # Known state, not a failure: no request was sent to the primary.
                logger.debug("capture-router: primary (codex-bridge) skipped, %s", primary_err)
            elif isinstance(primary_err, urllib.error.HTTPError) and primary_err.code == 429:
                secs, source = _cooldown_seconds_from_429(primary_err)
                with _primary_cooldown_lock:
                    _primary_cooldown_until[self._primary_url] = max(
                        _primary_cooldown_until.get(self._primary_url, 0.0), time.time() + secs)
                logger.info("capture-router: primary (codex-bridge) 429 (%s); routing captures "
                            "straight to fallback for %.0fs", source, secs)
            else:
                logger.warning("capture-router: primary (codex-bridge) pass failed, trying fallback: %s",
                               primary_err)
            try:
                cands, usage, latency = self._call_with_auth_retry(
                    self._fallback_url, self._fallback_ref, self._fallback_model,
                    system_prompt, user, assistant, fallback_claim_headers(profile))
                return {"candidates": cands, "usage": usage, "latency": latency,
                        "provider": "gemini-bridge", "primary_error": str(primary_err)[:200]}
            except Exception as fallback_err:
                logger.warning("capture-router: fallback (gemini-bridge) pass ALSO failed: %s",
                               fallback_err)
                return {"error": f"primary={primary_err}; fallback={fallback_err}",
                        "candidates": [], "usage": {}, "latency": 0.0, "provider": "none"}


class _PrimaryCoolingDown(Exception):
    """Raised (and caught) inside extract() when the primary's cooldown gate is open."""

    def __init__(self, remaining_s: float):
        super().__init__(f"cooldown gate open for {remaining_s:.0f}s more")


# ---------------------------------------------------------------------------
# The router
# ---------------------------------------------------------------------------

def _load_prompt(name: str) -> str:
    path = os.path.join(_PROMPT_DIR, name)
    with open(path, encoding="utf-8-sig") as fh:
        return fh.read()


def _experience_module():
    try:
        from . import capture_experience
    except ImportError:  # loaded as a top-level module (tests / live_e2e harness)
        import capture_experience  # type: ignore
    return capture_experience


def _experience_enabled(router_cfg: Any) -> bool:
    lane_cfg = router_cfg.get("experience_lane") if isinstance(router_cfg, dict) else None
    return isinstance(lane_cfg, dict) and str(lane_cfg.get("enabled", False)).strip().lower() in (
        "1", "true", "yes", "on")


def build_experience_lane(router_cfg: Dict[str, Any], home: Optional[str] = None) -> Optional[Any]:
    """The experience lane from `mem0_capture_router.experience_lane`, or None when absent/off
    (the default). `home` is the owning profile's HERMES_HOME (default staging dir lives under it;
    None = this context's home). A bad sub-block, or one whose roots overlap the world lane's roots,
    logs and returns None: it must never take the live world/prefs router down with it."""
    if not _experience_enabled(router_cfg):
        return None
    lane_cfg = router_cfg["experience_lane"]
    try:
        ce = _experience_module()
        staging = lane_cfg.get("staging_dir")
        lane = ce.ExperienceLane(
            prompt=_load_prompt(ce.PROMPT_FILE),
            staging_dir=str(staging) if staging is not None else None,
            brain_dir=str(lane_cfg.get("brain_dir", ce.DEFAULT_BRAIN_DIR)),
            staging_mode=bool(lane_cfg.get("staging_mode", True)),
            max_events_per_turn=int(lane_cfg.get("max_events_per_turn", ce.DEFAULT_MAX_EVENTS)),
            home=home,
        )
        clash = lane.overlaps(os.path.expanduser(str(router_cfg.get("staging_dir", _DEFAULT_STAGING_DIR))),
                              os.path.expanduser(require(router_cfg, "mem0_capture_router",
                                                         "brain_inbox_dir")))
        if clash:
            logger.warning("capture-router: experience lane refused (lane off): its roots overlap the "
                           "world lane's %s", clash)
            return None
        return lane
    except Exception as e:
        logger.warning("capture-router: experience lane build failed (lane off): %s", e)
        return None


def experience_lane_for_home(home: Optional[str]) -> Tuple[Optional[Any], bool]:
    """The experience lane of the home that QUEUED a turn, from THAT home's own mem0.json.

    One drain serves every home that shares the queue file, so the drain owner's config must not
    decide another home's lane. Returns (lane-or-None, unresolved). unresolved=True (no home on the
    row, a relative path, a missing dir, an unreadable or non-object mem0.json) means the caller
    skips the lane and counts it (fail closed). A home with no mem0.json, the switch off, or a
    refused block is (None, False). Never raises. Built per routed turn (no cache)."""
    home = str(home or "").strip()
    if not home or not os.path.isabs(home):
        return None, True
    try:
        if not os.path.isdir(home):
            return None, True
        path = os.path.join(home, "mem0.json")
        if not os.path.exists(path):
            return None, False
        with open(path, encoding="utf-8-sig") as fh:
            cfg = json.load(fh)
        if not isinstance(cfg, dict):
            return None, True
    except Exception as e:
        logger.debug("capture-router: experience lane: home unresolved: %s", type(e).__name__)
        return None, True
    router_cfg = cfg.get("mem0_capture_router") or {}
    router_cfg = router_cfg if isinstance(router_cfg, dict) else {}
    return build_experience_lane(router_cfg, home=home), False


class CaptureRouter:
    """Deterministic class router around the two-pass extractor. Pure routing logic + staged writes;
    the extractor is injected so tests never touch the network."""

    def __init__(
        self,
        *,
        extractor: BridgeExtractor,
        brain_inbox_dir: str,
        prefs_prompt: Optional[str] = None,
        world_prompt: Optional[str] = None,
        staging_dir: str = _DEFAULT_STAGING_DIR,
        staging_mode: bool = True,
        confidence_floor: float = 0.0,
        now_fn: Optional[Callable[[], datetime]] = None,
        write_fn: Optional[Callable[[str, str], None]] = None,
    ):
        self._extractor = extractor
        self._prefs_prompt = prefs_prompt if prefs_prompt is not None else _load_prompt(_PREFS_PROMPT_FILE)
        self._world_prompt = world_prompt if world_prompt is not None else _load_prompt(_WORLD_PROMPT_FILE)
        self._staging_dir = os.path.expanduser(staging_dir)
        self._brain_inbox = os.path.expanduser(brain_inbox_dir)
        self._staging_mode = bool(staging_mode)
        self._confidence_floor = float(confidence_floor)
        self._now = now_fn or (lambda: datetime.now(timezone.utc))
        self._write = write_fn or self._default_write
        self.stats = {"turns_routed": 0, "world_staged": 0, "world_deduped": 0,
                      "prefs_seen": 0, "extract_errors": 0, "fallback_passes": 0}

    # -- extraction ---------------------------------------------------------
    def two_pass_extract(self, user: str, assistant: str,
                         profile: Optional[str] = None) -> Dict[str, Any]:
        """Run the prefs pass and the world pass CONCURRENTLY (benchmark wiring note: collapse the
        2x sequential latency). Returns a dict with both pass results."""
        with ThreadPoolExecutor(max_workers=2) as ex:
            f_prefs = ex.submit(self._extractor.extract, self._prefs_prompt, user, assistant, profile)
            f_world = ex.submit(self._extractor.extract, self._world_prompt, user, assistant, profile)
            prefs = f_prefs.result()
            world = f_world.result()
        return {"prefs": prefs, "world": world}

    # -- routing ------------------------------------------------------------
    def _classify(self, cands: List[Dict[str, Any]], allowed: tuple) -> List[Dict[str, Any]]:
        """Deterministic class filter: keep only candidates whose class label is in `allowed` and
        which clear the confidence floor. A candidate with an out-of-domain label is dropped (the
        prefs pass should never emit world classes and vice versa; if it does, it is misrouted noise)."""
        out = []
        for c in cands:
            cls = (c.get("class") or "").strip()
            if cls not in allowed:
                continue
            conf = c.get("confidence")
            if isinstance(conf, (int, float)) and conf < self._confidence_floor:
                continue
            out.append(c)
        return out

    def route_turn(self, user: str, assistant: str, *, turn_id: str, session: str,
                   ts: Optional[str] = None, profile: Optional[str] = None,
                   occurred_at: Optional[float] = None,
                   experience_lane: Optional[Any] = None) -> Dict[str, Any]:
        """Full router pass for ONE turn. Runs the two concurrent extractions, applies the
        deterministic class router + dedup, and STAGES world/event facts. Returns a structured
        result for observability/replay. Never raises (fail-soft).

        occurred_at: the turn's enqueue time (epoch s); read only by the experience lane.
        experience_lane: this turn's lane (the queuing home's, resolved by the drain); None = off,
        route_turn unchanged."""
        result: Dict[str, Any] = {
            "turn_id": turn_id, "session": session, "ts": ts,
            "prefs_facts": [], "world_facts": [], "world_dropped": [],
            "destination": None, "usage": {}, "latency": 0.0,
            "providers": {}, "error": None,
        }
        dest_dir = self._staging_dir if self._staging_mode else self._brain_inbox
        # A prior lease may have staged this turn then died before mark_done.
        # Preserve that durable snapshot rather than re-extracting different facts
        # or writing a second file if the retry crosses midnight.
        existing = sorted({
            path for root in (self._staging_dir, self._brain_inbox)
            for path in Path(root).glob(f"*/{glob.escape(turn_id)}.md")
        })
        if existing:
            result["destination"] = (
                "staging" if str(existing[0]).startswith(str(self._staging_dir) + os.sep)
                else "brain-inbox"
            )
            result["staged_path"] = str(existing[0])
            return result
        exp_pool = exp_future = None
        lane = experience_lane
        if lane is not None:  # lane off => unchanged path
            exp_pool, exp_future = self._start_experience(lane, user, assistant, turn_id=turn_id,
                                                          profile=profile, occurred_at=occurred_at,
                                                          result=result)
        try:
            passes = self.two_pass_extract(user, assistant, profile)
        except Exception as e:  # ThreadPool/executor level failure — should be rare (extract is soft)
            self.stats["extract_errors"] += 1
            result["error"] = f"two_pass_extract failed: {e}"
            return result
        finally:
            if exp_future is not None:
                self._finish_experience(lane, exp_pool, exp_future, user, assistant, turn_id=turn_id,
                                        session=session, occurred_at=occurred_at, result=result)

        prefs_res, world_res = passes["prefs"], passes["world"]
        result["providers"] = {"prefs": prefs_res.get("provider"), "world": world_res.get("provider")}
        for r in (prefs_res, world_res):
            if r.get("provider") == "gemini-bridge":
                self.stats["fallback_passes"] += 1
            if r.get("error"):
                self.stats["extract_errors"] += 1
        # combined tokens + latency (concurrent passes: latency is the MAX, tokens SUM)
        usage: Dict[str, Any] = {}
        for r in (prefs_res, world_res):
            for k, v in (r.get("usage") or {}).items():
                if isinstance(v, (int, float)):
                    usage[k] = usage.get(k, 0) + v
        result["usage"] = usage
        result["latency"] = max(prefs_res.get("latency") or 0.0, world_res.get("latency") or 0.0)

        prefs_cands = self._classify(prefs_res.get("candidates") or [], PREFS_CLASSES)
        world_raw = self._classify(world_res.get("candidates") or [], WORLD_CLASSES)
        # DEDUP world against prefs (the leak fix).
        world_kept, world_dropped = dedup_world_against_prefs(world_raw, prefs_cands)

        # Deterministic secret scrub BEFORE either destination is written: the mem0 post-write
        # scrub never sees these candidates, and the prompt's "no secrets" rule is not a boundary
        # (C3 #1213). A dropped fact is counted, never logged.
        try:
            from . import capture_scrub
        except ImportError:  # loaded as a top-level module (tests / live_e2e harness)
            import capture_scrub  # type: ignore
        scrubbed = [f for f in world_kept if capture_scrub.is_secret(str(f.get("content", "")))]
        world_kept = [f for f in world_kept if f not in scrubbed]
        result["world_scrubbed"] = len(scrubbed)

        self.stats["prefs_seen"] += len(prefs_cands)
        self.stats["world_deduped"] += len(world_dropped)

        result["prefs_facts"] = prefs_cands       # destination: mem0 (written by the unchanged add path)
        result["world_facts"] = world_kept
        result["world_dropped"] = world_dropped

        # Deterministic destination for world/event facts.
        dest_dir = self._staging_dir if self._staging_mode else self._brain_inbox
        result["destination"] = "staging" if self._staging_mode else "brain-inbox"
        if world_kept:
            path = self._stage_world_facts(world_kept, dest_dir, turn_id=turn_id,
                                           session=session, ts=ts)
            result["staged_path"] = path
            self.stats["world_staged"] += len(world_kept)

        self.stats["turns_routed"] += 1
        return result

    # -- experience lane (capture_experience.py) -----------------------------
    def _start_experience(self, lane, user: str, assistant: str, *, turn_id: str,
                          profile: Optional[str], occurred_at: Optional[float],
                          result: Dict[str, Any]):
        """Submit the experience pass so it runs CONCURRENTLY with the two existing passes.
        Returns (pool, future); (None, None) when the turn is already staged, the lane's roots
        overlap this router's world roots, or the prefilter finds no identifier. Never raises."""
        try:
            ce = _experience_module()
            clash = lane.overlaps(self._staging_dir, self._brain_inbox)
            if clash:
                result["experience"] = {"events": [], "skipped": "dir_collision"}
                return None, None
            done = lane.already_staged(turn_id)
            if done:
                result["experience"] = {"staged_path": done, "skipped": "already_staged"}
                return None, None
            if not ce.has_identifier(f"{user}\n{assistant}"):
                result["experience"] = {"events": [], "skipped": "no_identifier"}
                return None, None
            date = ce.occurred_iso(occurred_at, self._now())[:10]
            pool = ThreadPoolExecutor(max_workers=1)
            fut = pool.submit(self._extractor.extract, lane.system_prompt(date), user, assistant,
                              profile)
            return pool, fut
        except Exception as e:
            result["experience"] = {"events": [], "error": f"start failed: {e}"}
            return None, None

    def _finish_experience(self, lane, pool, fut, user: str, assistant: str, *, turn_id: str,
                           session: str, occurred_at: Optional[float],
                           result: Dict[str, Any]) -> None:
        """Collect the experience pass, ground it (id guard, scrub, cap) and stage it. Never raises."""
        try:
            res = fut.result()
            ce = _experience_module()
            try:
                from . import capture_scrub
            except ImportError:
                import capture_scrub  # type: ignore
            g = ce.ground_events(res.get("candidates") or [], f"{user}\n{assistant}",
                                 max_events=lane.max_events, is_secret=capture_scrub.is_secret)
            out = {"events": g["kept"], "dropped_no_id": g["dropped_no_id"],
                   "dropped_secret": g["dropped_secret"], "dropped_cap": g["dropped_cap"],
                   "ids_dropped": g["ids_dropped"], "usage": res.get("usage") or {},
                   "provider": res.get("provider"), "error": res.get("error"),
                   "destination": "staging" if lane.staging_mode else "brain"}
            if g["kept"]:
                now = self._now()
                content = ce.render_markdown(g["kept"], turn_id=turn_id, session=session,
                                             occurred_at=ce.occurred_iso(occurred_at, now),
                                             staged_at=now.isoformat())
                path = lane.path_for(now.strftime("%Y-%m-%d"), turn_id)
                self._write(path, content)
                out["staged_path"] = path
            result["experience"] = out
        except Exception as e:
            result["experience"] = {"events": [], "error": f"experience lane failed: {e}"}
            logger.warning("capture-router: experience lane failed for turn %s: %s", turn_id, e)
        finally:
            pool.shutdown(wait=False)

    # -- staged write -------------------------------------------------------
    @staticmethod
    def _default_write(path: str, content: str) -> None:
        # Publish atomically: route_turn treats an existing <turn_id>.md as a completed stage,
        # so a crash mid-write must never leave a truncated file at the final path. The temp
        # name does not end in .md, so neither that lookup nor an inbox sweep can pick it up.
        # Every write gets its own random O_EXCL temp file: two same-process writers staging the
        # same path must not share (and truncate/rename) one PID-derived temp name. Created with
        # 0o666 so the kernel applies the process umask, exactly as a plain open() would; never
        # fchmod to a fixed mode, which would widen files under a restrictive umask (e.g. 077).
        dirname = os.path.dirname(path)
        os.makedirs(dirname, exist_ok=True)
        while True:
            tmp = os.path.join(dirname, f"{os.path.basename(path)}.{os.urandom(8).hex()}.tmp")
            try:
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
                break
            except FileExistsError:
                continue
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(content)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _stage_world_facts(self, facts: List[Dict[str, Any]], dest_dir: str, *,
                           turn_id: str, session: str, ts: Optional[str]) -> str:
        """Write world/event facts for one turn as a single markdown file with YAML frontmatter.
        Path: <dest_dir>/<date>/<turn_id>.md. The frontmatter carries class/session/ts/source_turn
        so the nightly gbrain sync (once staging_mode is flipped off) can ingest with provenance."""
        now = self._now()
        date = now.strftime("%Y-%m-%d")
        # the dominant class in the file (for the frontmatter `class`); per-fact class is inline.
        classes = [f.get("class", "") for f in facts]
        top_class = max(set(classes), key=classes.count) if classes else "world_entity"
        fm_ts = ts or now.isoformat()
        lines = [
            "---",
            f"class: {top_class}",
            f"session: {session}",
            f"ts: {fm_ts}",
            f"source_turn: {turn_id}",
            f"routed_by: capture-router-armb",
            f"staged_at: {now.isoformat()}",
            "---",
            "",
            f"# Captured world knowledge — turn {turn_id}",
            "",
        ]
        for f in facts:
            conf = f.get("confidence")
            conf_str = f" _(confidence: {conf})_" if conf is not None else ""
            lines.append(f"- **[{f.get('class','')}]** {f.get('content','')}{conf_str}")
        content = "\n".join(lines) + "\n"
        path = os.path.join(dest_dir, date, f"{turn_id}.md")
        self._write(path, content)
        return path


def router_config_error(cfg: Any) -> Optional[MissingConfigKey]:
    """The MissingConfigKey for the first unset required key of an ENABLED `mem0_capture_router`
    block, or None (block off/absent, or complete). The provider checks this before it queues a
    turn: a profile whose router is enabled but unconfigured queues nothing, so a shared drain
    whose own router is healthy never routes that profile's turns by its own config."""
    router_cfg = cfg.get("mem0_capture_router") if isinstance(cfg, dict) else None
    if not isinstance(router_cfg, dict) or not router_cfg.get("enabled"):
        return None
    for key in REQUIRED["mem0_capture_router"]:
        try:
            require(router_cfg, "mem0_capture_router", key)
        except MissingConfigKey as e:
            return e
    return None


def build_router_from_config(cfg: Dict[str, Any]) -> Optional[CaptureRouter]:
    """Construct a CaptureRouter from the `mem0_capture_router` sub-block of mem0.json, or None if
    the flag is absent/off. Degrade-safe: any construction error -> None (router disabled, drain
    worker keeps its unchanged behavior)."""
    router_cfg = cfg.get("mem0_capture_router") or {}
    if not isinstance(router_cfg, dict) or not router_cfg.get("enabled"):
        return None
    try:
        def req(key: str) -> str:
            return require(router_cfg, "mem0_capture_router", key)

        extractor = BridgeExtractor(
            primary_url=req("primary_url"),
            fallback_url=req("fallback_url"),
            primary_secret_ref=req("primary_secret_ref"),
            fallback_secret_ref=req("fallback_secret_ref"),
            model=str(router_cfg.get("model", "astra")),
            fallback_model=router_cfg.get("fallback_model") or None,
            timeout_s=float(router_cfg.get("timeout_s", 180.0)),
        )
        return CaptureRouter(
            extractor=extractor,
            staging_dir=str(router_cfg.get("staging_dir", _DEFAULT_STAGING_DIR)),
            brain_inbox_dir=req("brain_inbox_dir"),
            staging_mode=bool(router_cfg.get("staging_mode", True)),
            confidence_floor=float(router_cfg.get("confidence_floor", 0.0)),
            # No experience lane here: the drain serves every profile on the queue and resolves
            # each row's lane from the queuing home's own config (experience_lane_for_home).
        )
    except MissingConfigKey as e:
        logger.error("capture-router disabled: %s", e)
        return None
    except Exception as e:
        logger.warning("capture-router: build failed (router disabled): %s", e)
        return None
