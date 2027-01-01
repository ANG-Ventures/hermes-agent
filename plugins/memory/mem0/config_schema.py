"""One schema for every mem0.json the plugin reads, plus a lint that validates the live files.

Why: 13 clients on 2 hosts each carry their own mem0.json, and the plugin reads it with
``dict.get`` everywhere, so a typo'd key, a wrong type, or a ``pin_user_id: true`` with no
resolvable ``user_id`` (the provider then refuses to initialize) only shows up at runtime, on one
host. ``validate()`` is the single definition; ``main()`` scans a fleet home and its profiles.

    python3 -m plugins.memory.mem0.config_schema [--home ~/.hermes ...] [--json]

Exit 0 = no errors (warnings allowed), 1 = at least one error, 2 = usage. The lint prints key
NAMES and types only, never a value (mem0.json holds the admin key).
This file is also run standalone on hosts whose agent tree predates it:
    ssh host 'python3 - --home ~/.hermes' < plugins/memory/mem0/config_schema.py
so it imports nothing outside the standard library.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import sys
from typing import Any, Dict, List, Optional, Tuple

_NUM = (int, float)
_STR = (str,)
_BOOL = (bool,)
_DICT = (dict,)

# key -> accepted JSON types. Booleans that the plugin reads through ``_truthy`` also accept the
# string forms ("true"/"false") it understands.
KEYS: Dict[str, Tuple[type, ...]] = {
    # connection
    "host": _STR,
    "admin_api_key": _STR,
    "api_key": _STR,
    "ca_bundle": _STR,
    "mode": _STR,
    # store switch (README "Backends"); absent = mem0
    "backend": _STR,
    "recall_backend": _STR,  # absent = the same as backend
    "hindsight_host": _STR,
    "hindsight_api_key": _STR,
    "hindsight_bank": _STR,  # absent = the user_id
    "hindsight_key_refresh": _BOOL + _STR,  # on a 401, read hindsight_api_key here again and retry once; absent = off
    "hindsight_atomic_delete": _BOOL,  # keyed single-memory tools; absent = off
    "hindsight_update": _BOOL,  # memory_update, with hindsight_atomic_delete; absent = off
    "hindsight_direct_delete_cap": _BOOL,  # no force override without preview; absent = off
    "hindsight_curate": _BOOL,  # forget/delete of one fact of a captured turn; absent = off
    # identity
    "user_id": _STR,
    "agent_id": _STR,
    "pin_user_id": _BOOL + _STR,
    # recall
    "rerank": _STR + _BOOL,
    "rerank_deadline_ms": _NUM,
    "keyword_search": _BOOL,
    "prefetch_join_timeout_s": _NUM,
    "prefetch_on_current_turn": _BOOL + _STR,  # default false: absent = previous-message lookup
    "prefetch_wait_s": _NUM,
    "prefetch_grace_ms": _NUM,  # default 0 = off: a turn that would get no memory waits this much longer
    "prefetch_late_join": _BOOL + _STR,  # default false; true = a late full answer joins the turn at its next tool result
    "prefetch_query_chars": _NUM,  # default 0: the whole message (up to 4,000 characters) is sent
    "temporal_search": _BOOL + _STR,
    "temporal_tz": _STR,
    "temporal_overfetch": _NUM,
    "owner_rule_label": _BOOL + _STR,  # default true; false = uncited owner rules are recalled without a label
    "show_learned_date": _BOOL + _STR,  # default false; README "When a fact was learned"
    "show_source_message": _BOOL + _STR,  # default false; README "Which message a fact came from"
    "retrieval_kill": _DICT,
    "hindsight_kill": _DICT,
    "prefetch_relevance_floor": _DICT,
    "prefetch_rerank_gate": _DICT,
    "prefetch_rerank_gap": _DICT,
    "auto_recall": _BOOL + _STR,  # default true; false = no per-turn lookup, the tools only
    # capture / writes
    "read_only": _BOOL + _STR,  # default false; true = recall only, no save of any kind
    "capture": _STR,
    "capture_provenance": _BOOL + _STR,
    "attribute_turns": _BOOL + _STR,  # default false; README "Whose words a captured turn holds"
    "dedup_candidate_k": _NUM,
    "dedup_cosine_threshold": _NUM,  # default 0.95; README "What a background review may save"
    "dedup_embed_model": _STR,
    "supersedes_retires": _BOOL + _STR,  # default false; backend hindsight only
    "review_keep_new_specifics": _BOOL + _STR,  # default false; background review only
    "review_refuse_dated_status": _BOOL + _STR,  # default false; background review only
    "openai_api_key": _STR,
    "mem0_capture_router": _DICT,
    "capture_retention": _DICT,
    "capture_drain_workers": (int,),  # 1 to 8, backend hindsight only; absent = 1
    # document leg
    "mem0_gbrain": _DICT,
    "mem0_history_hint": _DICT,
    "gbrain": _DICT,
    # destructive tools
    "destructive_tools_enabled": _BOOL + _STR,
    "max_bulk": _NUM,
    "max_bulk_hard_force": _NUM,
    "max_bulk_forget": _NUM,
    "max_bulk_forget_force": _NUM,
    "max_delete_per_hour": _NUM,
    "max_forget_per_hour": _NUM,
    "unscoped_ratio": _NUM,
    "absolute_mass_floor": _NUM,
    "token_ttl_seconds": _NUM,
    # read by fleet scripts, not the plugin (mem0_retrieval_canary, mem0_store_target)
    "graph": _DICT,
    "store_ssh_user": _STR,
}

# Sub-blocks: key -> accepted types. Unknown sub-keys are warnings.
BLOCKS: Dict[str, Dict[str, Tuple[type, ...]]] = {
    "retrieval_kill": {"rerank": _BOOL + _STR},
    "hindsight_kill": {"rerank": _BOOL + _STR, "keyword": _BOOL + _STR},
    "prefetch_relevance_floor": {"enabled": _BOOL + _STR, "min_content_tokens": _NUM},
    "prefetch_rerank_gate": {"enabled": _BOOL + _STR, "min_rerank": _NUM, "min_rerank_specific": _NUM,
                             "specific_min_content_tokens": _NUM},
    "prefetch_rerank_gap": {"enabled": _BOOL + _STR, "max_gap": _NUM},
    "mem0_capture_router": {"enabled": _BOOL + _STR, "staging_mode": _BOOL, "model": _STR,
                            "fallback_model": _STR, "primary_url": _STR, "fallback_url": _STR,
                            "primary_secret_ref": _STR, "fallback_secret_ref": _STR,
                            "timeout_s": _NUM, "staging_dir": _STR, "brain_inbox_dir": _STR,
                            "confidence_floor": _NUM, "experience_lane": _DICT},
    "capture_retention": {"enabled": _BOOL + _STR, "keep_days": _NUM, "max_rows_per_run": _NUM},
    "mem0_gbrain": {"enabled": _BOOL + _STR, "prefetch_enabled": _BOOL + _STR,
                    "search_enabled": _BOOL + _STR, "url": _STR, "creds_path": _STR,
                    "total_deadline_s": _NUM, "mem0_budget_s": _NUM, "min_score": _NUM,
                    "prefetch_limit": _NUM, "search_limit": _NUM, "intent_min_tokens": _NUM, "text_chars": _NUM,
                    "private_slug_prefixes": _DICT},
    "mem0_history_hint": {"enabled": _BOOL + _STR, "max_terms": _NUM},
    "graph": {"ssh_host": _STR, "container": _STR},
}
BLOCKS["gbrain"] = BLOCKS["mem0_gbrain"]

# Sub-keys an ENABLED block must set. They name a host's own endpoints, paths and secret refs, so
# the plugin ships no default for them (a default would point a clone at another fleet's relay,
# brain or vault). A missing one is a MissingConfigKey where the feature is used; the feature then
# stays off, exactly as when its block is disabled.
REQUIRED: Dict[str, Tuple[str, ...]] = {
    "mem0_capture_router": ("primary_url", "fallback_url", "primary_secret_ref",
                            "fallback_secret_ref", "brain_inbox_dir"),
    "mem0_gbrain": ("url", "creds_path"),
}
REQUIRED["gbrain"] = REQUIRED["mem0_gbrain"]


class MissingConfigKey(ValueError):
    """A required mem0.json sub-key is not set. ``key`` is the dotted name (``block.sub``)."""

    def __init__(self, block: str, key: str):
        self.key = f"{block}.{key}"
        super().__init__(f"mem0.json: {self.key} is not set (required when {block} is enabled; "
                         f"it has no default)")


def require(block_cfg: Any, block: str, key: str) -> str:
    """The value of a REQUIRED sub-key, or raise MissingConfigKey naming it. None/blank = unset."""
    v = block_cfg.get(key) if isinstance(block_cfg, dict) else None
    if v is None or not str(v).strip():
        raise MissingConfigKey(block, key)
    return str(v)

def gbrain_block(cfg: Any) -> Tuple[str, Any]:
    """(name, block) of the gbrain block the plugin reads: `mem0_gbrain`, else `gbrain`. The one
    selection rule for the lint and the provider. A top-level None or "" counts as absent, because
    the provider's loader drops those values before it picks. Neither set -> ("mem0_gbrain", None)."""
    if isinstance(cfg, dict):
        for name in ("mem0_gbrain", "gbrain"):
            v = cfg.get(name)
            if v is not None and v != "":
                return name, v
    return "mem0_gbrain", None


def private_slug_prefixes(block_cfg: Any) -> Dict[str, List[str]]:
    """`private_slug_prefixes` of a gbrain block as {prefix: [chat or thread ids]}; absent -> {}.
    ValueError when it is set to anything else (null included): a privacy filter that cannot be read
    must never pass for "no filter"."""
    if not isinstance(block_cfg, dict) or "private_slug_prefixes" not in block_cfg:
        return {}
    raw = block_cfg["private_slug_prefixes"]
    if not isinstance(raw, dict) or not all(
            k.strip() and isinstance(ids, list) and all(_type_ok(i, (str, int)) for i in ids)
            for k, ids in raw.items()):
        raise ValueError("private_slug_prefixes must be an object of slug prefix -> list of chat or thread ids")
    return {k: [str(i) for i in ids] for k, ids in raw.items()}


def _private_prefix_errors(block: str, block_cfg: Any) -> List[Tuple[str, str, str]]:
    try:
        private_slug_prefixes(block_cfg)
    except ValueError as e:
        return [("error", f"{block}.private_slug_prefixes", str(e))]
    return []


RETIRED = {"mem0_qmd", "qmd", "qmd_total_deadline_s"}
CAPTURE_VALUES = {"auto", "on", "true", "1", "off", "manual", "false", "0"}
RERANK_VALUES = {"off", "builtin"}
BACKEND_VALUES = {"mem0", "hindsight"}


def _truthy(v: Any) -> bool:
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def reject_constant(value: str):
    raise ValueError("nonstandard JSON constant")


def route_problem(key: str, value: Any) -> str:
    """Check explicit values before the loader drops empty settings."""
    if key == "backend" and (not isinstance(value, str) or value.strip().lower() not in BACKEND_VALUES):
        return "backend is not mem0 or hindsight"
    if key in ("hindsight_atomic_delete", "hindsight_curate", "hindsight_update", "hindsight_direct_delete_cap") and type(value) is not bool:
        return f"{key} is not true or false"
    return ""


def _tname(t: Tuple[type, ...]) -> str:
    return "|".join(sorted({x.__name__ for x in t}))


def _type_ok(v: Any, types: Tuple[type, ...]) -> bool:
    if isinstance(v, bool) and bool not in types:
        return False  # True is an int in Python; a bool where a number belongs is drift
    return isinstance(v, types)


def validate(cfg: Any, *, env_keys: Optional[set] = None) -> List[Tuple[str, str, str]]:
    """Return [(level, key, message)] with level in {"error", "warn"}. Never includes a value.

    env_keys: the MEM0_* names set in the profile's .env (names only). Used to decide whether a
    setting the file omits is supplied by the environment (user_id, admin key)."""
    env_keys = env_keys or set()
    out: List[Tuple[str, str, str]] = []
    if not isinstance(cfg, dict):
        return [("error", "", "mem0.json is not a JSON object")]
    for k, v in cfg.items():
        if problem := route_problem(k, v):
            out.append(("error", k, problem))
            continue
        if k in RETIRED:
            out.append(("warn", k, "retired key (qmd leg removed); delete it"))
            continue
        if k not in KEYS:
            out.append(("warn", k, "unknown key: the plugin never reads it (typo?)"))
            continue
        if v is None or v == "":
            continue  # the loader drops empty values, so they mean "use the env/default"
        if not _type_ok(v, KEYS[k]):
            out.append(("error", k, f"wrong type {type(v).__name__}, want {_tname(KEYS[k])}"))
            continue
        if k in BLOCKS:
            for sk, sv in v.items():
                if sk not in BLOCKS[k]:
                    out.append(("warn", f"{k}.{sk}", "unknown sub-key: never read"))
                elif sv is not None and not _type_ok(sv, BLOCKS[k][sk]):
                    out.append(("error", f"{k}.{sk}",
                                f"wrong type {type(sv).__name__}, want {_tname(BLOCKS[k][sk])}"))
    # Only the gbrain block the provider reads (gbrain_block) is checked, under its own name.
    for block, b in (("mem0_capture_router", cfg.get("mem0_capture_router")), gbrain_block(cfg)):
        # the plugin's own enable tests: the router checks plain truthiness, gbrain _truthy
        on = isinstance(b, dict) and (bool(b.get("enabled")) if block == "mem0_capture_router"
                                      else _truthy(b.get("enabled", False)))
        for sk in REQUIRED[block] if on else ():
            try:
                require(b, block, sk)
            except MissingConfigKey as e:
                out.append(("error", e.key, "required when the block is enabled: no default"))
        out.extend(_private_prefix_errors(block, b))
    # The same verdicts as _resolve_backend (this file imports nothing outside the stdlib).
    backend = str(cfg.get("backend") or "mem0").strip().lower()
    recall = str(cfg.get("recall_backend") or backend).strip().lower()
    hs_host = str(cfg.get("hindsight_host") or "").strip()
    bad = [(k, v) for k, v in (("backend", backend), ("recall_backend", recall)) if v not in BACKEND_VALUES]
    for key, _ in bad:
        if key == "backend":  # already reported by route_problem
            continue
        out.append(("error", key, f"want one of {sorted(BACKEND_VALUES)}: the provider stays on mem0"))
    if not bad and backend == "hindsight" and recall == "mem0":
        out.append(("error", "recall_backend", "mem0 would never see what backend hindsight writes: "
                                               "the provider stays on mem0"))
    elif not bad and recall == "hindsight" and not hs_host.startswith(("http://", "https://")):
        out.append(("error", "hindsight_host", "must be an http:// or https:// URL: the provider stays on mem0"))
    if cfg.get("hindsight_bank") and not _truthy(cfg.get("pin_user_id", False)):
        out.append(("error", "hindsight_bank", "ignored without pin_user_id: the bank is each sender's user_id"))
    host = str(cfg.get("host") or "").strip()
    if backend == "hindsight":
        pass  # mem0 is not contacted: its connection keys may be absent
    elif host:
        if not host.startswith(("http://", "https://")):
            out.append(("error", "host", "must start with http:// or https://"))
        if not (str(cfg.get("admin_api_key") or "").strip() or "MEM0_ADMIN_API_KEY" in env_keys):
            out.append(("error", "admin_api_key",
                        "self-hosted host set but no admin_api_key (file or MEM0_ADMIN_API_KEY): "
                        "the provider reports itself unavailable"))
        if host.startswith("https://") and not str(cfg.get("ca_bundle") or "").strip() \
                and "MEM0_CA_BUNDLE" not in env_keys:
            out.append(("warn", "ca_bundle", "https host with no ca_bundle: a private-CA endpoint "
                                             "fails TLS verification"))
    elif not (str(cfg.get("api_key") or "").strip() or "MEM0_API_KEY" in env_keys
              or "MEM0_HOST" in env_keys):
        out.append(("error", "host", "neither a self-hosted host nor a cloud api_key is configured"))
    if _truthy(cfg.get("pin_user_id", False)) and not str(cfg.get("user_id") or "").strip() \
            and "MEM0_USER_ID" not in env_keys:
        out.append(("error", "user_id", "pin_user_id is true but no user_id (file or MEM0_USER_ID): "
                                        "the provider refuses to initialize"))
    cap = cfg.get("capture")
    if isinstance(cap, str) and cap.strip() and cap.strip().lower() not in CAPTURE_VALUES:
        out.append(("error", "capture", f"unknown capture mode, want one of {sorted(CAPTURE_VALUES)}"))
    rr = cfg.get("rerank")
    if isinstance(rr, str) and rr.strip() and rr.strip().lower() not in RERANK_VALUES:
        out.append(("warn", "rerank", "not 'builtin' or 'off': the plugin treats it as off"))
    return out


def _env_keys(env_path: str) -> set:
    keys = set()
    try:
        with open(env_path, encoding="utf-8-sig") as f:
            for line in f:
                line = line.strip()
                if line.startswith("export "):
                    line = line[7:]
                k, sep, v = line.partition("=")
                if sep and k.strip().startswith("MEM0_") and v.strip():
                    keys.add(k.strip())
    except OSError:
        pass
    return keys


def scan_home(home: str) -> List[Dict[str, Any]]:
    home = os.path.expanduser(home)
    results = []
    for path in [os.path.join(home, "mem0.json")] + sorted(
            glob.glob(os.path.join(home, "profiles", "*", "mem0.json"))):
        if not os.path.exists(path):
            continue
        try:
            with open(path, encoding="utf-8-sig") as f:
                cfg = json.load(f, parse_constant=reject_constant)
            findings = validate(cfg, env_keys=_env_keys(os.path.join(os.path.dirname(path), ".env")))
        except (OSError, ValueError) as e:
            findings = [("error", "", f"unreadable: {type(e).__name__}")]
        results.append({"file": path, "findings": findings})
    return results


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m plugins.memory.mem0.config_schema")
    ap.add_argument("--home", action="append", help="fleet home to scan (repeatable; default ~/.hermes)")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    results = []
    for h in args.home or ["~/.hermes"]:
        results += scan_home(h)
    errors = sum(1 for r in results for f in r["findings"] if f[0] == "error")
    if args.json:
        print(json.dumps({"files": len(results), "errors": errors, "results": results}))
    else:
        for r in results:
            for level, key, msg in r["findings"]:
                print(f"{level.upper():5} {r['file']} {key}: {msg}")
        print(f"mem0.json schema: files={len(results)} errors={errors} "
              f"warnings={sum(1 for r in results for f in r['findings'] if f[0] == 'warn')}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
