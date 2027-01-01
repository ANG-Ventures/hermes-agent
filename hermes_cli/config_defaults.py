"""Default configuration data for Hermes Agent: DEFAULT_CONFIG and OPTIONAL_ENV_VARS.

Pure-data leaf module — must not import from hermes_cli.config. Comments are the user-facing
docs of config.yaml.
"""

from typing import Any
from hermes_cli.config_defaults_auxiliary import _aux
from hermes_cli.config_defaults_operator import BOOMERANG_DEFAULTS, OPERATOR_DEFAULTS
from hermes_cli.config_defaults_voice import VOICE_DEFAULTS
from hermes_cli.config_schema import (
    AttachmentsSection,
    DatabaseSection,
    FallbackSection,
    RuntimeSection,
    SessionSection,
)

#: Image every container terminal backend (docker/modal/daytona, the singularity plugin) uses unless the
#: user pins one. LEGACY_SANDBOX_IMAGES are the plain defaults that preceded the desktop stack
#: (the 3.14 pin shipped between the two without a migration); a saved config still holding one
#: is the template copied, and the config migration unsets it, never a user's own pin.
DEFAULT_SANDBOX_IMAGE = "nousresearch/hermes-sandbox:desktop"
LEGACY_SANDBOX_IMAGES = ("nikolaik/python-nodejs:python3.11-nodejs20", "nikolaik/python-nodejs:python3.14-nodejs22")
LEGACY_SANDBOX_IMAGE = LEGACY_SANDBOX_IMAGES[0]
# Vercel Sandbox managed image (Vercel deprecated its `runtime` presets in Aug 2026).
DEFAULT_VERCEL_IMAGE = "vercel/sandbox/universal:latest"
LEGACY_VERCEL_RUNTIME = "node24"  # the seeded pre-49 default, never a user choice

DEFAULT_CONFIG: dict[str, Any] = {
    "model": "",
    "providers": {},
    "fallback_providers": [],
    # min_switch_reset_seconds: opt-in (0 = off). When a rate-limited primary declares a reset
    # sooner than this many seconds, stay on it (the retry backoff rides out the window) instead
    # of switching the turn to a fallback model.
    # no_first_byte_budget_seconds: per-turn wall budget across the fallback chain while no byte
    # has arrived. Once spent, the attempt is cut and the walker skips the remaining lanes on the
    # stalled model for the first lane on another model (t_452c6ead). 600 s sits above every
    # lane's healthy p99, so it ends dead air, not slow turns (Apollo ruling 2026-10-11). 0 = off.
    # still_waiting_notice_seconds: post "still waiting, N lanes tried; ahead: ..." to the chat
    # this often during that wait. 0 = off. context_rejection_fallback: see FallbackSection.
    "fallback": FallbackSection.defaults(),
    "credential_pool_strategies": {},
    "toolsets": ["hermes-cli"],
    # journal_mode: SQLite journal mode for every Hermes DB. "wal" default; use "delete" on
    # weak-fsync/shared filesystems where WAL is not crash-safe (macOS virtiofs, NFS, SMB).
    "database": DatabaseSection.defaults(),
    # Server-process fd soft limit, glibc arena cap and emergency disk reserve; 0/false/null = off.
    # The fork's malloc_arena_max default (0, upstream 4) is set in config_schema.RuntimeSection (R6).
    "runtime": RuntimeSection.defaults(),
    # Global active chat session cap across CLI, TUI/dashboard, and messaging. None/0 = unbounded.
    "max_concurrent_sessions": None,
    # Soft LRU cap on in-memory TUI/desktop/dashboard sessions. Above it the gateway evicts the
    # least-recently-active DETACHED sessions (no live client); reopening re-resumes from disk.
    # 0/null disables.
    "max_live_sessions": 16,
    "session": SessionSection.defaults(),
    # Where the TUI/desktop gateway stages session file attachments (uploads, pasted
    # text). "hermes-home" (default) keeps <profile home>/attachments — the dir
    # container backends bind-mount, so @file: refs resolve in the sandbox (#76577).
    # "workspace" opts into <session workspace>/.hermes/attachments: staging lands
    # inside the allowed ref root, so the same profile's agent can always read its
    # own attachments back (#110662). Read per profile from that profile's config;
    # a remote (ssh) workspace keeps the profile home dir either way.
    "attachments": AttachmentsSection.defaults(),
    "agent": {
        # Turn cap. null = unlimited (default; caps caused silent mid-task truncation). Positive int
        # caps; "none"/"unlimited"/"inf"/0/-1 also mean unlimited (resolve_turn_limit).
        # Bridge admission classification is opt-in per profile. With this off,
        # bpr/bpx-N requests keep their previous header bytes.
        "bridge_background_lane": False,
        # Failed-turn notice rows ("Your request was not processed...") are replayed to providers
        # as a bracketed Hermes marker, never as the model's own reply, and a healthy turn whose
        # whole final text is such a notice closes as a failed turn instead of being delivered
        # (t_f9acc071). false = both as before. Stored transcript and UI are unchanged either way.
        "withhold_failed_turn_notices": True,
        "max_turns": None,
        # Optional one-time model-visible checkpoint warning before a finite turn cap is exhausted.
        # null = off; set a ratio strictly between 0 and 1 (for example, 0.75).
        "budget_warning_ratio": None,
        # Wall-clock budget (seconds) per run. null = off. When set: one-time wrap-up notice at 80%
        # elapsed; implicit provider stale timeouts capped to remaining budget. CLI equivalent:
        # `hermes chat --run-budget N`.
        "run_budget_seconds": None,
        # Gateway inactivity timeout (seconds). Only fires when the agent is completely idle — not
        # while calling tools or receiving API responses. 0 = unlimited.
        # POSIX-sh files sourced ONCE at agent-process start (gateway, kanban
        # worker, CLI); their exports land in the process env, so every child
        # it spawns (in-process gh/git, workers, execute_code) inherits them.
        # terminal.shell_init_files only reaches terminal shells. Fleet use:
        # ["~/.hermes/fleet/gh-lane-env.sh"] puts process-spawned gh on the
        # profile's GitHub lane. Fail-open; [] = off.
        "process_env_files": [],
        "gateway_timeout": 1800,
        # Max seconds an alias routing key waits for the active turn holding the same session lease;
        # on expiry the message is rejected with a resend notice. Keep short: Telegram dispatches
        # sequentially, so a waiter delays unrelated topics. Non-positive -> 5s.
        "gateway_turn_lease_timeout": 5,
        # Per-session AIAgent cache in the gateway. Each entry keeps a warm prompt prefix AND the
        # full transcript: too small re-pays uncached prompts, too large fills the heap.
        # Maximum time a message waits behind a STALE turn-lease holder — a
        # turn whose run generation was already invalidated by /stop or /new
        # but whose thread is still draining a tool call. That holder can
        # never produce user-visible output, so the full
        # gateway_turn_lease_timeout above would strand the next message in
        # silence (measured 2026-09-20: 16 minutes). On expiry the same
        # resend-notice rejection path applies. Non-positive values fall back
        # to 90 seconds.
        "gateway_stale_lease_wait": 90,
        "agent_cache": {
            "max_size": 128,  # LRU entry cap
            "idle_ttl_secs": 3600,  # evict idle agents; unset: at compression.idle_compact_after_seconds, if on
            # Anonymous-RSS budget (MB) above which LRU transcripts are shed (reloaded from disk
            # next turn). "auto" = derive from cgroup memory limit (or total RAM); number =
            # explicit; 0/off = disable the pass.
            "memory_high_mb": "auto",
            # Max sessions shed per pass (teardown bursts can't stall the gateway) and the number of
            # most-recently-used sessions the pass never touches.
            "max_evictions_per_pass": 16,
            "protect_recent": 8,
        },
        # Force-interrupt budget (seconds) once gateway stop()/drain has begun (SIGTERM, and the final phase of
        # in-band restart). 0 = interrupt immediately. Keep under systemd TimeoutStopSec or risk SIGKILL
        # mid-cleanup; for /restart prefer restart_after_turn_timeout so turns finish BEFORE stop().
        "restart_drain_timeout": 180,  # fork parity 2026-08-07: fork value (upstream 0)
        # Floor under the stop()/drain wait (seconds) for cron jobs and api_server runs. Interrupted chat turns
        # resume; an interrupted cron run is a permanent failure and a /v1 run fails its waiting caller, so neither
        # may inherit restart_drain_timeout's 0 (#82161, #132989). Clamped to the shutdown-watchdog leash. 0 = opt out.
        "cron_drain_timeout": 30,
        # With busy_drain_turns or more turns running as it begins, the whole drain (cron and api_server too) ends
        # after busy_drain_timeout seconds: few of them finish, and the teardown needs the time. 0 turns = off.
        "busy_drain_turns": 12, "busy_drain_timeout": 12,
        # In-band restart (/restart, SIGUSR1, `hermes update`) is "restart when idle": the gateway
        # keeps serving (new turns, notices, delegation completions) and restarts at the first moment
        # no work is in flight. Live work is never interrupted on a timer: each time this many seconds
        # pass with work still running, a WARNING names every unit and the wait continues. Only a
        # forced restart (`pause-for-update` with force) or SIGTERM stops live work.
        "restart_after_turn_timeout": 1800,
        # Max seconds a submitted prompt waits for the deferred agent build (MCP discovery, model
        # metadata, skills scan) before failing visibly. The prompt is delivered as soon as the
        # build completes (progress notice past 30s), so this only fires on a hung build. Raise for
        # many slow/unreachable MCP servers.
        # See #63078.
        "build_wait_timeout": 600,
        # Hermes-level retries for API errors (connection drops, timeouts, 5xx) around the whole call; the
        # SDK also retries (max_retries=2). Set 1 for fast failover to fallbacks; raise for longer hiccups.
        "api_max_retries": 3,
        "codex_request_compression": True,  # zstd to official Codex; a bare-400 frame resends as JSON
        # Once api_max_retries AND the fallback chain are spent on a transient outage (5xx, 529, timeouts)
        # with nothing delivered yet, retry this many more cycles (15/30/60/60/60s, Retry-After up to 120s)
        # with a visible countdown; Esc stops it, auth/format/billing/policy never enter. 0 disables.
        "auto_recovery_cycles": 5,
        # This machine can't reach the provider: wait this long, then continue. 0 = off (fork; upstream: 360).
        # Off because the fleet's lanes are local relays: a dead relay port would hold the turn for hours.
        "offline_wait_minutes": 0,
        # Seconds the Codex/Responses stream may keep reading after its terminal frame so the relay
        # finalizer can run. Relays that never close the SSE socket after response.completed would
        # otherwise wedge the turn until the idle watchdog discards the already-billed response
        # (#103864). 0 skips the drain. Well-behaved endpoints close immediately and never wait this long.
        "stream_drain_timeout": 2.0,
        # Empty-response retry guard. Empty retries re-send the full input at full price; this stops
        # re-billing deterministic empties (unsignaled refusals, zero output tokens) while failing
        # open on ambiguous evidence (missing usage, any tokens, model/provider change).
        "empty_response_guard": {
            "enabled": True,  # False = legacy fixed 3 retries unconditionally
            # When one empty attempt's estimated input cost >= this USD, the streak's retry budget
            # drops from 3 to 1. Unknown pricing / missing usage leaves it untouched.
            "cost_threshold_usd": 0.25,
        },
        # Fast mode: "" / "normal" (off), "fast" (always), "auto" (first fast_auto_seconds of every
        # turn), "cold" (first turn of a session only).
        "service_tier": "",
        "fast_auto_seconds": 60,
        # Responses-only `text.verbosity` (never chat_completions): "" = not sent, or low | medium | high.
        "text_verbosity": "",
        "daybreak": False,  # opt-in; only catalog-listed Codex models (agent/codex_service_tiers.py)
        # System-prompt guidance telling the model to call tools instead of describing actions.
        # "auto" = gpt/codex models; true/false = force for all models; or a list of model-name
        # substrings (e.g. ["gpt", "codex", "gemini", "qwen"]).
        "tool_use_enforcement": "auto",
        # Execution-discipline prompt block (tool persistence, tools for arithmetic/system facts,
        # read-back after external writes, count reconciliation, literal identifiers,
        # verification-gated completion). Chosen once per session by model name (byte-stable).
        # "auto" = gpt/codex/grok/deepseek/kimi/qwen/glm/minimax/mimo/mistral; true/false = force;
        # or a list of model-name substrings.
        "execution_guidance": "auto",
        # When the model narrates an action ("I'll go check the logs...") but emits no tool call,
        # inject a "continue now, execute the tools" nudge and loop (max 2 nudges/turn). Corrective
        # sibling of tool_use_enforcement. "auto" = codex_responses api_mode only; true = all
        # api_modes (fixes Gemini/Claude "stops after stating intent"); false = never; or a list of
        # model-name substrings.
        "intent_ack_continuation": "auto",
        # Anti-stall guards: (1) identical-call loop breaker appends a notice when the same tool is called 3+ times with
        # identical args AND results (never blocks; pollers like `process` exempt); (2) continue-intent extension of
        # empty-response recovery re-prompts once when the model says it will continue but takes no action. False = off.
        "stall_guards": True,
        "refuse_masked_arguments": True,  # claude-duet: refuse a tool call whose arguments hold "[REDACTED-PAN]"
        # "Finish the job" prompt block for all models: don't stop at a stub, never fabricate output
        # when the real path is blocked. ~80 cached tokens. False disables.
        "task_completion_guidance": True,
        # Prompt block steering independent tool calls into one batched turn (~70 cached tokens). False disables.
        "parallel_tool_call_guidance": True,
        # Leaves the skills index, both blocks above and the listed SOUL.md sections out (agent/prompt_trim.py).
        "prompt_trim": {"enabled": False, "drop_soul_sections": []},
        # Toolchain probe: surfaces Python/pip/uv/PEP-668 state in the system prompt only when
        # something non-default is detected (no pip module, pip/python mismatch, PEP 668 without
        # uv); zero tokens when clean. Skipped for docker/modal/ssh backends (own probe).
        "environment_probe": True,
        # Bot Mode teammate-messaging protocol section (silent unless desktop Bot Mode manages it).
        "bot_mode_protocol": True,
        # Embedder-supplied text appended to the system prompt's environment-hints block, so a host
        # wrapping Hermes (sandbox runner, managed platform) can describe proxy/credential/ mount
        # layout without editing SOUL.md. Env HERMES_ENVIRONMENT_HINT overrides it.
        "environment_hint": "",
        # Coding posture: on interactive coding surfaces (CLI, TUI, desktop, ACP) in a code
        # workspace, add a coding brief + live git/workspace snapshot to the system prompt
        # (agent/coding_context.py). "auto" = prompt-only when interactive AND cwd is a code
        # workspace (toolsets untouched, messaging platforms unaffected); "focus" = auto + collapse
        # toolset to the lean coding set (+ enabled MCP servers) + demote non-coding skill
        # categories to names-only (explicit opt-in); "on" = force everywhere; "off" = disable.
        "coding_context": "auto",
        # Standing operator instructions (string or list) appended to the coding brief as an extra
        # stable system block — project-wide workflow rules, e.g. "Don't run tsc/lint until I
        # approve." Cache-safe: takes effect next session.
        "coding_instructions": "",
        # When verify-on-stop finds edits without fresh verification evidence, add guidance for
        # creative UI work (no broad tsc/lint/test before visual approval) and clean-diff
        # expectations. false = keep the evidence nudge terse.
        "verify_guidance": True,
        # Max consecutive `pre_verify` "continue" nudges per turn (hooks can't trap the loop).
        "max_verify_nudges": 3,
        # Verification closure: after code edits in a workspace, refuse a final answer until fresh
        # verification evidence exists or the agent explains why it can't check (bounded loop,
        # passive ledger). False (default) because the nudges proved more noise than signal; true =
        # force on everywhere; "auto" = on for interactive coding surfaces and programmatic callers,
        # off for messaging surfaces. Doc/markdown/skill-only edits never fire.
        "verify_on_stop": False,
        # Inactivity warning (seconds), once per run before gateway_timeout; no interrupt. 0 = off.
        "gateway_timeout_warning": 900,
        # Max seconds any surface (CLI, TUI/Desktop, messaging gateway) blocks an agent awaiting a
        # clarify-tool reply; then it unblocks with "[user did not respond within Xm]". 0 or less =
        # unlimited. Resolved by approval/clarify_gateway.py::resolve_clarify_timeout (a legacy
        # top-level ``clarify.timeout`` still wins when explicitly set).
        # Fork (R3-2): 1h, because users step away; upstream ships 90. A user who writes anything
        # instead of answering cancels the question at once and their message runs.
        "clarify_timeout": 3600,
        # "Still working" status interval (seconds); 0 = off. Lower = faster feedback, more noise;
        # 180 catches spinning weak-model runs before users /restart.
        "gateway_notify_interval": 180,
        # Session stall watchdog (seconds): RECOVERY notifier for an in-process AIAgent with an
        # adapter-queued follow-up while its activity clock is stale — NOT a general stall detector
        # (ignores startup restore, build sentinels, leases, debounce, other processes; scan cadence
        # per AIAgent). Notify-only: tells the user to try /new. Distinct from gateway_timeout
        # (kills the turn) and gateway_notify_interval. 0 = disable.
        # See #76354.
        "session_stall_timeout": 300,
        # Transcript-sanitiser heal escalation: after this many pre-send heal passes within a
        # 10-minute window, log one ERROR and queue a ONE-TIME out-of-band notice pointing at /debug
        # share or `hermes doctor` (status channel only; prompt cache untouched). 0 = no escalation
        # (per-window WARNINGs still fire).
        # See #96870.
        "sanitizer_heal_escalation_threshold": 3,
        # Seconds of continuous reconnect failure before a platform gets needs_attention flagged in
        # gateway status (`hermes status` / fleet monitoring). Retries never stop — a signal, not a
        # circuit breaker. 0 = disable.
        "reconnect_attention_after": 7200,
        # Freshness window (seconds) for the auto-continue note. After a crash/restart mid-run the
        # next user message gets "[System note: your previous turn was interrupted...]" prepended;
        # only when the last persisted transcript row is younger than this, so stale markers don't
        # revive an unrelated old task. Covers gateway_timeout (1800) plus slack. 0 = always inject.
        "gateway_auto_continue_freshness": 3600,
        # Max seconds the gateway waits for boot auto-resume turns before releasing the
        # startup-restore inbound gate (all inbound is QUEUED while shut, so one long resumed turn
        # would leave every channel unanswered). On timeout the gate opens and the resume keeps
        # running in the background; duplicate-agent protection is unaffected because the resume
        # slot is claimed synchronously first. 0 = wait forever.
        "gateway_startup_restore_drain_timeout": 30,
        # Max seconds the boot turn-machinery warm-up (run_agent import graph, tool schemas +
        # availability probes, context-file tier) may hold the inbound gate shut, so an early
        # message isn't served with a skeleton system prompt. On timeout the gate opens and warm-up
        # finishes in the background. 0 = disable warm-up (lazy init).
        "gateway_startup_warmup_timeout": 20,
        # Stale-stream ceiling (s) for local providers (Ollama, oMLX, llama-cpp) when the base stale
        # timeout is at its 180s default, so a wedged local server eventually trips the detector
        # instead of hanging forever. Env HERMES_LOCAL_STREAM_STALE_TIMEOUT overrides.
        "local_stream_stale_timeout": 900,
        "stream_max_lifetime": 0,  # opt-in whole-stream cap in s, 0 = off (agent/stream_max_lifetime.py)
        # How user-attached images/audio/video reach the main model (agent/media_input.py). "auto" =
        # native when the model takes it (supports_vision/supports_audio or its catalog; an explicit
        # auxiliary.vision backend keeps images on text), else text; "native" = always attach;
        # "text" = images pre-analyzed by vision_analyze, audio/video left as a path note for a tool.
        # Voice notes keep going through STT; vision_analyze stays a tool regardless.
        "image_input_mode": "auto", "audio_input_mode": "auto", "video_input_mode": "auto",
        "disabled_toolsets": [],
        # Model name (any reasonable spelling) -> effort level; overrides agent.reasoning_effort
        # when the current model matches. Edit in config.yaml (no CLI support: dots in keys).
        "reasoning_overrides": {},
    # ── FORK-ONLY knobs (parity merge 2026-08-07) ─────────────────────────
    # Re-homed here from hermes_cli/config.py when upstream extracted
    # DEFAULT_CONFIG into this module. Fork-owned; keep on future syncs.
        # Freshness backstop (seconds) for an F2 restart-initiator breadcrumb:
        # a breadcrumb older than this is ignored. This is only a janitor — the
        # boot_id check is the primary cross-boot guard — so the floor is
        # generous (clamped to [60, 86400]) to never self-discard an in-turn
        # write→gate latency.
        "restart_initiated_ttl_secs": 600,
        # F2 restart-loop circuit-breaker tuning (gateway). These bridge to the
        # HERMES_RESTART_* env vars at gateway startup (gateway/run.py); set them
        # here in config.yaml — config is authoritative and wins over a pre-set
        # env var (same precedence as every agent.* knob; see PR #18413). All
        # three are clamped at read time, so an out-of-range value is corrected
        # rather than rejected.
        #
        # How many auto-resume RELAPSES (a session that resumed this boot and
        # got drain-marked again) within restart_loop_window_secs before the
        # breaker suspends the session and alerts once. Clamped to [1, 100].
        "restart_loop_threshold": 3,
        # Sliding window (seconds) over which restart_loop_threshold relapses
        # are counted. Clamped to [1, 86400].
        "restart_loop_window_secs": 300,
        # How many consecutive boot auto-resumes of the SAME session may be
        # scheduled before the gateway stops resuming it and clears the marker.
        # The two knobs above bound a session that keeps KILLING the gateway; this
        # one bounds a session that merely keeps being replayed. Forward progress
        # on a resumed turn resets the counter.
        # Clamped to [0, 100]; 0 disables the cap.
        "auto_resume_max_attempts": 3,
        # How many times resume_interrupted_turns: always continues ONE turn that is
        # cut again before it completes a tool call; then prompt. Clamped to [1, 100].
        "auto_resume_max_attempts_per_turn": 3,
        # Clear resume_pending flags that remain stale for at least one day
        # (or six auto-continue freshness windows). The routing entry and
        # transcript remain available; only the dead recovery marker clears.
        "resume_flag_stale_clear": True,
        # What a messaging-gateway boot does with a restart-interrupted turn.
        # "prompt" preserves the transcript and asks before continuing (safe
        # default). "auto" continues once when the persisted tail is mechanically
        # safe; ambiguous/mutating tails still fail closed to prompt. "always"
        # continues even past an incomplete/unclassified tool call at the tail
        # (operator policy: an interrupted sibling turn resumes unattended), up to
        # auto_resume_max_attempts_per_turn times without progress; the structural
        # guards (messaging surfaces only, stable rowid, finished-work skip) still
        # apply. Read once at startup: a change takes effect after a gateway restart.
        "resume_interrupted_turns": "prompt",
        # Stored reasoning is replayed to every provider that can read it by default. This flag
        # only adds the must-echo " " pad on reasoning-less tool-call turns, which DeepSeek,
        # Kimi/Moonshot and Xiaomi MiMo require (auto-detected by provider name/host). Set
        # `reasoning_echo: true` on a `model:` or `fallback_providers:` entry for a custom gateway
        # proxying one of them. Strict providers (Mistral, Groq, Cerebras) never get the field.
        "reasoning_echo": False,
        # Turn liveness watchdog: a turn with no observable progress for `timeout_s` seconds is
        # logged, force-interrupted so the UI can retry, and its lease stops renewing so stale-turn
        # cleanup can reclaim the session even if the interrupt can't unwind a wedged frame.
        # timeout_s <= 0 disables; poll_s = sampling interval. Invalid values (NaN, Inf,
        # non-positive poll) warn and fall back to defaults. See agent/turn_liveness.py.
        "turn_liveness": {"timeout_s": 600.0, "poll_s": 15.0},
    },
    "terminal": {
        "backend": "local",
        "modal_mode": "auto",
        # Remote-backend connection-class failures (SSH host unreachable, Docker daemon down):
        # "warn" = structured degraded tool result with reason + retry hint; "fail" = raise error +
        # traceback.
        "degraded_mode": "warn",
        "cwd": ".",  # Use current directory
        # Root for terminal session temp files (background logs/pid/exit files, code-exec
        # sandboxes). Empty = TMPDIR/TMP/TEMP if set, else HERMES_HOME/cache/terminal (auto-pruned
        # after 72h) — NOT tmpfs /tmp, which is RAM-capped and fills under load. Must be an existing
        # absolute POSIX path; user-set paths are never auto-pruned.
        "temp_dir": "",
        # CSS font-family for the desktop app's xterm.js terminal (e.g. "'CaskaydiaCoveNerdFont',
        # monospace"). Empty = built-in default ("'JetBrains Mono', 'Cascadia Code', 'SF Mono',
        # Menlo, Consolas, monospace"). Lets users use a Nerd Font without patching the app.
        "font_family": "",
        "timeout": 180,
        # Seconds between SIGTERM and escalated SIGKILL for host process trees (browser daemons). 0
        # = SIGTERM only.
        # Hard cap on a FOREGROUND terminal call's `timeout` argument. A
        # longer-running command must use background=true. Raise this when
        # legitimate foreground work (a full test suite, a long build) is
        # being truncated; lower it to force background discipline.
        # Bridged to TERMINAL_MAX_FOREGROUND_TIMEOUT for child processes.
        "max_foreground_timeout": 600,
        # Tighter foreground cap for turns delivered over a human messaging
        # channel (Discord, Telegram, Slack, ...). The chat session cannot
        # answer new messages while a foreground call runs, so this holds even
        # when max_foreground_timeout is raised for CLI work. Can only lower
        # the general cap, never raise it. Bridged to
        # TERMINAL_GATEWAY_MAX_FOREGROUND_TIMEOUT.
        "gateway_max_foreground_timeout": 600,
        "daemon_term_grace_seconds": 2.0,
        # Max seconds a one-shot CLI run (-q/-Q/-z) lingers for tracked notify_on_complete
        # background processes to finish. The dying parent owns their stdout pipes, so exiting
        # immediately kills the delivery (e.g. Bot Mode handoff replies via message_agent /
        # bot_relay). Plain background processes without notify_on_complete are never waited on. 0
        # disables.
        "oneshot_completion_wait_seconds": 600.0,
        "process_wait_auto_notify": False,  # True (upstream) = 2 unchanged wait/poll -> notify_on_complete + stop; fork R6
        # Env vars passed into sandboxed terminal/execute_code (plus skill-declared required_environment_variables).
        "env_passthrough": [],
        "client_env_passthrough": [],  # Extra non-secret toolchain names a CLI/TUI client sends for its tools
        # Remote-backend sync-back refuses to extract a downloaded state archive larger than this
        # (bytes); raise it for a ~/.hermes tree that legitimately exceeds 2 GiB.
        "sync_back_max_bytes": 2 * 1024 * 1024 * 1024,
        # HOME for host tool subprocesses: "auto" = host keeps the real OS-user HOME, containers use
        # HERMES_HOME/home; "real" = force real HOME; "profile" = force HERMES_HOME/home when it
        # exists (strict per-profile isolation).
        "home_mode": "auto",
        # Extra files sourced in the login shell when building the per-session env snapshot — for
        # nvm/pyenv/asdf/PATH entries registered by files a bash login shell skips (~/.bashrc,
        # ~/.zshrc, ~/.zprofile). Supports ~ and ${VAR}; missing files skipped. When empty and the
        # shell is bash, ~/.profile, ~/.bash_profile, ~/.bashrc are auto-sourced in that order (see
        # auto_source_bashrc).
        "shell_init_files": [],
        # Source ~/.profile, ~/.bash_profile, ~/.bashrc in the snapshot login shell to capture PATH
        # additions, functions, and aliases that `bash -l -c` misses (bash skips bashrc when
        # non-interactive; Debian/Ubuntu ~/.bashrc short-circuits). ~/.profile and ~/.bash_profile
        # go first because n/nvm/asdf write PATH exports there without an interactivity guard. Turn
        # off if an rc file misbehaves when sourced non-interactively (exits on TTY check).
        "auto_source_bashrc": True,
        # The default sandbox for every container backend: the nikolaik/python-nodejs base
        # (Python 3.13 / Node 26) plus a display stack, so Bot Screen, computer_use and the
        # bot's browser run INSIDE the sandbox and the pane can watch them (see bot_desktop).
        "docker_image": DEFAULT_SANDBOX_IMAGE,
        "docker_forward_env": [],
        # Exact key-value env pairs set inside Docker containers (unlike docker_forward_env, which
        # reads host values) — useful under systemd without the user's shell env. Example:
        # {"SSH_AUTH_SOCK": "/run/user/1000/ssh-agent.sock"}
        "docker_env": {},
        "modal_image": DEFAULT_SANDBOX_IMAGE,
        "daytona_image": DEFAULT_SANDBOX_IMAGE,
        "vercel_image": DEFAULT_VERCEL_IMAGE,  # vercel_sandbox backend only: a Vercel-managed or VCR image
        "vercel_runtime": "",  # deprecated by Vercel; a legacy runtime pin (node24 | node22 | python3.13) overrides vercel_image
        # Container limits (docker, modal, daytona, vercel_sandbox, container plugin backends; not local/ssh).
        "container_cpu": 1,
        "container_memory": 5120,       # MB (default 5GB)
        "container_disk": 51200,        # MB (default 50GB)
        "container_persistent": True,   # Persist filesystem across sessions
        # Docker volume mounts, "host_path:container_path" (docker -v syntax), e.g.
        # ["/home/user/.hermes/cache/documents:/output"]. For gateway MEDIA delivery, write to
        # /output/... inside Docker and emit the host-visible path in MEDIA:, not the container one.
        "docker_volumes": [],
        "docker_mount_cwd_to_workspace": False,  # mount host cwd at /workspace (weakens isolation)
        "docker_network": True,  # false = --network=none, no network access from commands
        "docker_extra_args": [],        # Extra flags passed verbatim to docker run
        # /dev/shm size for the Docker sandbox. Docker's 64 MB default silently breaks
        # Chromium/Playwright and PyTorch DataLoader workers; tmpfs is lazily allocated so the
        # higher ceiling is free until used. "" or "0" = omit the flag (Docker default).
        "docker_shm_size": "1g",
        # Run the container as the host uid:gid (`--user`) so files written to bind mounts
        # (docker_volumes, persistent workspace, mounted cwd) are owned by you, not root. Off by
        # default for images whose entrypoints must start as root (e.g. the bundled Hermes image,
        # which drops to `hermes` via s6-setuidgid). When on, SETUID/SETGID caps are omitted.
        "docker_run_as_host_user": False,
        # Snap-packaged Docker under AppArmor (Ubuntu cloud images; LP#1908448) refuses to exec
        # anything under `--init` or `--security-opt no-new-privileges` ("operation not
        # permitted"). True drops those two flags; every other hardening stays. See #9730.
        "docker_snap_compat": False,
        # Trusted profiles sharing one Docker container identity; empty = per-profile boundary.
        "docker_shared_container_key": "",
        # SSH: carry exported env vars between commands (cwd always carries). false = every command
        # starts from the login env, profile functions included. Local: TERMINAL_LOCAL_PERSISTENT.
        "persistent_shell": True,
        "ssh_sync_files": True,
        "ssh_passthrough_env": True,
    },
    "web": {
        "backend": "",           # shared fallback — applies to both search and extract
        "search_backend": "",    # per-capability override for web_search (e.g. "searxng")
        "extract_backend": "",   # per-capability override for web_extract (e.g. "native")
        # per-page char budget for web_extract; larger pages truncate, full text kept in cache/web
        "extract_char_limit": 15000,
        # Keyless free-tier ring: with NO web backend configured or keyed, web_search/web_extract
        # rotate round-robin across exa, parallel, firecrawl, keenable public free tiers, failing
        # over on rate limits. Never pre-empts a configured/keyed backend. false = disable.
        "search_fallbacks": [],  # keyed providers tried in order before keyless rescue
        "extract_fallbacks": [], # keyed providers tried in order before keyless rescue
        # Max PAID web_search calls per UTC day across the whole install (firecrawl/tavily/exa/...);
        # past the cap the primary is refused and the fallback chain serves. Protects a monthly
        # credit pool from one runaway day (2026-09-08: ~3,190 calls in 32 min). 0 = off.
        "search_daily_budget": 300,
        # Max URLs per UTC day, per host, sent to a PAID extract vendor on its keyed route
        # (firecrawl/tavily/exa/...). Read from the ROOT config.yaml only; a profile's value is
        # ignored. A batch that would pass it is refused and a free fallback or the keyless rescue
        # serves it (tools/web_extract_budget.py, t_89784cea, reasons beside its default). 0 = off.
        "extract_daily_budget": 1000,
        # PDFs (.pdf path or HEAD Content-Type: application/pdf) are downloaded
        # and read locally (pymupdf, else pdftotext) instead of sent to a paid
        # extract vendor that bills per page. false restores vendor dispatch.
        "local_pdf": True,
        "pdf_max_bytes": 50 * 1024 * 1024,  # local PDF download cap
        "keyless_fallback": True,
        # One-shot rescue: when the chosen/keyed backend fails a call, THAT call retries once on the
        # keyless ring; the next call tries the chosen backend again (no sticky failover). Off when
        # keyless_fallback is false.
        # Omit named vendors from the anonymous ring for this profile (e.g.
        # an exhausted Firecrawl account); other free vendors still fail over.
        "keyless_exclude": [],
        "keyless_rescue": True,
        # Per-vendor tier for vendors with both a keyless free endpoint and a keyed paid path (exa,
        # parallel, firecrawl, keenable; tavily is opt-in keyless via `hermes tools`, not a ring
        # member). Set by the `hermes tools` picker. "free" = always anonymous endpoint even with a
        # key; "paid" = always keyed (missing key = error; vendor excluded from the ring); unset =
        # keyed when the key is present, else the ring.
        # Dead-backend circuit breaker: a keyed backend answering HTTP 402
        # (out of credits) or 401 (bad key) is skipped for this many seconds
        # instead of being retried on every call; the fallback chain serves
        # meanwhile. One WARNING per episode (first failure to next success).
        # 0 disables the breaker.
        "dead_backend_cooldown_seconds": 3600,
        # Shell command run ONCE per dead-backend episode (e.g. a pager).
        # Env: WEB_BACKEND, WEB_BACKEND_STATUS (402|401), WEB_BACKEND_ERROR.
        # A nonzero exit is retried on the next trip. Empty = log only.
        "dead_backend_alert_command": "",
        "provider_tier": {},
        # TTL caching for web_search + web_extract: repeat searches (same query + provider) within
        # the TTL come from an in-process memo; repeat extracts from the cache/web store. Concurrent
        # identical searches coalesce into one vendor request. Only successes cached.
        "cache_enabled": True,
        "cache_ttl_minutes": 20,
        # Hosts always fetched live, never from the extract cache (staging deploys, tunnel URLs,
        # preview builds). Entries match exactly, as "*.wildcard", or as a domain suffix
        # ("mysite.dev" also covers "preview.mysite.dev"). localhost/private IPs always exempt.
        "cache_exempt_hosts": [],
    },

    "browser": {
        # ── FORK (R1, parity 2026-12-22): the fork keeps its built-in browser_* tools for this
        # campaign, so `backend`, `snapshot_threshold`, `record_sessions`, the evaluate switches,
        # `camofox.*` and `extension_control` stay in the schema; upstream removed them at v52.
        # "" = Browser Use mode when the browser-use CLI (or uvx) is available, else built-in tools
        # (Camofox setups always keep built-in tools: no CDP surface); "browser-use" = force one
        # browser_exec tool driving the Browser Use CLI over any CDP backend (local Chrome, cloud);
        # "off" = force the built-in browser_navigate/browser_click/... tools.
        "backend": "",
        "snapshot_threshold": 15000,  # max chars before snapshot truncate-and-store (min 1000)
        "record_sessions": False,  # auto-record browser sessions as WebM videos
        "inactivity_timeout": 120,
        # Seconds a local Chromium launch may take to open its DevTools port (at least 120: cold starts unpack the profile)
        "command_timeout": 30,
        # headed: visible Chromium window (local); skips per-turn cleanup, idle reaper still applies
        "headed": False,
        "allow_private_urls": False,  # legacy security.allow_private_urls; local/sidecar Chromium ignore it
        # Local browser engine. "auto" = Chromium; "lightpanda" = `lightpanda serve` per session
        # (faster navigation, no screenshots); "chrome" is read as "auto". Ignored while a cloud
        # provider, cdp_url or use_real_profile is active.
        "engine": "auto",
        # Chromium binary for local sessions. "" = pm's chromium (`hermes pm install chromium`), the
        # Docker image's build, else a system chromium where pm builds none (Termux).
        "executable_path": "",
        # Persistent Chromium profile directory shared by local sessions; "" = a fresh throwaway
        # profile per session.
        "user_data_dir": "",
        "chromium_args": [],  # extra Chromium flags for local sessions, e.g. ["--lang=de"]
        # Cloud provider: LAN/localhost URLs open in a local Chromium (ignores allow_private_urls; False refuses)
        "auto_local_for_private_urls": True,
        "refuse_identity_sites": True,  # refuse sites browser_route.py marks refuse-builtin (tools/browser_identity_route.py)
        "cdp_url": "",  # persistent CDP endpoint for attaching to an existing Chromium/Chrome
        "named_browsers": {}, "named_browsers_explicit_only": [],  # {name: "http://127.0.0.1:<port>"}, [name] (browser/named.py)
        # Consent to browse with the user's REAL logins locally: runs on a Hermes-managed SNAPSHOT
        # of the ACTIVE default-Chromium profile (Local State -> profile.last_used; cookies, logins,
        # prefs copied and re-synced per fresh session) driven by Hermes' packaged Chromium. The
        # snapshot dir sidesteps Chrome 136+'s default-profile debugging block and never contends
        # with the running browser. Turning off deletes ~/.hermes/browser-profile/ so credentials
        # don't outlive consent. Chromium-family only; a profile that can't be copied (Firefox default,
        # Windows browser holding its cookies) gives a fresh, signed-out browser plus a note saying why.
        # Also gates the browser_exec `local` arg (real-profile session under a cloud backend). Desktop Settings -> Browser.
        "use_real_profile": False,
        # Windows only: a running Chrome/Edge/Brave locks its cookie DB (the last snapshot is reused;
        # with none yet, a fresh browser runs). When on, the agent ASKS first; on approval it runs
        # `hermes browser close-profile` (kills that profile's browser tree, unsaved tabs lost) so a
        # new session can copy it; no auto-kill. No effect on macOS/Linux, where a running
        # browser only locks the password/autofill DBs, which are skipped (cookies still copy).
        "real_profile_autoclose": False,
        # Pin WHICH source profile directory is snapshotted for real-profile browsing (e.g. "Profile
        # 2"). Empty = browser's last-used profile, which on multi-profile machines can hand the
        # agent the wrong identity. A pin naming a missing directory never falls back to another
        # profile: the session gets a fresh browser without the user's logins.
        "real_profile_pin": "",
        # restrict_evaluate: opt-in denylist blocking sensitive JS primitives (cookies/storage/
        # clipboard/network/form values) in browser_console(expression=...); allow_unsafe_evaluate
        # is the legacy override that bypasses that denylist entirely.
        "allow_unsafe_evaluate": False,
        "restrict_evaluate": False,
        # CDP supervisor: dialog + frame detection over a persistent WebSocket, with a CDP-capable
        # backend only. See apps/docs/content/en/developer-guide/browser-supervisor.md.
        "dialog_policy": "must_respond",  # must_respond | auto_dismiss | auto_accept
        "dialog_timeout_s": 300,  # safety auto-dismiss after N seconds under must_respond
        # Also read by upstream's `camofox` catalog plugin.
        "camofox": {
            # true = send a stable profile-scoped userId so Camofox maps it to a persistent Firefox
            # profile; false = random ephemeral userId per session.
            "managed_persistence": False,
            # Externally managed Camofox identity, for when another app owns the visible browser.
            "user_id": "",
            "session_key": "",
            "adopt_existing_tab": False,  # rehydrate tab_id from Camofox before creating a tab
            # Docker Camofox opens page URLs from inside the container: rewrite loopback page URLs
            # (localhost/127.0.0.1/::1) to the host alias; CAMOFOX_URL itself is unchanged.
            "rewrite_loopback_urls": False,
            "loopback_host_alias": "host.docker.internal",
        },
        # Authenticated browser-extension controller lane: a registered extension can become the
        # exact controller for a session's browser_* tools (fail-closed once bound). Local API
        # registration also requires the API server bearer key. developer_mode gates the privileged
        # browser_cdp / browser_evaluate capabilities.
        "extension_control": {"enabled": False, "developer_mode": False},
    },
    "worktree_min_free_gb": 2,  # no new worktree unless its disk keeps this many GB + 2x the checkout free; 0 = off
    # Stale git worktree lifecycle: the sweep (at `hermes -w` startup, every 6h from the cron ticker, in
    # every repo Hermes made a worktree in) removes clean merged trees idle past their tier (hermes-*/
    # subagent-* 24h, named 72h) and archives dirty or unpushed ones to refs/hermes/archive/<tree> first
    # (`hermes worktree restore <name>`). Live and Kanban t_<hex> trees are never touched.
    "worktrees": {
        "archive_dirty": False,  # fork R6 (upstream: True); false = never remove a dirty/unpushed tree
        # Untracked files larger than this (MB) are not archived, so a tree holding one is kept.
        "archive_max_file_mb": 50,
        # The sweep deletes archive refs older than this many days. 0 keeps them forever.
        "archive_retention_days": 30,
        # Optional size budget (GB) for idle trees: past it the oldest idle trees are archived and
        # removed first. Live, young and Kanban trees are never counted or touched. 0 = off.
        "max_total_gb": 0,
        "install_state_retention_days": 0,  # fork R6 (upstream: 14): installs/<key> of a missing checkout, unused this long, goes; 0 = never
    },
    # Filesystem checkpoints: snapshot the working directory once per turn (on the first
    # write_file/patch call); restore with /rollback. Opt-in via `hermes chat --checkpoints` or
    # enabled=True (most users never use /rollback). Single shared shadow store with real pruning.
    "checkpoints": {
        "enabled": False,
        # Max checkpoints per working directory; enforced by ref rewrite + GC of older commits.
        "max_snapshots": 20,
        # Hard ceiling on total ~/.hermes/checkpoints/ size (MB); the oldest checkpoint per project
        # is dropped round-robin until under the cap. 0 disables.
        "max_total_size_mb": 500,
        # Skip files larger than this (MB) when staging (datasets, model weights). 0 = no filter.
        "max_file_size_mb": 10,
        # Background sweep (CLI helper thread / gateway housekeeping tick, at most once per
        # min_interval_hours; never on the startup path — its git gc can block for tens of seconds):
        # deletes projects whose last_touch is older than retention_days, GCs the shared store when
        # refs moved, enforces max_total_size_mb, deletes legacy-* archives older than retention_days.
        # It NEVER deletes orphans (workdir missing on
        # disk) — a missing workdir may just be an unmounted volume/VPN, and an unattended sweep
        # must not guess. Orphans: `hermes checkpoints prune` (`--keep-orphans` to skip).
        "auto_prune": True,
        "retention_days": 7,
        "min_interval_hours": 24,
    },
    # Hard cap (chars) for one auto-loaded context file (SOUL.md, AGENTS.md, CLAUDE.md, .hermes.md,
    # .cursorrules) before head/tail truncation. null = scale with the model's context window (floor
    # 20K, ceiling 500K); a positive int pins a fixed cap. Separate from read_file limits.
    "context_file_max_chars": None,
    # Seconds to wait for a single context file read before skipping it with a warning. Guards startup
    # against network-backed filesystems (iCloud Drive, OneDrive, NFS) that can block a cold read.
    "context_file_read_timeout": 5.0,
    # Max chars per read_file call; larger reads are rejected with offset+limit guidance. 100K chars
    # ≈ 25–35K tokens.
    "file_read_max_chars": 100_000,
    # Seconds the first agent build waits for background MCP discovery before snapshotting its tool
    # list. Returns the instant discovery completes (no MCP servers → ~0s); the bound only bites
    # when a server is still connecting. Turn-1 latency knob only: a server that misses it is picked
    # up by the between-turns refresh (agent/turn_context.py), so keep it small — a dead server adds
    # this much to first-response latency.
    "mcp_discovery_timeout": 1.5,
    # Same bound for single-query mode (``hermes -q/-z``). With only ONE turn there is no
    # between-turns refresh, so a server that misses the window is invisible for the whole session;
    # the larger bound lets slow cold-start servers (npx, uvx, remote HTTP) land. Reachable servers
    # still only wait their real handshake time.
    "mcp_single_query_discovery_timeout": 15.0,
    "mcp": {  # MCP runtime behavior (distinct from mcp_servers: definitions and auxiliary.mcp).
        # Auto-reload MCP connections when config.yaml's mcp_servers changes (CLI watcher). Every
        # reload rebuilds the tool surface and INVALIDATES the provider prompt cache (next message
        # re-sends the full prefix) — costly on long-context models. When false the watcher still
        # detects the change and prints /reload mcp guidance.
        "auto_reload_on_config_change": True,
        # Max MCP servers connected (and their stdio child trees spawned) at once per discovery
        # pass — at boot, on /reload mcp and on the config watcher's reconcile. Unbounded, a config
        # with N servers spawns N process trees in the same instant (RAM/CPU spike, 429 fan-out on
        # multi-profile fleets). 0 = unlimited.
        "discovery_concurrency": 4,
    },
    # Tool-output truncation. max_bytes: terminal_tool output cap in chars (head+tail kept; 50_000 ≈
    # 12-15K tokens). max_lines: max `limit` one read_file call may request before clamping.
    # max_line_length: per-line cap in read_file's line-numbered view (chars).
    "tool_output": {"max_bytes": 50000, "max_lines": 2000, "max_line_length": 2000},
    # Tool loop guardrails: warnings and the identical-call steer (not run again, turn continues) are
    # on everywhere; hard_stop_enabled only governs the same_tool_failure turn halt.
    "tool_loop_guardrails": {
        "warnings_enabled": True,
        "hard_stop_enabled": False,
        # Unattended gateway/cron platforms halt on same_tool_failure by default (nobody can /stop a
        # model that ignores warnings); interactive cli/tui/desktop/acp stay warning-only there.
        "non_interactive_hard_stop_enabled": True,
        "warn_after": {"exact_failure": 2, "same_tool_failure": 3, "idempotent_no_progress": 2},
        "hard_stop_after": {
            "exact_failure": 5, "same_tool_failure": 8, "idempotent_no_progress": 5
        },
        # Per-turn hard ceilings for runaway-prone tools; counters reset every turn, always on
        # regardless of the thresholds above. Dozens of searches/subagents in ONE turn is already
        # pathological, hence low defaults. 0 = unlimited.
        "loop_caps": {
            "max_web_searches": 50,   # web_search calls per turn
            "max_subagents": 50,      # subagents spawned per turn
        },
    },

    "compression": {
        "enabled": True,
        # checkpoint_required: fail closed before lossy compaction unless an active memory provider
        # confirms checkpoint API compatibility and completes the checkpoint.
        "checkpoint_required": False,
        # progress_notices: when True, routine compression progress statuses (compacting/
        # preflight/pre-API/idle/retry) reach chat gateways instead of being filtered as noise.
        # Failure notices and manual /compress feedback are always visible.
        "progress_notices": False,
        # threshold: compress when context usage exceeds this ratio. Models with windows below 512K
        # are floored at 0.75 (raise-only) so compaction doesn't fire with half the window free; set
        # above 0.75 to override the floor.
        "threshold": 0.50,
        # threshold_tokens: optional absolute token cap — when set, compression triggers at the
        # lower of the ratio threshold and this count. Clamped to the model's context length.
        # Off by default: no single count suits windows from 64K to 1M+, so the ratio decides.
        "threshold_tokens": None,
        # "progress_notices": False,    # opt-in (#52995): when True, routine compression
        "target_ratio": 0.20,         # fraction of threshold to preserve as recent tail
        # tail_mode: "lean" = clamped 2.5%-of-window tail (10K floor / 25K cap) plus chunked
        # digests, anchor index, verbatim user messages and session_search pointers in the summary
        # (~3x fewer retained tokens; a few extra summarizer calls at the boundary). "legacy" =
        # 0.20×threshold verbatim tail (100-240K tokens on big windows).
        "tail_mode": "lean",
        # protect_last_n: minimum recent messages kept uncompressed, honoured up to a small count
        # floor; the verbatim tail is otherwise token-bounded and never above 20% of the window.
        "protect_last_n": 20,
        # min_tail_user_messages: REAL (actionable) user messages guaranteed to survive in the tail.
        # 1 = single last-user anchor; raise (e.g. 3) when bulky tool outputs fill the tail budget.
        "min_tail_user_messages": 1,
        # max_attempts: retry rounds before a turn gives up with "max compression attempts reached".
        # Raise (e.g. 6) for tool-schema-heavy sessions. Validated >= 1, cap 10.
        "max_attempts": 3,
        # proactive_prune_tokens: opt-in trigger (tokens) for the deterministic no-LLM tool-result
        # prune, independent of `threshold` (which rarely fires on large windows, so old tool output
        # is re-sent every turn); e.g. 48000 reclaims early. 0 = off. Tail protected by
        # `protect_last_n`. Built-in compressor only. Each committed prune rewrites sent history and
        # breaks the prompt-cache prefix — the min_reclaim gate below keeps those breaks episodic.
        "proactive_prune_tokens": 0,
        # Prune's summarize pass only touches tool results larger than this (chars); clamped >= 200
        # so a generated summary can't be re-summarized.
        "proactive_prune_min_result_chars": 8000,
        # A prune only commits when it reclaims at least this many tokens, then waits for a
        # trigger-sized runway to regrow before rearming. 0 = no minimum-savings gate.
        "proactive_prune_min_reclaim_tokens": 4096,
        # micro_compact: opt-in — after each turn fold the oldest un-absorbed exchange into a
        # rolling summary, amortizing compression cost. Off by default because every pass rewrites
        # sent history and breaks the prompt-cache prefix EVERY turn; enable only if the amortized
        # stall beats the cached-prefix discount. See apps/docs/content/en/developer-guide/micro-compaction.md.
        "micro_compact": False,
        # Cadence: run a pass every Nth completed turn (1 = one cache break per turn, 5 = a fifth of
        # the breaks). Clamped >= 1; ignored unless micro_compact is true.
        "micro_compact_every_n_turns": 1,
        # Once the rolling summary exceeds this many tokens, the next pass re-summarizes it.
        "micro_compact_defrag_threshold_tokens": 2000,
        # Gateway session-hygiene force-compress threshold, by message count.
        "hygiene_hard_message_limit": 400,  # fork parity 2026-08-07: fork value (upstream 5000)
        # Max seconds the gateway waits for pre-agent hygiene compression WITHOUT forward progress.
        # Inactivity budget: a slow model still streaming tokens extends the wait.
        "hygiene_timeout_seconds": None,  # fork parity 2026-08-07: fork value (upstream 30)
        # Absolute cap on the hygiene wait even while tokens are moving (bounds a trickle stream).
        # Clamped >= hygiene_timeout_seconds.
        "hygiene_total_ceiling_seconds": 600,
        "hygiene_failure_cooldown_seconds": 300,  # skip repeated failed hygiene attempts
        # Max seconds an ARRIVING user turn is held while a streaming hygiene summary finishes;
        # bounds user-visible latency (keep under chat idle timeouts, Telegram ~30s). On expiry the
        # turn proceeds uncompressed; the detached worker keeps its watermark-fenced commit, so the
        # summary is adopted at the next safe boundary.
        "hygiene_max_turn_hold_seconds": 10,
        # Inactivity budget for in-agent compress_context (loop, /compress, preflight); same
        # progress-aware semantics as hygiene_timeout_seconds. 0 = disable the owned wrapper
        # (callers passing commit_fence, e.g. gateway hygiene, never use it). Floored at the auxiliary
        # compression request timeout (auxiliary.compression.timeout, min 300s): the host never judges
        # silence before the summary request itself would time out.
        "context_timeout_seconds": 120,
        # Absolute cap on the *pre-commit* compress_context wait (summary/stream phase) even while
        # tokens move. Clamped >= context_timeout_seconds when that is > 0. A started SessionDB commit is
        # never abandoned: past the ceiling it is logged (WARNING, then ERROR) and surfaced while the host
        # waits. context_hard_ceiling_seconds: opt-in limit prompt reading can't extend (0 = off).
        "context_total_ceiling_seconds": 600, "context_hard_ceiling_seconds": 0,
        # Non-system head messages always kept verbatim, in ADDITION to the (always protected)
        # system prompt. 0 = pin nothing but system prompt + summary + tail.
        "protect_first_n": 3,
        # When True, auto-compression whose summary fails (aux error / non-JSON / timeout) aborts
        # instead of dropping the middle with a "summary unavailable" placeholder; the session
        # freezes at its size until /compress (bypasses the cooldown) or /new.
        "abort_on_summary_failure": False,
        # Built-in per-model thresholds (legacy). False (default) = every model uses the universal
        # `threshold`. True = Codex-OAuth gpt-5.4/5.5/5.6/gpt-6 Astra raise to 85% (272K cap),
        # Codex-OAuth gpt-5.3-codex-spark to 70%, Arcee Trinity Large Thinking to 75%.
        # None (unset) = off, but falls through to the legacy alias `codex_gpt55_autoraise` when
        # config.yaml sets it; a False default here would shadow that alias after the merge.
        "per_model_builtins": None,
        # Show the one-time autoraise banner; False keeps the autoraise, hides the notice.
        "codex_gpt55_autoraise_notice": True,
        # Codex app-server thread compaction mode. The codex agent owns the thread context, so
        # Hermes' summarizer cannot shrink it. native = codex decides; hermes = Hermes' threshold
        # triggers thread/compact/start; off = never auto-trigger.
        "codex_app_server_auto": "native",
        # auto: official Codex subscription only. True also opts in on other eligible
        # Responses routes. False keeps Hermes summaries; see agent.native_compaction.
        # Fork R6: off by default (upstream: "auto").
        "codex_responses_native": False,
        # Absolute server compaction trigger (input tokens). None follows the local trigger with a
        # safety margin; explicit values only clamp downward so the server goes first.
        "codex_responses_compact_threshold": None,
        # in_place: compaction rewrites the message list and system prompt on the SAME session id; older
        # turns are soft-archived under it (active=0, compacted=1), still session_search-able. False
        # (a new session id per compaction) is refused on this fork: cards, wakes and processes would
        # hold a dead session id. One ERROR per profile and process, then compaction runs in place.
        "in_place": True,
        # Per-model threshold overrides: keys substring-match the model name (longest wins), values
        # replace the global `threshold`, e.g. {"glm-5.2": 0.40}. Prefix a key with "<provider>:" to
        # scope it to one route ({"openai-codex:astra": 0.85} leaves Astra on OpenRouter/Nous at the
        # global value). The <512K floor (0.75) still applies raise-only on top.
        "model_thresholds": {},
        # Opt-in idle compaction (0 = off): a session resuming after this many idle seconds compacts up
        # front, before the reply (gateway: in the background, then frees the idle agent; see agent_cache.idle_ttl_secs).
        # Skipped at/below threshold × target_ratio; same cooldown/anti-thrash/lock guards. Example: 1800 = 30 min.
        "idle_compact_after_seconds": 0,
        # -- Context-engine plugin knobs -------------------------------
        # Read by the LCM plugin's own config loader
        # (plugins/context_engine/lcm/config.py) via its explicit
        # `_hermes_compression_float` bridge, NOT by the core compressor.
        # They are declared here so `hermes config set compression.<knob>`
        # validates instead of emitting a spurious "not a recognized config
        # key -- Hermes may not read it" warning: the runtime DOES read them.
        # A warning that is wrong by construction trains users to ignore the
        # one time it is right.
        #
        # Values here are the plugin's own defaults; a None/absent entry in
        # config.yaml leaves the plugin default untouched.
        "skew_floor": 0.55,           # lower clamp on the measured real/rough
                                      # token-estimate skew (never scale an
                                      # estimate below this fraction).
        "calibration_hard_frac": 0.95,  # fraction of the budget treated as a
                                      # hard ceiling during calibration.
        "maintenance_min_pressure_ratio": 0.0,  # minimum fraction of the
                                      # compaction threshold before an
                                      # OPPORTUNISTIC maintenance compaction
                                      # may run. 0.0 = no floor (upstream
                                      # behavior); 1.0 = maintenance only at
                                      # the threshold itself. Does NOT change
                                      # the threshold, and never makes
                                      # compaction fire earlier.
        "maintenance_max_cache_hit_ratio": 0.0,  # skip an opportunistic
                                      # maintenance compaction while the
                                      # prompt cache is at least this warm AND
                                      # the context is below the threshold --
                                      # rewriting the prefix would discard a
                                      # warm cache to avert an overflow that
                                      # is not imminent. 0.0 = disabled.
        # Codex window policy lives at model.codex_context_policy (large |
        # advertised; default large when absent — code default in
        # agent/model_metadata.py, not DEFAULT_CONFIG, because ``model`` may be
        # a bare string). Slugs resolving to the large verified window are
        # never autoraised below. Flip back: `hermes config set
        # model.codex_context_policy advertised` (2026-09-30, t_73689428).
        # Managed-scope overrides apply; running agents keep their resolved
        # window until a new session or restart (t_27a85d2c).
        "codex_tier_notice": True,    # One-time per-session notice the first time a
                                      # large-window Codex prompt (model.codex_context_policy:
                                      # large) passes 272K tokens: turns above 272K price at
                                      # the higher tier (2x input). Display-only; set False
                                      # to silence it. Never shown under `advertised`.
    # ── FORK-ONLY knobs (parity merge 2026-08-07) ─────────────────────────
    # Re-homed here from hermes_cli/config.py when upstream extracted
    # DEFAULT_CONFIG into this module. Fork-owned; keep on future syncs.
        "parallel_chunks": {          # LCM leaf summary map-reduce (default OFF).
            "enabled": False,         # When True, a leaf summary whose source
                                      # exceeds chunk_tokens is split at message
                                      # boundaries (never inside a tool-call/result
                                      # pair), the chunks are summarized concurrently,
                                      # then one reduce call merges them into the
                                      # same single leaf node the serial path writes.
            "chunk_tokens": 120000,   # target source tokens per chunk
            "max_concurrency": 4,     # concurrent chunk calls; keep <= the relay's
                                      # max_inflight for the summary route
        },
        "hygiene_failure_alert_after": 3,  # after N consecutive hygiene-compression failures, escalate
        "announce_below_threshold_compaction": True,  # announce a compaction the
                                      # CONTEXT ENGINE requested while the context was
                                      # BELOW the token threshold, naming the cause
                                      # (e.g. a large attachment externalized). Those
                                      # fire with no percentage tell, so silencing them
                                      # produces a compaction the user cannot explain.
                                      # Set False to keep that arm quiet.
        "hygiene_threshold": 0.85,    # gateway session-hygiene token threshold (fraction of window); higher than compression.threshold (pre-turn backstop)
        "skew_class_min_samples": 3,  # minimum paired (rough, real) readings a
                                      # CONTENT CLASS (plain text / tool output /
                                      # media -- see agent/content_class.py) must
                                      # accumulate before its own measured skew
                                      # ratio is applied instead of the blended
                                      # global one. The class ratio is a median of
                                      # at most 5 readings, and a median only
                                      # rejects an outlier from 3 samples up (at 1
                                      # it IS the outlier; at 2 an outlier still
                                      # drags it half-way) -- so 3 is the smallest
                                      # sample size at which the smoothing the
                                      # calibration already relies on works. Set 0
                                      # to disable per-class correction entirely
                                      # (restores the single-global-ratio
                                      # behavior); raise toward 5 for more
                                      # smoothing at the cost of the class arm
                                      # engaging later in a conversation.
                                      # Read by agent/context_engine.py
                                      # (_per_class_min_samples).
        # Opt-in: write the next summary in the background near the trigger; compaction uses (or waits for) it if it still covers the same messages.
        "prepare_ahead": False,
    },
    # Anthropic prompt caching (Claude via OpenRouter or native API). cache_ttl: "auto" (default) | "5m" | "1h"
    # (auto = 1h for human-paced sessions — cli/tui/desktop/messaging — and 5m for subagent, cron,
    # oneshot, webhook, kanban, api_server, tool, batch, curator); falsy ("off", null, ...) disables caching.
    # route_ttl_ceilings {<provider>: "5m"|"1h"} overrides a profile's prompt_cache_max_ttl.
    # preserve_thinking_window: the thinking replay window of every preserve_thinking lane (a-family Claude):
    # "contiguous" sends every turn's thinking back until compaction (each request reads the last one from cache);
    # "latest" is the kill switch back to the newest-turn-only window. A providers.<name>.preserve_thinking_window key still wins.
    # keep_tool_arg_order: Claude relay lanes replay tool-call arguments in the generated key order;
    # false (or "false"/"no"/"off"/"0") sorts them on every lane again (read at agent init).
    # session_tail_split: OpenAI-wire routes send the API-time tail (personality, task brief) as its own
    # system part; false sends two parts everywhere (read per send). Anthropic-wire routes and Claude
    # relay lanes always send two (agent.prompt_caching.session_tail_split_prompt).
    # relay_seat_hint: name the conversation's last seat to our pool relay, so another relay host keeps it (per send).
    "prompt_caching": {"cache_ttl": "auto", "route_ttl_ceilings": {},
                       "preserve_thinking_window": "contiguous", "keep_tool_arg_order": True,
                       "session_tail_split": True, "relay_seat_hint": True},
    # OpenRouter settings. response_cache: X-OpenRouter-Cache header — identical requests return
    # cached responses at zero billing; independent of Anthropic prompt caching. response_cache_ttl:
    # seconds (1-86400), only used when response_cache is on. min_coding_score (0.0-1.0):
    # pareto-code router knob, applied only when model.model is "openrouter/pareto-code"; higher =
    # stronger/pricier coders, 0.65 = mid-tier, "" = let OpenRouter pick the strongest. Docs:
    # openrouter.ai/docs/guides/routing/routers/pareto-router
    "openrouter": {"response_cache": True, "response_cache_ttl": 300, "min_coding_score": 0.65},
    "bedrock": {  # AWS Bedrock; only used when model.provider is "bedrock".
        "region": "",  # empty = AWS_REGION env var → us-east-1
        "discovery": {
            "enabled": True,           # auto-discover models via ListFoundationModels
            "provider_filter": [],     # restrict to these providers, e.g. ["anthropic", "amazon"]
            "refresh_interval": 3600,  # cache discovery results (seconds)
        },
        # Bedrock Guardrails: create one in the console, then set ID and version.
        # https://docs.aws.amazon.com/bedrock/latest/userguide/guardrails.html
        "guardrail": {
            "guardrail_identifier": "",  # e.g. "abc123def456"
            "guardrail_version": "",     # e.g. "1" or "DRAFT"
            "stream_processing_mode": "async",  # "sync" | "async"
            "trace": "disabled",         # "enabled" | "disabled" | "enabled_full"
        },
    },
    # Auxiliary model config — provider/model per side task. provider "auto" = auto-detect;
    # empty model = provider's default aux model; all tasks fall back to
    # openrouter:google/gemini-3-flash-preview when the configured provider is unavailable.
    # extra_body is forwarded verbatim as request body fields for that task, e.g. OpenRouter
    # routing prefs / Pareto Code floor:
    #   auxiliary:
    #     compression:
    #       extra_body:
    #         provider: {order: [anthropic, google], sort: throughput}  # or price | latency
    #         plugins: [{id: pareto-router, min_coding_score: 0.5}]
    # Each task is independent — main-agent provider_routing and openrouter.min_coding_score
    # do NOT propagate to aux calls by design.
    "auxiliary": {
        # Same-provider retries for a transient blip (reset/timeout/5xx/408) on ANY aux call before
        # falling back; clamped [0,6]. Matters for pinned calls (MoA advisors) where provider
        # fallback is not meaningful recovery.
        "transient_retries": 2,
        # When true, the auto-chain's OpenRouter step is skipped unless the fallback model ends in
        # ":free" — a PAID lane is never used for background aux traffic even with
        # OPENROUTER_API_KEY set.
        "free_only": False,
        # Override the auto-chain's OpenRouter fallback model (default google/gemini-3.6-flash,
        # PAID). Pair e.g. "nvidia/nemotron-3-ultra-550b-a55b:free" with free_only: true. A one-time
        # WARNING is logged whenever a non-":free" model is engaged.
        "openrouter_model": "",
        # Endpoints that reject NON-streaming chat (HTTP 400): aux calls are sent with stream=True
        # and aggregated. Case-insensitive URL substrings; some vendor endpoints are always
        # stream-only.
        "stream_only_base_urls": [],
        # Per-task blocks share one shape (_aux): provider "auto" = inherit the main model; base_url
        # overrides provider; api_key falls back to OPENAI_API_KEY (OpenAI hosts only); reasoning_effort:
        # none|minimal|low|medium|high|xhigh|max|ultra ("" = provider default); extra_body =
        # OpenAI-compatible request fields. Vision: download_timeout = image HTTP download (s).
        "vision": _aux(120, download_timeout=30),
        # web_extract, session_search, skills_hub: no aux LLM any more, leftover blocks are ignored.
        # Compression: raise timeout for local models. no_progress_timeout: seconds a streamed call
        # goes without a substantive chunk before it fails fast into retry/fallback; None = built-in
        # 60s default. Independent of "timeout" (the overall request budget). See #108104.
        "compression": _aux(120, no_progress_timeout=None),
        "approval": _aux(30),   # classifier — a fast/cheap model is recommended
        # /review reviewer: a full subagent on the async delegation rail, credentials resolved like
        # delegation.provider pins. "auto" + "" = main agent's model. api_mode forces transport:
        # chat_completions | anthropic_messages | codex_responses.
        "review": {"provider": "auto", "model": "", "base_url": "", "api_key": "", "api_mode": ""},
        "mcp": _aux(30),
        # prefer_fast_model opts in to the provider fast tier; auto otherwise = main model.
        "title_generation": {
            "enabled": True,
            "model_upgrade_enabled": True,  # False = keep the instant derived title, never call a model
            # session_search no longer uses an aux LLM (#27590); leftover auxiliary.session_search is ignored.
            "provider": "auto",
            "model": "",
            "prefer_fast_model": False,
            "base_url": "",
            "api_key": "",
            "timeout": 30,
            "extra_body": {},
            "reasoning_effort": "",
            "language": "",
            # Session platforms that keep the instant derived title and never call the title model,
            # e.g. ["api_server", "kanban"] for machine-opened sessions nobody browses by name.
            "derived_only_platforms": [],
        },
        "memory_query_rewrite": _aux(8, reasoning_effort=False),
        "tts_audio_tags": _aux(30),
        "voice_chat": {**_aux(120), "reasoning_effort": "none"},  # agent/voice_turn_route.py; "" = session's
        # Kanban: triage_specifier expands a Triage one-liner into a spec; kanban_decomposer a JSON graph.
        "triage_specifier": _aux(120),
        "kanban_decomposer": _aux(180),
        "profile_describer": _aux(60),   # 1-2 sentence profile blurb; short, cheap
        "goal_judge": _aux(60, fallback_chain=[], total_timeout=120),  # verdict chain; drafting uses ordinary aux routing
        "group_router": _aux(20),        # Group Chat routing "auto": who answers; fast/cheap model OK
        # Curator skill-usage review can take minutes on reasoning models (umbrellas over hundreds
        # of skills); route cheaper via `hermes model` → auxiliary → Curator.
        "curator": _aux(600),
        "monitor": _aux(60),   # important-mail 0-10 scorer; high-volume, small model fine
        # Post-turn self-improvement fork (save memory / patch skill). "auto" = main model replaying
        # the full conversation (warm cache); other models replay a compact digest (~3-5x cheaper).
        # enabled=false skips auto spawns (/refine still works). quiet_seconds: wait until the chat has had
        # no turn for N s, so the next message does not cancel the review (0 = start at turn end).
        # count_machine_turns=false: goal/wake/delegation/job turns do not advance the nudge counters.
        # max_input_tokens caps the SUM of replayed input tokens over the review loop (max 16 iterations);
        # unset = derived from the active model's context window, <= 0 = unlimited.
        # reasoning_effort is IGNORED while the review stays on the main model: the fork keeps the parent's
        # reasoning config so its request bytes hit the warm prompt cache (#30532). Route the review to
        # another provider/model for a different effort; a one-time warning says so when the key is set.
        # model_by_main: {part of the main model's name: review model}, on the session's own provider; longest
        # match wins, over provider/model. {"fable": "opus"} reviews Fable sessions on Opus, others as before.
        "background_review": {"enabled": True, "quiet_seconds": 0, "count_machine_turns": True,
                              "model_by_main": {}, **_aux(120)},
        # No reasoning_effort on MoA blocks by design — configured PER SLOT in the preset
        # (moa.presets.<name>.reference_models[].reasoning_effort / aggregator.reasoning_effort).
        "moa_reference": _aux(900, reasoning_effort=False),
        "moa_aggregator": _aux(900, reasoning_effort=False),
    },

    "display": {
        "compact": False,
        "personality": "",
        "resume_display": "full",
        # Recap tuning for /resume and startup resume.
        "resume_exchanges": 10,            # max user+assistant pairs to show
        "resume_max_user_chars": 300,      # truncate user message text
        "resume_max_assistant_chars": 200, # truncate non-last assistant text
        "resume_max_assistant_lines": 3,   # truncate non-last assistant lines
        # Skip tool-call-only assistant entries in the recap so it isn't dominated by `[2 tool
        # calls: ...]` lines; False shows them inline.
        "resume_skip_tool_only": True,
        "busy_input_mode": "interrupt",  # interrupt | queue | steer
        # Gateway /stop and queued (/queue) prompts: false (default) HOLDS them after /stop until
        # `/queue run` or `/queue clear`; true releases them right after the stop, in order.
        "stop_releases_queue": False,
        # /queue run: "per_item" = each released prompt is its own turn; "merged" = all in ONE turn.
        "queue_release_mode": "per_item",
        # steer mode: false hides only the "Steered into current run" bubble; steering itself still
        # happens.
        "busy_steer_ack_enabled": True,
        # Classic CLI multiline beyond Alt+Enter: Ctrl+J newline, trailing backslash+Enter
        # continues, Shift+Enter reported distinctly. False restores the c-j submit fallback for
        # POSIX PTYs whose plain Enter arrives as LF.
        "cli_multiline_shortcuts": True,
        # `hermes`/`hermes chat` launches "cli" (prompt_toolkit REPL) | "tui" (Ink); --cli, --tui, HERMES_TUI=1 win.
        # cli_layout = the REPL's look: "modern" (glyph rows, status under the composer) | "classic" (boxed panels).
        "interface": "cli", "cli_layout": "modern", "answer_wrap": "word",  # answer_wrap: word | terminal (cli.mdx)
        # Native TUI uses the terminal's primary buffer and scrollback instead of the custom
        # alternate-screen viewport. Flags win: `--native` / `--tui-native` and `--cli`.
        "tui_native": False,
        # `hermes --tui` auto-resumes the most recent human-facing session (like `hermes -c`).
        # HERMES_TUI_RESUME=<id> always wins.
        "tui_auto_resume_recent": False,
        # Desktop reopens the last chat/page on cold start (also in Settings → Appearance).
        "resume_last_session": True,
        # One-time TUI hint ("subagents working · /agents to watch live") on first delegation.
        "tui_agents_nudge": True,
        "bell_on_complete": False, "prompt_suggestions": False,  # next-prompt ghost text, one cached request (fork: off)
        "bell_on_prompt": False,   # bell when a blocking prompt opens (clarify/approval/sudo)
        "program_status": True, "program_resume": True,  # OSC 7501 status & OSC 7577 resume reports
        # Stream reasoning live before the response; otherwise thinking models show a bare spinner.
        "show_reasoning": True,
        # Post-response "Reasoning" recap collapses to 10 lines; true prints it all (live streaming
        # is always full).
        "reasoning_full": False,
        # Background self-improvement notices in chat: "off" (review still runs) | "on" (generic "💾
        # Memory updated") | "verbose" (content preview). Per-platform via
        # display.platforms.<platform>.memory_notifications.
        "memory_notifications": "on",
        # Gateway notices when a terminal(background=true) process finishes: "concise" (one line;
        # failures append an output tail) | "all" (running updates + final raw output) | "result"
        # (final raw only) | "error" (raw only on non-zero exit) | "off".
        "background_process_notifications": "concise",
        # Agent-side terminal(background=true, notify=true) completions:
        #   "off"           — no synthetic agent turn on exit (default); the
        #                     exit stays visible to process(poll|wait|log);
        #                     notify=[pattern] watch matches are unaffected
        #   "empty-success" — inject only on exit != 0 or non-empty output
        #   "on"            — inject every completion
        # Read by gateway/run.py::_load_background_agent_notify_mode.
        "background_process_agent_notify": "off",
        # Internal turns (bg completions, kanban handoffs): a NO_REPLY line beside more than this
        # many words (or more than one line) is delivered, marker stripped. 0 = the marker always
        # silences. Read by gateway/response_filters.py::internal_short_note_words.
        "internal_silence_short_note_words": 12,
        "streaming": False,
        "timestamps": False,      # message timestamps (CLI labels, TUI rows, desktop transcript)
        "timestamp_format": "%H:%M",  # strftime format, e.g. "%b-%d %H:%M"
        "final_response_markdown": "strip",  # render | strip | raw
        # Preserve recent classic-CLI output across Ctrl+L, /redraw and resize clears; disable if an
        # emulator misbehaves with replayed scrollback.
        "persistent_output": True,
        "persistent_output_max_lines": 200,
        # Also clear terminal scrollback on classic-CLI full redraw/resize recovery; enable when a
        # terminal/tmux stack stamps stale prompt chrome into scrollback.
        "cli_rebuild_scrollback_on_redraw": False,
        "persist_prompts": True,  # one-line scrollback summary of resolved approval/clarify prompts
        "inline_diffs": True,     # inline diff previews for write_file/patch/skill_manage
        "inline_images": "auto",  # CLI/TUI transcript images (attachments, tool results): auto|kitty|iterm|unicode|off
        # Nous credits status-bar notices (usage bands, grant-spent, depleted/restored). False mutes
        # them; balance data and /usage keep working.
        "credits_notices": True,
        # Append a one-line explanation when a turn ends with no usable reply (empty after retries,
        # truncated stream, pending tool result, iteration/budget limit) instead of the bare
        # "(empty)" sentinel.
        "turn_completion_explainer": True,
        "show_cost": False,       # $ cost in the status bar
        "battery": False,         # battery read-out first in status bar; no-op w/o battery
        # Focus view (/verbose focus): display-only. Pins tool_progress to "off", reports per-turn
        # hidden-line count, pins a "focus" status segment. focus_saved_tool_progress holds the mode
        # /verbose focus off restores. Never affects what the model sees (focus_view.py).
        "focus_view": False,
        "focus_saved_tool_progress": "all",
        "skin": "default",
        # UI language for static messages (approval prompts, some gateway slash replies); not agent
        # responses/logs/tool outputs. en, zh, ja, de, es, fr, tr, uk; unknown → en.
        "language": "en",
        # TUI busy indicator: kaomoji | emoji | unicode (braille) | ascii. `/statusbar indicator <style>`.
        "tui_status_indicator": "kaomoji",
        # Seconds between idle prompt_toolkit redraws in the classic CLI; keeps wall-clock
        # status-bar read-outs ticking and the bottom chrome from going stale. 0 disables it if it
        # fights terminal auto-scroll in non-fullscreen mode.
        # See #45592.
        "cli_refresh_interval": 1.0,
        # Vi/vim keybindings in the CLI input composer (config-only, no slash command).
        # Off by default, preserving prompt_toolkit's standard emacs bindings.
        "vim_mode": False,
        "user_message_preview": {"first_lines": 2, "last_lines": 2},  # CLI: submitted lines echoed to scrollback
        # Gateway: natural mid-turn assistant status messages. Desktop: keep mid-turn narration
        # between tool calls instead of collapsing to the final message.
        "interim_assistant_messages": True,
        # Messaging: post the notes newer Claude models write between tool calls (they arrive as thinking,
        # not text) as interim messages. Never reasoning. One chat: display.channels.<platform>.<chat_id>.
        "progress_notes": False,
        # Engine warning/failure notifications stay visible unless an operator opts in.
        # Does not suppress task results, manual commands, or existing logs.
        "suppress_warning_notifications": False,
        # Codex Responses commentary channel: true delivers completed commentary as mid-turn interim
        # updates; false routes it to reasoning (visible only with show_reasoning).
        "show_commentary": True,
        "tool_progress_command": False,  # enable /verbose command in messaging gateway
        # display.tool_progress_overrides is deprecated (use display.platforms); a user-set value is
        # still honored at runtime and folded into platforms by migration.
        "tool_preview_length": 0,  # max chars for tool call previews (0 = no limit)
        # Human-phrased status labels for built-in tools ("Reading <file>") in CLI spinner and
        # gateway/desktop tool-progress; custom/plugin/MCP tools use the raw preview.
        "friendly_tool_labels": True,
        # CLI-only post-turn line: "⋯ 12.4s · edited 2 files +18 -3 · read 4 files · ran 3
        # commands". Never in quiet/non-interactive or gateway surfaces (own footer).
        "turn_summary": True,
        # CLI-only: cumulative turn output tokens on the live spinner ("· ↓ 1.2k tok").
        "spinner_token_flow": True,
        # Gateway tool lines (need tool_progress; per-platform: display.platforms.<platform>.<key>). Grouping: "accumulate"
        # edits one bubble | "separate" one message per tool. Early: post the line when the call starts (claude-pool relays).
        "tool_progress_grouping": "accumulate",
        "tool_progress_early": False,
        # Custom long-running status phrases. Defaults: gateway/assets/status_phrases.yaml.
        # `path`/`paths` = HERMES_HOME-relative YAML files/dirs (or conventional status_phrases.yaml
        # / status_phrases/*.yaml). Keys: status, generic. mode: "append" (default) | "replace".
        # Per-platform: display.platforms.<platform>.status_phrases.
        "status_phrases": {},
        # Reasoning summary rendering: "code" (💭 fenced block) | "blockquote" ("> ") | "subtext"
        # ("-# " Discord small grey text; Discord's default). Per-platform via
        # display.platforms.<platform>.reasoning_style.
        "reasoning_style": "code",
        # Auto-delete EphemeralReply system notices ("✨ New session started!", …) after N seconds
        # where deletion is supported (Telegram; others ignore). Agent responses are never touched.
        # 0 = disabled.
        "ephemeral_system_ttl": 0,
        # Per-platform display/streaming overrides; unset keys fall through to the global. Telegram
        # has smooth native draft streaming (on); Discord/Slack only edit-based streaming, which
        # flickers (off). Gap-fillers only: explicit user values win, and the global
        # streaming.enabled master switch still gates everything.
        "platforms": {
            "telegram": {"streaming": True},
            "discord": {"streaming": False},
            "slack": {"streaming": False},
        },
        # Gateway runtime footer on the FINAL message, e.g. `model · 68% · ~/projects/hermes`.
        # Per-platform: display.platforms.<platform>.runtime_footer.
        "runtime_footer": {
            "enabled": False,
            # order shown; drop any to hide. Opt-in extras: latency, served_model (alias → the
            # deployment a routing proxy reported / Hermes' fallback route).
            "fields": ["model", "context_pct", "cwd"],
        },
        # CLI/TUI status bar fields. Non-empty = only listed fields show (built-in order kept,
        # config controls visibility not ordering); empty = default set. Available: model,
        # context_detail, context_pct, cache_hit, latency, tps, compressions, bg_tasks,
        # bg_processes, bg_subagents, goal, git_branch (⎇ current branch, opt-in only), duration,
        # prompt_elapsed, idle_since, focus, yolo,
        # stash, battery, title, total_tokens (session Σ, opt-in only). Narrow terminals still drop
        # context_detail/prompt_elapsed/idle_since.
        "status_bar": {
            "fields": [],
        },
        # Petdex animated mascot (github.com/crafter-station/petdex): cosmetic sprite across
        # CLI/TUI/desktop, managed with `hermes pets`. No effect on prompt caching.
        "pet": {
            "enabled": False,
            "slug": "",   # active pet slug in get_hermes_home()/pets/; empty → first installed
            # auto (detect kitty/iTerm2/sixel, else unicode half-blocks) | kitty | iterm | sixel |
            # unicode | off
            "render_mode": "auto",
            # Size scalar relative to native 192×208 frames, shared by desktop canvas and CLI/TUI
            # column width. Half-block fallback clamps to a legibility floor.
            "scale": 0.33,
            "unicode_cols": 0,  # Hard override for terminal column width; 0 = derive from scale.
        },
    },
    "webapp": {"enabled": False, "host": "127.0.0.1", "port": 9120, "public_url": "", "isolate_listener": False},
    "dashboard": {
        # Visual theme: "default" | "midnight" | "ember" | "mono" | "cyberpunk" | "rose"
        "theme": "default",
        # Process-isolation rollout controls. Read via the raw config loader, so tui_gateway.server
        # also owns explicit defaults.
        "turn_isolation": False,
        "compute_host_heartbeat_secs": 15,
        "compute_host_respawn_max": 3,
        # Token/cost analytics surfaces are hidden by default: the numbers are a local LOWER-BOUND
        # estimate, not billing — only successful responses with a response.usage count; retries, failed
        # attempts and cache writes are missed, so the total can be far under the provider bill.
        "show_token_analytics": False,
        # IPs / bounded CIDRs of reverse proxies trusted to supply X-Forwarded-Proto/-For. Loopback
        # always trusted; wildcards and /0 rejected (spoofing guard).
        "trusted_proxies": [],
        # WS keepalive (s), NON-loopback binds only (loopback never pings); fail after TWO missed pongs
        # under the ~100 s tunnel cap (web_server_keepalive). Remote: 60/40. null or 0 = pings off.
        "ws_ping_interval": 20.0,
        "ws_ping_timeout": 20.0,
        # Grace (s) before a WS-orphaned session is interrupted/reaped; 0 = park forever. Env, standalone
        # TUI server only: HERMES_TUI_WS_ORPHAN_REAP_GRACE_S (the gateway ignores it).
        "ws_orphan_reap_grace_s": 20.0,
        # A detached RUNNING turn is only interrupted once its activity clock (API waits, stream
        # tokens, tool heartbeats) has been idle this many seconds; an active turn runs to
        # completion. Default = agent.turn_liveness.timeout_s. 0 = interrupt at grace.
        # See #100325, #98028.
        "ws_orphan_activity_stale_s": 600.0,
        # On gateway boot, close tui/desktop/subagent rows orphaned by a dead gateway (start AND
        # newest message older than HERMES_TUI_SESSION_TTL_S, default 6h) with
        # end_reason='startup_orphan_reap'; otherwise they stay phantom "active" forever.
        # Messaging-gateway and live sessions are never touched; swept rows stay resumable.
        # The ws-orphan grace timer above is in-process, so a gateway restart (update, crash, systemd)
        # leaves disconnected sessions ``ended_at IS NULL`` forever — phantom "active" rows in /resume and
        # dashboards. See #65194.
        "startup_orphan_sweep": True,
        # OAuth gate (engaged when --host is set and --insecure is not), read by the Nous Portal
        # plugin. Env HERMES_DASHBOARD_OAUTH_CLIENT_ID / HERMES_DASHBOARD_PORTAL_URL win when
        # non-empty. Empty client_id = no provider; empty portal_url = production.
        "oauth": {
            "client_id": "",  # agent:{instance_id} — Portal provisions this
            "portal_url": "",
        },
        # Username/password gate (dashboard_auth/basic plugin, no OAuth IDP). Active when username
        # plus password_hash (preferred) or password (hashed in-memory) are set; empty username =
        # no-op. Env HERMES_DASHBOARD_BASIC_AUTH_USERNAME / _PASSWORD_HASH / _PASSWORD / _SECRET /
        # _TTL_SECONDS win when non-empty. secret signs session tokens; empty = random per-process
        # key (sessions die on restart, no multi-worker) — set 32+ random bytes. Hash:
        # plugins.dashboard_auth.basic.hash_password('PW').
        "basic_auth": {
            "username": "",
            "password_hash": "",  # scrypt$...
            "password": "",
            "secret": "",
            "session_ttl_seconds": 0,  # 0 → plugin default (12h)
        },
        "session_token_auth": {"enabled": True},  # session_token plugin: a provisioned HERMES_DASHBOARD_SESSION_TOKEN (literal or file:<path>) authorizes the gated dashboard; enabled: false opts out
        # Drain-control token auth (dashboard_auth/drain plugin): the secret is NOT here (env
        # HERMES_DASHBOARD_DRAIN_SECRET); no-op unless >=256-bit, weak secrets rejected (fail-closed).
        "drain_auth": {"scope": "drain", "min_secret_chars": 43},
        # Public URL (env HERMES_DASHBOARD_PUBLIC_URL): full authority (scheme + host + optional
        # prefix, e.g. https://example.com/hermes) for the OAuth redirect_uri; its hostname is
        # trusted by Host/Origin guards and engages the auth gate when non-loopback. For proxies
        # that don't forward X-Forwarded-Host/-Proto/-Prefix; X-Forwarded-Prefix is then IGNORED on
        # the OAuth path. Empty or malformed (no http(s):// + host, or quote/angle/whitespace chars)
        # = reconstruct from headers.
        "public_url": "",
    # ── FORK-ONLY knobs (parity merge 2026-08-07) ─────────────────────────
    # Re-homed here from hermes_cli/config.py when upstream extracted
    # DEFAULT_CONFIG into this module. Fork-owned; keep on future syncs.
        # Dormant/default-off desktop/TUI backend restart continuation gate.
        # Config.yaml only: no env override, so the reconnect path remains inert
        # until an operator deliberately flips this key.
        "desktop_auto_resume": False,
        # Dormant/default-off rollout gate for the indexed session.list recency
        # path. Config.yaml only: no env override, so production stays on the
        # legacy CTE until an operator deliberately flips this key.
        "session_list_denorm": False,
    },

    # redact_pii: hash user IDs and strip phone numbers from LLM context. private_account_usage: gateway
    # /usage and /billing show account plan, spend and resets only in the owner's private chat (else a DM invite).
    "privacy": {"redact_pii": False, "private_account_usage": False},
    # Text-to-speech. Each provider accepts an optional `max_text_length:` override for the
    # per-request input-character cap; omit to use the provider's documented limit (OpenAI 4096, xAI
    # 15000, MiniMax 10000, ElevenLabs 5k-40k model-aware, Gemini 32000, Edge 5000, Mistral 4000,
    # NeuTTS/KittenTTS 2000).
    "tts": {
        # "edge" (free) | "elevenlabs" (premium) | "openai" | "xai" | "minimax" | "mistral" |
        # "gemini" | "deepinfra" | "neutts" (local) | "kittentts" (local) | "piper" (local)
        "provider": "edge",
        # Seconds a local engine (Piper, KittenTTS) stays loaded after the last speech toggle
        # turns off, so a quick re-activation (wake word, voice-chat restart) skips the reload.
        # 0 unloads immediately.
        "keep_warm_seconds": 60,
        "streaming": {
            # Shortest first sentence (chars) spoken on its own by streaming TTS; shorter openers
            # ride with the next sentence. 20 suits English; CJK voice setups use ~6.
            "min_len": 20,
        },
        "edge": {
            # Popular: AriaNeural, JennyNeural, AndrewNeural, BrianNeural, SoniaNeural
            "voice": "en-US-AriaNeural",
        },
        "elevenlabs": {
            "voice_id": "pNInz6obpgDQGcFmaJgB",  # Adam
            "model_id": "eleven_multilingual_v2",
        },
        "openai": {
            "model": "gpt-4o-mini-tts",
            # gpt-4o-mini-tts: alloy ash ballad cedar coral echo fable marin nova onyx sage shimmer verse.
            # Empty: marin for gpt-*-tts on OpenAI/Nous, alloy for tts-1(-hd) and a custom base_url.
            # Fork R6: alloy (upstream: ""), and no delivery direction (upstream ships one).
            "voice": "alloy",
            "instructions": "",
            # Body field for compatible servers whose cloned voices demand it (400 consent_required).
            "consent_attestation": "",
            # Raw PCM rate for streaming playback. OpenAI emits 24 kHz; a compatible endpoint that
            # reports its rate (X-Audio-Sample-Rate header) overrides this automatically.
            "pcm_sample_rate": 24000,
        },
        "gemini": {
            "model": "gemini-2.5-flash-preview-tts",
            "voice": "Kore",
            # Gemini 3.1: aux-model rewrite inserts [audio tags] into the TTS script only.
            "audio_tags": False,
            # Optional local text file with performance direction; may include a `{transcript}`
            # placeholder, else the live transcript is appended.
            "persona_prompt_file": "",
        },
        "xai": {
            "voice_id": "eve",  # or a custom voice ID (docs.x.ai custom voices)
            "language": "en",  # BCP-47 code ("en", "pt-BR") or "auto"
            "speed": 1.0,  # 0.7–1.5
            "auto_speech_tags": False,  # insert expressive audio tags via LLM rewrite
            "optimize_streaming_latency": 0,  # 0–2, trades quality for lower latency
            "sample_rate": 24000,  # 22050 / 24000 / 44100 / 48000
            "bit_rate": 128000,  # MP3 bitrate; only applies when codec=mp3
        },
        "mistral": {
            "model": "voxtral-mini-tts-2603",
            "voice_id": "c69964a6-ab8b-4f8a-9465-ec0925096ec8",  # Paul - Neutral
        },
        "minimax": {"model": "speech-02-hd", "voice_id": "English_expressive_narrator"},
        "kittentts": {
            "model": "KittenML/kitten-tts-nano-0.8-int8",  # nano 25MB; micro 41MB; mini 80MB
            "voice": "Jasper",
        },
        "neutts": {
            "ref_audio": "",  # path to reference voice audio (empty = bundled default)
            "ref_text": "",   # path to reference voice transcript (empty = bundled default)
            "model": "neuphonic/neutts-air-q4-gguf",  # HuggingFace model repo
            "device": "cpu",  # cpu, cuda, or mps
        },
        "piper": {
            # Voice name (downloaded on first use) or absolute path to a .onnx file; list:
            # github.com/OHF-Voice/piper1-gpl/blob/main/docs/VOICES.md. Optional keys: voices_dir
            # (~/.hermes/cache/piper-voices/), use_cuda, length_scale (2.0 = twice as slow),
            # noise_scale, noise_w_scale, volume, normalize_audio.
            "voice": "en_US-lessac-medium",
        },
        "deepinfra": {
            "model": "",  # empty = first tts-tagged model from the live catalog
            "voice": "default",
            # optional "base_url" key overrides DEEPINFRA_BASE_URL for TTS only
        },
    },

    "stt": {
        "enabled": True,
        # Echo the raw transcript of gateway voice messages back as a 🎙️ message.
        "echo_transcripts": True,
        # No seeded "provider" (stored = explicit pick; unset = Nous if signed in, else local): local | groq |
        # openai | mistral | elevenlabs | deepinfra | xai | gemini. Global language hint unless a per-provider one
        # overrides it; "en" because Whisper auto-detect misreads short clips; "" = auto; "es", ...
        "language": "en",
        "streaming": False,  # live partial text while speaking (openai/xai/elevenlabs); failure = file path
        # Pre-upload ffmpeg silence trim (local whisper uses VAD); failure = raw upload.
        "cloud_trim_silence": True,
        "cloud_trim_threshold_db": -40,  # quieter than this counts as silence
        "cloud_trim_keep_ms": 300,  # how much of each pause survives (natural pacing)
        "local": {
            "model": "base",  # tiny, base, small, medium, large-v3, turbo
            "language": "",  # blank = inherit stt.language; set "en", "es", ... to force
            "initial_prompt": "",
            # Anti-hallucination (faster-whisper decodes junk from silence). vad: Silero filter
            # (false = raw audio, for music/ambient). A segment is dropped only if no_speech_prob
            # ABOVE no_speech_prob_threshold AND avg_logprob BELOW logprob_threshold.
            "vad": True,
            "vad_min_silence_ms": 500,  # min silence (ms) that splits speech chunks
            "no_speech_prob_threshold": 0.6,
            "logprob_threshold": -1.0,
            "unload_after_idle_seconds": 0,  # 0 = never; e.g. 300 frees the model after 5min
        },
        "groq": {
            "model": "whisper-large-v3-turbo",  # whisper-large-v3-turbo, whisper-large-v3
            "language": "",  # blank = inherit stt.language; set "en", "es", ... to force
        },
        "openai": {
            # whisper-1, gpt-4o-mini-transcribe, gpt-4o-transcribe, gpt-transcribe
            "model": "whisper-1",
            "streaming_model": "gpt-live-transcribe",  # stt.streaming; the one model with mid-utterance deltas
            "language": "",  # blank = inherit stt.language; set "en", "es", ... to force
            "timeout": 60,  # seconds; allow self-hosted backends time to cold-start
            "max_retries": 1,  # OpenAI SDK transport retries
        },
        "mistral": {
            "model": "voxtral-mini-latest",  # voxtral-mini-latest, voxtral-mini-2602
            "language": "",  # blank = inherit stt.language; set "en", "es", ... to force
        },
        "xai": {
            "model": "",  # "" = STT_XAI_MODEL or grok-voice-transcribe-2.0; or grok-voice-transcribe-1.0
            "language": "",  # blank = inherit stt.language; set "en", "es", ... to force
        },
        "elevenlabs": {
            "model_id": "scribe_v2",  # scribe_v2, scribe_v1
            "language_code": "",  # blank = inherit stt.language; set "eng", "spa", ... to force
            "tag_audio_events": False,
            "diarize": False,
        },
        # deepinfra: empty model = first stt-tagged model from the live catalog; optional "base_url" overrides it for STT
        "deepinfra": {"model": ""},
        # gemini mode: verbatim | smart (drops fillers, applies spoken self-corrections); blank language = stt.language
        "gemini": {"model": "gemini-transcribe-1", "language": "", "mode": "verbatim"},
    },

    "voice": VOICE_DEFAULTS,
    # Native images (vision_analyze, browser screenshots, replayed user images) are re-sent on every later call.
    "vision": {
        # Byte budget for one embedded image (clamped 64 KiB..4 MiB). Raise it for dense phone
        # screenshots of tables the model calls "unreadable" at 256 KB.
        "embed_target_bytes": 256 * 1024,
        # How often vision_analyze may embed the SAME image (region crops included) per session.
        # null = 3 inside delegated subagents (they run unattended), unlimited for the main agent;
        # an explicit number applies everywhere; 0 = unlimited.
        "max_calls_per_image": None,
        "replay_recent_images": 0,  # newest user images re-sent on turns rebuilt from state.db; 0 = off (fork R6; upstream: 3)
    },
    # "Hey Hermes" hands-free wake word: always-on, on-device hotword detection that starts a fresh
    # voice session. Off by default; toggle with /wake.
    "wake_word": {
        "enabled": False,
        "surface": "auto",  # eligible surface: "auto" (first claimant) | "cli" | "tui" | "gui"
        "input_device": None,  # PortAudio input device index/name; null = process default
        "capture": "auto",  # auto | local | client (desktop streams mic via wake.feed)
        # auto: first platform-supported engine (openwakeword, sherpa, porcupine).
        # Explicit choices stay pinned. Porcupine needs PORCUPINE_ACCESS_KEY.
        "provider": "auto",
        # sherpa: this IS the detected phrase; other engines: cosmetic label (detection is keyed by
        # the model/keyword below)
        "phrase": "hey hermes",
        "sensitivity": 0.6,  # 0.0-1.0 threshold, consistent across engines (higher = stricter)
        # openWakeWord/pyopen-wakeword only: consecutive over-threshold frames to fire (higher = fewer
        # false triggers, more latency; 1 = single-frame)
        "confirmation_frames": 3,
        "start_new_session": True,  # fresh session on wake vs. continue the current one (detached-spawn: ok — a config key)
        # sherpa only: listen for every wake-enabled profile's phrase and route to it
        "profile_routing": True,
        "openwakeword": {
            # "hey_hermes" | built-in openWakeWord name ("hey_jarvis", "alexa", ...) | path to a
            # custom .tflite model
            "model": "hey_hermes",
        },
        "sherpa": {
            # sherpa-onnx KWS model dir; empty = auto-download the small English zipformer
            "model_dir": "",
        },
        "porcupine": {
            # built-in keyword ("jarvis", "computer", ...) or path to a custom .ppn
            "keyword": "jarvis",
        },
    },

    "human_delay": {"mode": "off", "min_ms": 800, "max_ms": 2500},

    # Context engine — how the context window is managed near the token limit. "compressor" =
    # built-in lossy summarization; or a plugin name (e.g. "lcm") installed in
    # plugins/context_engine/<name>/ or ~/.hermes/plugins/.
    "context": {
        "engine": "compressor",
        # Return freed glibc pages at agent/TUI cleanup boundaries (no-op elsewhere).
        "memory_trim": {
            "enabled": True,
            "cooldown_seconds": 60.0,
            "log_every_n": 1,  # INFO-log every Nth periodic trim; force paths always log.
            # Suppress INFO logs when the readable RSS delta is smaller; 0 = log all.
            "info_log_min_delta_mb": 0.0,
        },
    },
    "memory": {  # Persistent memory — bounded curated memory injected into the system prompt
        "memory_enabled": True,
        "user_profile_enabled": True,
        "prefetch_spill_enabled": True,  # Spill long recall per hooks.output_spill; fork R6 (upstream: False = keep it whole).
        # Approval gate for memory writes on BOTH foreground turns and the background review fork.
        # true = foreground writes prompt inline; background writes are staged (/memory
        # pending|approve <id>|reject <id>). To disable memory: memory_enabled.
        "write_approval": False,
        "memory_char_limit": 2200,   # ~800 tokens at 2.75 chars/token
        "user_char_limit": 1375,     # ~500 tokens at 2.75 chars/token
        # Periodic built-in memory review; 0 when an external provider auto-extracts.
        "nudge_interval": 10,
        # One external provider: bundled (mem0) or catalog-installed (honcho, hindsight, supermemory,
        # openviking, holographic). Empty = built-in only.
        "provider": "",
    },
    # Subagent delegation: `backend` = task-routing strategy ("default": keys below), `backends.<name>` = its settings.
    "delegation": {
        "backend": "default",
        "backends": {},
        "model": "",  # e.g. "google/gemini-3-flash-preview" (empty = inherit parent)
        "provider": "",  # e.g. "openrouter" (empty = inherit parent provider + credentials)
        # Fallback chain for delegated children (same entry format as the top-level list).
        # For an unpinned child, null = inherit the parent chain; [] = disable fallback.
        # A child pinned by provider, endpoint, or model gets no fallback unless this
        # setting declares one explicitly. "auto" = the parent's lanes with the child's model.
        "fallback_providers": None,
        "base_url": "",  # direct OpenAI-compatible endpoint for subagents
        "api_key": "",  # key for delegation.base_url (empty = the parent's key, or the named provider's own)
        # Wire protocol for delegation.base_url: "chat_completions" | "codex_responses" |
        # "anthropic_messages". Empty = auto-detect from URL (e.g. /anthropic suffix); set
        # explicitly for non-standard endpoints.
        "api_mode": "",
        # Per-child request settings on every delegation call (all resolution branches). Top-level
        # keys = API kwargs (e.g. service_tier); "extra_body" sub-dict merges into extra_body, e.g.
        # {"extra_body": {"provider": {"sort": "throughput"}}}. Explicit values win OVER
        # runtime/parent overrides (extra_body deep-merged 1 level).
        "request_overrides": {},
        # compression_threshold_tokens: optional absolute cap on a subagent's compaction TRIGGER
        # (not the request payload), applied as the lower of this and the child's ratio threshold.
        # 0 (default) = no subagent-specific cap; children compact where the parent does — the lower
        # of 0.50 x window and the global compression.threshold_tokens cap. A replay of a 1,393-agent
        # run showed 200K-400K caps within 5% of each other in cost once cache prefixes are intact,
        # and every compaction is a chance to lose detail, so the default stays off. A token count >= 16000 enables it;
        # other values (true, "200k") are config errors: warned and ignored.
        "compression_threshold_tokens": 0,
        # Narrowed child toolsets keep the parent's MCP toolsets (toolsets=["web"] keeps MCP); false = strict
        "inherit_mcp_toolsets": True,
        # Per-child iteration cap, parsed like agent.max_turns: None = unlimited, int caps.
        # Fork (R3-2): capped at 250; upstream ships None.
        "max_iterations": 250,
        # Hard per-summary char ceiling on subagent results, layered on the dynamic budget (each
        # summary is sized to the parent's remaining context headroom; trimmed text spills to
        # ~/.hermes/cache/delegation/ with a head+tail window + read_file offset footer, nothing
        # lost). 0 disables the ceiling; the dynamic budget still applies.
        "max_summary_chars": 24000,
        # Inactivity cap per child (seconds, floor 30) — time with NO progress, not total runtime. 0 = no cap:
        # children fail only from real errors (API, tools, iteration budget). A progressing child (including one
        # waiting on a multi-minute completion) restarts the window; a frozen one is caught.
        "child_timeout_seconds": 0,
        "child_max_wall_seconds": 0,  # absolute ceiling for a child whose wait hit
                                      # child_timeout_seconds while it was still working
                                      # (timed_out_running). The late owner stops such a
                                      # child after this many seconds from its start even
                                      # if it keeps making progress. 0 = 4x
                                      # child_timeout_seconds; positive = seconds (floor
                                      # child_timeout_seconds). Cannot be disabled.
        "hung_child_seconds": 900,  # stop a child that makes no PROGRESS (token, API call
                                    # boundary, tool start/result, turn boundary) for this
                                    # long. Liveness heartbeats don't count. Independent of
                                    # child_timeout_seconds (0 there = no budget, not no hang detection).
                                    # Floor 60s; 0 = disabled. Default: measured (max legit gap ~606s).
        "first_call_seconds": 600,  # same, before the first model call: status error + last step. 0 = disabled
        # Subagent effort: "ultra" | "max" | "xhigh" | "high" | "medium" | "low" | "minimal" | "none" (empty = inherit)
        "reasoning_effort": "",
        # Max parallel children per batch AND concurrent background units (async beyond it runs sync). Floor 1.
        "max_concurrent_children": 10,
        "prefix_stagger_seconds": 0,  # max s siblings wait for the 1st child's 1st chunk (not a stagger); 0 = off
        # Background fan-outs return as ONE message when the whole call finishes. true = each task
        # (or `group`) returns on its own as it finishes — more new turns for the orchestrator.
        "independent_completions": False,
        "gateway_mode": "background",  # gateway: inline (join in the turn) | background | auto = inline where interim msgs are off (fork R6; upstream: auto)
        # Orchestrator role controls. Depth floored at 1, no ceiling; each level multiplies cost.
        "max_spawn_depth": 1,  # 1 = flat, 2 = orchestrator→leaf, 3+ = deeper
        "orchestrator_enabled": True,  # false = every child is a leaf, whatever max_spawn_depth says
        # Total subagents a finite one-shot run (hermes chat -q / --oneshot) may spawn; 0 = unlimited.
        # Each child re-pays a cold system prompt and re-explores the repo, and one-shot spawns are mostly
        # "review my own work" rather than parallel work (agent/oneshot_footprint.py).
        "oneshot_max_children": 2,
        # Subagent threads ALWAYS resolve approvals non-interactively (the parent TUI owns stdin;
        # input() from a worker would deadlock). false = auto-deny, true = auto-approve "once"; both
        # log a warning audit line. true only for trusted batch work.
        "subagent_auto_approve": False,
        # Subagent background processes (task_id "sa-...") route notify_on_complete / watch_pattern notifications to
        # the PARENT; false suppresses them (the child's result is the deliverable). Async-delegation results are NEVER
        # suppressed. auto_resume: opt-in (spends tokens unattended), gives up with one failure after the deadline.
    # ── FORK-ONLY knobs (parity merge 2026-08-07) ─────────────────────────
    # Re-homed here from hermes_cli/config.py when upstream extracted
    # DEFAULT_CONFIG into this module. Fork-owned; keep on future syncs.
                           # "codex_responses", or "anthropic_messages". Empty = auto-detect
                           # from URL (e.g. /anthropic suffix → anthropic_messages). Set this
                           # explicitly for non-standard endpoints the URL heuristic can't identify.
        "resume_on_restart": True,  # recover gateway background delegations after restart
        # Durable background units run in their own process and survive a gateway restart
        # (docs/dev/delegate-detached-background.md). false = in-gateway threads (kill switch).
        "detached_background": False,  # default OFF (Ace ruling option B, t_7ccdc21b); the replacement is t_414b4d92
        # Where a restart-durable gateway background unit runs: "in_process" (gateway threads) or
        # "kanban" (one card on the internal `delegations` board, its own process; survives a gateway
        # restart, docs/dev/delegate-background-on-kanban-runtime.md). "in_process" is the kill switch.
        # Default "kanban" since option C P3 (t_3646c28e: drills + daedalus canary).
        "background_runtime": "kanban",
        # A kanban-eligible unit whose card cannot spawn: "detached" runs it as a detached child process
        # (survives a restart; never a gateway thread). "in_process" is the kill switch (t_49e02567).
        "background_kanban_fallback": "detached",
        "unit_store": "home",  # a kanban unit's session store; "own" = a file per unit, which the gateway imports when it ends
        # Where a delegate_task child's terminal/file/execute_code commands run (tools/delegate_pool_placement.py):
        #   "off"     - on this host; a task's placement="pool" is not honoured (kill switch).
        #   "opt_in"  - on this host, unless the task says placement="pool": a fleet pool host leased from the
        #               allocator (t_30537365).
        #   "default" - on a pool host. This host takes placement="studio" plus a non-blank studio_reason, and
        #               the call is refused without the reason (t_4b6e6c7a).
        # No host can be leased: "opt_in" runs the child here and the reply's first line says so; "default" never
        # does, waits pool_wait_seconds, then fails. A finished child's workspace stays on its host workspace_retention_days (>= 1).
        "pool_placement": "off", "pool_wait_seconds": 600, "workspace_retention_days": 3,
        "surface_child_process_notifications": False, "storage_retry": False, "boomerang": BOOMERANG_DEFAULTS,
        "resumable_ttl_hours": 48, "max_resumable": 32, "auto_resume": False, "auto_resume_deadline_minutes": 360,
    },
    # Ephemeral prefill messages file — JSON list of {role, content} dicts injected at the start of
    # every API call for few-shot priming. Never saved to sessions/logs/trajectories.
    "prefill_messages_file": "",
    # Goals — persistent cross-turn /goal loop: after each turn an aux-model judge checks if the
    # goal is satisfied, else a continuation prompt re-enters the session until done, budget
    # exhausted, or paused. Judge failures fail OPEN; the budget is the backstop.
    "goals": {
        # Max continuation turns before auto-pause (/goal resume) — guards against judge false
        # negatives and unbounded spend.
        "max_turns": 20,
        # Gateway: a turn whose tool calls were all reads (or none: a NO_REPLY, a page answered in
        # chat) and that the user did not author queues no continuation; the idle check-in is the
        # next nudge. True restores a continuation after every judged-continue turn.
        "nudge_on_read_only_turns": False,
        # Gateway: true lets a continuation the goal queued itself queue the next one (old behaviour).
        # False: the next goal turn is a message, a completion event or the idle check-in.
        "self_chain": False,
        # Gateway: true posts the routine "↻ Continuing toward goal (n/m)" line in chat after every
        # judged-continue turn. False (default) keeps it in the log; pauses, parks and completions post.
        "announce_continuations": False,
        # Gateway: once an hour, an ACTIVE goal/loop whose session no routed key holds and that
        # was idle this many days is retired as ``orphaned`` (/goal resume restores). 0 = off.
        "orphan_gc_days": 7,
    },
    # Loops — /loop re-runs a prompt or slash command on a cadence in-session. Fixed interval fires
    # on the user's clock; self-paced (no interval) starts at the floor and backs off exponentially
    # while replies stop changing.
    "loops": {
        "min_interval_seconds": 30,  # smallest fixed interval; tighter cadences raised to it
        "max_ticks": 100,  # auto-pause after this many wakeups unless --times set; 0 = unlimited
        "self_paced_floor_seconds": 60,  # Self-paced cadence bounds (seconds).
        "self_paced_ceiling_seconds": 900,
    },
    # Mixture of Agents — named presets used by /moa. A preset is an execution mode around the main
    # model, not a model itself: references + aggregator synthesize private guidance before each
    # main-model iteration.
    "moa": {
        "default_preset": "default",
        "active_preset": "",
        # Write each MoA turn (reference + aggregator exact input/output/usage) as JSONL to
        # <hermes_home>/moa-traces/<session_id>.jsonl (or trace_dir) for auditing.
        "save_traces": False,
        "trace_dir": "",
        # PII/credential redaction of advisor outputs: "" off | "display" (UI reference blocks +
        # traces only; aggregator sees raw) | "full" (also the aggregator prompt).
        # Advisors can echo PII from the conversation (emails, formatted phone numbers) and credential
        # shapes into reference blocks, traces, and the aggregator prompt. Modes ('' = off, the default):
        # "display" — redact user-visible surfaces only (reference blocks shown in the UI + saved MoA trace
        # records); the aggregator still sees raw advisor text. "full"    — additionally redact the advisor
        # text injected into the aggregator prompt (issue #59959).
        "privacy_filter": "",
        "presets": {
            "default": {
                "reference_models": [
                    {"provider": "openai-codex", "model": "gpt-6.2-sol"},  # fork: the Sol slot's id (upstream: gpt-6.1-sol)
                    {"provider": "openrouter", "model": "deepseek/deepseek-v4-pro"},
                ],
                "aggregator": {"provider": "openrouter", "model": "anthropic/claude-opus-4.8"},

                "enabled": True,
            }
        },
    },
    # Skills — external skill directories shared across tools/agents. Paths are expanded (~, ${VAR})
    # and resolved; read-only — creation goes to ~/.hermes/skills/ unless create_dir redirects it.
    "skills": {
        "external_dirs": [],   # e.g. ["~/.agents/skills", "/shared/team-skills"]
        "index_desc_limit": 60,  # skill-index description chars (60..1024); wider routes better, costs tokens
        "prompt_wording": "default",  # when to load a skill: "default" = any partial match, "calm" = a real match
        # Where skill_manage-created skills go (empty = profile-local dir). When set, new skills land here
        # AND agent-facing instructions name this path; expanded (~, ${VAR}), relative to HERMES_HOME.
        "create_dir": "",
        # In a git checkout, <root>/.hermes/skills/ and <root>/.agents/skills/ load as the highest-precedence
        # tier — ONLY if the root is in trusted_project_dirs. false = no scan, no untrusted-skills notice.
        "project_discovery": True,
        # Trusted project roots; managed by `hermes skills trust` / `untrust`.
        "trusted_project_dirs": [],
        # Skill names pinned as fully loaded in every new session (CLI, TUI, gateway, cron, API).
        # Resolved once when the agent's prompt is first built; missing/disabled names warn and
        # skip; HERMES_IGNORE_RULES suppresses the list like the other auto-injected context.
        "auto_load": [],
        # Leave folded stubs (metadata.hermes.redirect_to) out of the index; they still load by name. false = list.
        "index_hide_redirects": True,
        # Substitute ${HERMES_SKILL_DIR} / ${HERMES_SESSION_ID} in SKILL.md content.
        "template_vars": True,
        # Pre-execute !`cmd` snippets in SKILL.md, inlining stdout (dates, git state...). Off:
        # host-unapproved skill-author code; community hub installs never auto-execute (#63307).
        "inline_shell": False,
        "inline_shell_timeout": 10,  # seconds per !`cmd` snippet
        # Security-scan skills the agent writes via skill_manage. Off: the agent can run the same
        # code via terminal() ungated, so it mostly blocks prose with risky keywords. On: a
        # dangerous verdict is a tool error the agent can retry. Hub installs are always scanned.
        "guard_agent_created": False,
        # Advisory NVIDIA SkillEvaluator Tier 1 scan on `hermes skills install` (alongside the
        # enforcing built-in guard), only if `skillevaluator` is on PATH (uv tool install
        # "skillevaluator @ git+https://github.com/NVIDIA/SkillEvaluator.git"). Informational, never
        # blocking; secrets-class findings shown red. No-op without it.
        "tier1_advisory": True,
        # Approval gate for skill_manage mutations on BOTH foreground turns and the background
        # review fork. true = ALWAYS stage (SKILL.md too large for an inline prompt): /skills
        # pending, /skills diff <id>, /skills approve|reject <id>.
        "write_approval": False,
        # Audit ledger: every skill mutation appends to ~/.hermes/skills/.curator_ledger.jsonl with
        # before/after hashes (blobs under ~/.hermes/.curator_backups/blobs/); powers `hermes
        # curator ledger` / `rollback <entry-id>`. Never a gate — failures can't block (#79686).
        "ledger": True,
        # Size cap for that ledger: past it, the next append rewrites the file through the
        # unchanged-file dedup and, if still over, drops the oldest entries (0 = append-only forever).
        "ledger_max_bytes": 5 * 1024 * 1024,
        # Local BM25 skill discovery (tools/skill_search.py), on only with a literal true. search: the
        # skill_search tool. suggestions: up to 3 optional hints on each user message (never loads).
        "search": {"enabled": False},
        "suggestions": {"enabled": False},
        # One thread keeps the indexes a turn and skill_view read current; false = walk the folders each time.
        "background_refresh": True,  # agent/skills_refresh.py; false turns name_index off too
        "name_index": True,  # tools/skill_name_index.py; both apply without a restart
    },

    # Curator — background maintenance of AGENT-CREATED skills (never hub-installed): marks
    # long-unused skills stale, archives (never deletes) obsolete ones, optionally consolidates
    # overlaps via a forked aux-model agent. Inactivity-triggered from session start, no cron
    # daemon. `hermes curator status` shows the last run.
    "curator": {
        "enabled": True,
        "interval_hours": 24 * 7,  # hours between runs
        "min_idle_hours": 2,  # only run after the agent has been idle this long
        "stale_after_days": 60,  # mark "stale" after this many unused days
        "archive_after_days": 120,  # move to skills/.archive/ (recoverable) after this many
        # LLM consolidation (umbrella-building) pass. OFF = deterministic inactivity prune only, no
        # aux-model cost. `hermes curator run --consolidate` overrides once.
        "consolidate": False,
        # Also prune bundled built-ins (a suppression list stops `hermes update` restoring them);
        # hub-installed skills are NEVER pruned. OFF by default: shipped skills vanishing from
        # `skills_list` because nobody loaded them for 30 days surprised people (57 gone in one
        # startup tick). true = built-ins age out like agent-created skills.
        "prune_builtins": False,
        # TTL purge of skills/.archive/: 0 = never; > 0 lets the explicit `hermes curator purge`
        # delete older archived skills (never automatic; logged in the ledger).
        "archive_ttl_days": 0,
        # Before a consolidation pass (the only one that rewrites skill content in place), snapshot
        # ~/.hermes/skills/ to ~/.hermes/skills/.curator_backups/<utc-iso>/skills.tar.gz (`hermes curator
        # rollback`). The prune-only pass just moves directories into .archive/ and takes none.
        "backup": {
            "enabled": True,
            "keep": 2,  # retain last N regular snapshots
        },
    # ── FORK-ONLY knobs (parity merge 2026-08-07) ─────────────────────────
    # Re-homed here from hermes_cli/config.py when upstream extracted
    # DEFAULT_CONFIG into this module. Fork-owned; keep on future syncs.
        # Bring the git-backed shared skills tree (skills-shared/, registered
        # via skills.external_dirs) into curator scope. OFF by default — a
        # fresh install must never start rewriting the shared tree silently.
        # When on, shared skills join the candidate list and become
        # write-eligible under a hard git safety contract: an fcntl
        # .curator.lock for the whole shared pass, a pre-mutation snapshot,
        # a clean `git status` precheck, and one explicit-pathspec commit
        # per run tagged `curator:` (revertable). Bundled and hub-installed
        # skills remain NEVER-touchable regardless of this flag.
        "include_shared_dirs": False,
        # Optional allowlist narrowing include_shared_dirs. Empty = every
        # skills-shared/<group>/ is eligible; a non-empty list of group
        # names (e.g. [smart-home, devops]) restricts scope to those.
        "shared_dirs": [],
        # Oversized-skill split threshold (KB). 0 disables. When > 0, any
        # in-scope SKILL.md larger than this is deterministically split into
        # references/*.md + a lean pointer SKILL.md — content-preserving,
        # reversible (references/.split-manifest.json records the carve
        # map), and independent of `consolidate` (fires even when the LLM
        # pass is off). Set to 100 to keep SKILL.md under the 100 KB
        # skill_manage patch cap.
        "split_over_kb": 0,
    },
    # IANA timezone (e.g. "Asia/Kolkata", "America/New_York"). Empty = server-local time.
    "timezone": "",

    "slack": {
        "require_mention": True,  # require @mention to respond in channels
        "free_response_channels": "",  # comma-separated channel IDs answered without mention
        "allowed_channels": "",  # if set, ONLY respond in these channel IDs (whitelist)
        "require_mention_channels": "",  # channel IDs where @mention is ALWAYS required
        # Ignore messages whose first token @mentions another user unless the bot is also mentioned.
        # Env: SLACK_IGNORE_OTHER_USER_MENTIONS.
        "ignore_other_user_mentions": False,
        "thread_require_mention": False,  # require @mention in thread replies too
        "channel_prompts": {},  # per-channel ephemeral system prompts
    },

    "discord": {
        "require_mention": True,  # require @mention to respond in server channels
        "free_response_channels": "",  # comma-separated channel IDs answered without mention
        "allowed_channels": "",  # if set, ONLY respond in these channel IDs (whitelist)
        "auto_thread": True,  # auto-create threads on @mention in channels (like Slack)
        # Free-response channels reply inline by default; true also gives each top-level
        # message in them its own thread (still mention-free). Env: DISCORD_FREE_RESPONSE_AUTO_THREAD.
        "free_response_auto_thread": False,
        "thread_require_mention": False,  # require @mention in threads too (multi-bot threads)
        # Bot authors must type @thisbot to trigger a reply; Discord reply pings alone do not count.
        # Set False only for trusted legacy relays. Humans are unaffected.
        "bots_require_inline_mention": True,
        # Prepend recent channel scrollback when triggered (recovers messages gated out by
        # require_mention); limit = max messages scanned.
        "history_backfill": True,
        "history_backfill_limit": 50,
        # Replay messages missed while offline, after reconnect/startup.
        "missed_message_backfill": {
            "enabled": False,
            "channels": "",  # comma-separated channel IDs; empty uses free_response_channels
            "window_seconds": 21600,  # only inspect messages from the last 6 hours
            "limit": 100,  # global cap on messages scanned per reconnect
            "max_dispatches": 10,  # cap on recovered messages dispatched per reconnect
            "max_attempts": 3,  # lifetime re-dispatch cap for one message, whatever its outcome
        },
        "reactions": True,  # add 👀/✅/❌ reactions to messages during processing
        # Buttons under a clarify(wait=false) question; False = the owner types the answer.
        "ask_buttons": True,
        # The only user id whose tap counts. Empty = the person the turn answers, which leaves
        # turns started by cron or another bot without buttons.
        "ask_owner_id": "",
        # Gateway transport health probe: inspects the WebSocket's ready/open/heartbeat state (never
        # REST) as proof events still arrive. Any value 0 disables it.
        # Native slash-menu scope for THIS bot: "all" (default) | "none" | list of
        # names (e.g. ["status", "stop"]). "none" registers nothing and deletes this
        # app's existing global + guild commands on every connect, so a second bot
        # in a guild adds zero "/" picker entries; "!status" text still works.
        "slash_commands": "all",
        "websocket_liveness_interval_seconds": 15,
        "websocket_liveness_failure_threshold": 2,
        "websocket_heartbeat_ack_max_age_seconds": 60,
        "websocket_max_latency_seconds": 30,
        # Dispatch-side dimension: a socket that ACKs heartbeats but delivers no events for this
        # long is treated as deaf. 4 h absorbs a quiet server overnight; 0 disables it.
        "websocket_event_max_silence_seconds": 14400,
        # per-channel ephemeral system prompts (forum parents apply to child threads)
        "channel_prompts": {},
        # Opt-in DM role auth: DISCORD_ALLOWED_ROLES normally authorizes guild messages only (DMs
        # need DISCORD_ALLOWED_USERS). A guild ID here also authorizes DMs from that guild's members
        # holding the allowed role. Unset / "" / 0 = off.
        # See #12136.
        "dm_role_auth_guild": "",
        # discord / discord_admin tools: allowed actions (comma string or YAML list; empty = all,
        # subject to bot intents; unknown names dropped with a warning): list_guilds, server_info,
        # list_channels, channel_info, list_roles, member_info, search_members, fetch_messages, list_pins,
        # pin_message, unpin_message, create_thread, archive_thread, add_role, remove_role.
        "server_actions": "",
        # DEPRECATED no-op (uploads are always cached; messaging auth is the gate). Kept so existing
        # configs don't error. Env: DISCORD_ALLOW_ANY_ATTACHMENT.
        "allow_any_attachment": False,
        # Max bytes per cached attachment (held in memory while written); 0 = no cap. Env:
        # DISCORD_MAX_ATTACHMENT_BYTES.
        "max_attachment_bytes": 33554432,
        # Mention allowed users on approval prompts so owners notice them in shared channels. Env:
        # DISCORD_APPROVAL_MENTIONS.
        "approval_mentions": False,
        # Voice-channel inactivity timeout (seconds); 0 = stay until `/voice leave`.
        "voice_channel_inactivity_timeout_seconds": 300,
        # Minimum seconds before force-stopping a VC playback; the adapter probes clip duration and
        # extends this floor so long TTS isn't cut off.
        "voice_playback_timeout_seconds": 120,
        # Voice-channel software mixer (plugins/platforms/discord/voice_mixer.py): ambient
        # "thinking" bed, verbal acks and TTS OVERLAP (ambient ducked) vs stop-and-swap.
        "voice_fx": {
            "enabled": False,  # master switch for the mixer subsystem
            "ambient_enabled": True,  # play the idle "thinking" bed while tools run
            "ambient_path": "",  # custom loop audio file; "" = synthesised pad
            "ambient_gain": 0.18,  # idle bed loudness, 0.0–1.0
            "duck_gain": 0.06,  # ambient loudness while speech plays
            "speech_gain": 1.0,  # TTS / ack loudness, 0.0–1.0
            "ack_enabled": True,  # speak a short phrase before the first tool call
            "ack_phrases": [  # picked at random; [] disables phrases
                "Let me look into that.",
                "One moment.",
                "Checking on that now.",
                "Give me a sec.",
                "On it.",
            ],
        },
    },

    "whatsapp": {
        # reply_prefix: None = built-in header, "" disables; web_version: "2.3000.N" pins the WhatsApp Web build.
    },

    "telegram": {
        "reactions": False,  # add 👀/✅/❌ reactions to messages during processing
        "ask_buttons": True, "ask_owner_id": "",  # as the discord keys of these names
        "channel_prompts": {},  # per-chat/topic ephemeral system prompts (topics inherit from parent group)
        "allowed_chats": "",  # if set, ONLY respond in these group/supergroup chat IDs
        "extra": {
            # Bot API 10.1 native rich messages (tables/task lists/math). Off = legacy MarkdownV2,
            # since rich messages are hard to copy as plain text.
            "rich_messages": False,
            # rich_drafts (experimental): rich DM previews; off: Desktop/macOS overlays draft frames.
            "rich_drafts": False, "plain_drafts": False,  # plain: raw previews that only grow
            # CJK stays on legacy MarkdownV2 (Telegram Desktop/macOS garbles rich CJK, #47653);
            # set True on an unaffected client to get native rich tables for CJK.
            "allow_cjk_rich_messages": False,
            "dm_topic_auto_transfer": False,  # /topic mode: root-DM message opens a fresh topic
        },
    },

    "mattermost": {
        "require_mention": True,  # require @mention to respond in channels
        "free_response_channels": "",  # comma-separated channel IDs answered without mention
        "allowed_channels": "",  # if set, ONLY respond in these channel IDs (whitelist)
        "channel_prompts": {},  # per-channel ephemeral system prompts
    },

    "matrix": {
        "require_mention": True,  # require @mention to respond in rooms
        "free_response_rooms": "",  # comma-separated room IDs answered without mention
        "allowed_rooms": "",  # if set, ONLY respond in these room IDs (whitelist)
    },
    # Approvals for dangerous commands.
    # mode: manual (always prompt) | smart (aux LLM auto-approves low-risk) | off (= --yolo)
    # cron_mode / single_query_mode / unattended_mode: deny | approve — what to do when a
    #   cron job, a -q session (HERMES_INTERACTIVE=1 but nobody to answer), an unattended platform
    #   (webhook, msgraph_webhook, api_server) or a Kanban/process/delegation wake turn hits one. deny
    #   blocks instantly (and, except a person's own -q, refuses gh pr merge, gh api writes, a push to main) instead of
    #   waiting out the timeout and failing closed.
    # timeout: seconds before an unanswered prompt fails closed (CLI and gateway). 60s
    #   proved too tight for Telegram/Discord push notifications, hence 300.
    "approvals": {
        # single_query_mode — what to do when a single-query (-q) session hits a dangerous command. -q runs
        # export HERMES_INTERACTIVE=1 (for interactive sudo prompts) but have NO user waiting to answer
        # approval prompts — an unanswered prompt just waits the full timeout then fails closed, so the
        # agent is forced to work around the block (often via execute_code). This setting makes that intent
        # explicit: deny    — block the command and let the agent find another way (default, safe; mirrors
        # cron_mode deny) approve — auto-approve all dangerous commands in single-query mode These surfaces
        # bind a session platform like chat gateways do, but have no send_exec_approval and no /approve
        # channel — a pending approval there just blocks for the full timeout with nobody to answer (#37284,
        # #87509): deny    — block the command instantly and let the agent find another way (default, safe;
        # mirrors cron_mode deny) approve — auto-approve all dangerous commands on unattended platforms
        "mode": "smart",
        "timeout": 300,
        "discord_prompt_timeout": 300,  # Discord buttons stay clickable (min 30 s, cap MAX_SAFE_TIMEOUT_S)
        "cron_mode": "deny",
        "single_query_mode": "deny",
        "unattended_mode": "deny",
        # Extra rules appended to the smart-approval guardian's SYSTEM prompt, e.g. "Always ESCALATE
        # commands touching /etc".
        "smart_policy": "",
        # After this many consecutive guardian DENYs, the deny message escalates to a hard-stop. Approval resets; 0 off.
        "denial_breaker_threshold": 3,
        # Case-insensitive fnmatch globs against terminal commands; a match blocks even under --yolo / mode=off. Quote in
        # YAML when starting with * or containing {}/!/: e.g. "git push --force*". `tools`: per-tool policy
        # {name-or-glob[(arg=glob)]: deny|ask|allow}; strictest wins. Grants cover exact arguments only (security.md).
        "deny": [], "tools": {},
        # Who may answer a chat approval/slash confirm/clarify: ["*"] any admitted member; [] requester + admins (+ ids).
        "approvers": ["*"],
        "approvers_only": False,  # opt-in: exec approvals need a listed approver/admin, never just the requester (peer bot)
        "shared_chat_always": True,  # false: no Always on shared-chat exec approvals with narrowed approvers (session tier)
        # /reload mcp confirms before rebuilding the MCP tool set (it invalidates the prompt cache). "Always Approve" → false.
        "mcp_reload_confirm": True,
        # /clear, /new, /reset, /undo confirm before discarding state (approval.slash_confirm). "Always Approve" → false; HERMES_TUI_NO_CONFIRM=1 skips the TUI modal.
        "destructive_slash_confirm": True,
    },
    # Permanently allowed dangerous command patterns (added via "always" approval).
    "command_allowlist": [],
    # User-defined quick commands that bypass the agent loop (type: exec only).
    "quick_commands": {},
    # Per-platform system-prompt hint overrides, keyed by platform name (whatsapp, slack, telegram,
    # ...). Value: {"append": text} keeps the built-in hint and appends; {"replace": text}
    # substitutes it; a bare string is shorthand for append. `replace` wins over `append` if both
    # are given.
    "platform_hints": {},
    # Plugin system. `enabled`/`disabled` (`hermes plugins enable|disable`) and `disabled_by_update` (pm.plugin_eviction:
    # plugins an update turned off, retried by later updates) are omitted so an empty default never clobbers a user's lists.
    "plugins": {
        # Deadline (seconds) for one plugin Git clone, fetch or checkout (capped at 1h).
        "clone_timeout_seconds": 300,
        # Wall-clock cap (seconds) for one in-process Python plugin hook callback; shell hooks keep
        # their own per-entry `timeout`. 0 = no cap (sync call on agent thread). Max 600.
        "hook_callback_timeout": 30,
        # Deadline (seconds) for one plugin's import + register() at load. A plugin that overruns it is
        # skipped with the reason "load timed out" and the rest keep loading; the stuck worker thread is
        # abandoned. 0 = no deadline (load inline). Max 600.
        "load_timeout_seconds": 10,
        # Plugin update-check cadence, hours (gateway tick; 0 disables checks AND auto_apply below).
        # Updates found are applied by auto_apply; `hermes plugins update <name>` applies one now
        # (catalog and tracked git plugins, scan-gated by that same pipeline).
        "auto_update_check_hours": 24,
        # Unattended apply (on: `hermes plugins auto-update on` / Desktop's Plugins tab). Same
        # scan/consent pipeline as the manual update; anything needing consent is skipped.
        # Fork (R3-2): off by default (upstream: True).
        "auto_apply": False,
        # Where third-party Python plugins run. in_process: imported into Hermes (default).
        # host: one plugin-host process per profile runs them and they reach Hermes only through
        # ctx (a crashing or hanging plugin takes down its host, which restarts; Hermes keeps
        # running). Bundled plugins stay in-process; `hermes plugins validate` says whether a
        # plugin can run in the host.
        "isolation": "in_process",
        "host": {
            # argv prefix the plugin host runs under, e.g. a sandbox runner. [] = plain subprocess.
            "launcher": [],
        },
        "mcp_tools": {},  # per-server include/exclude overrides for plugin MCP servers
    },
    # Shell-script hooks: event name (pre_tool_call, post_tool_call, pre_llm_call, subagent_stop,
    # ...) -> list of {matcher, command, timeout}. First run of a new command prompts for consent;
    # approvals persist in ~/.hermes/shell-hooks-allowlist.json. Schema + examples:
    # apps/docs/content/en/user-guide/features/hooks.md.
    # missing_hook_policy: what a hook whose script (or a tracked sibling) is ABSENT does —
    # restore_then_fail_closed | fail_closed | fail_open_and_page.
    # batch_python_hooks: `<python> <script>.py` hooks of one event fire share one interpreter start
    # (agent/shell_hooks_batch.py); false restores one process per hook.
    "hooks": {"missing_hook_policy": "restore_then_fail_closed", "batch_python_hooks": True},
    # Auto-accept shell-hook registrations without a TTY prompt (also --accept-hooks or
    # HERMES_ACCEPT_HOOKS=1). Gateway/cron/non-interactive runs need one of these to pick up
    # newly-added hooks.
    "hooks_auto_accept": False,
    # Custom personalities: {"name": "system prompt"} or {"name": {"description", "system_prompt",
    # "tone", "style"}}.
    "personalities": {},
    "auth": {  # Login policy (credentials themselves live in auth.json / .env).
        # Borrow and refresh the Codex CLI (~/.codex/auth.json) and Claude Code (~/.claude/.credentials.json)
        # logins automatically when Hermes has no usable login of its own. Their refresh tokens are single-use
        # and rotate, so two programs on one login can log each other out; set false to make Hermes use only
        # its own logins (`hermes auth add <provider>`). `hermes auth add openai-codex` still offers the import
        # interactively.
        "adopt_external_logins": True,
        # How `hermes auth add openai-codex` / `hermes model` sign in to OpenAI Codex.
        # "device_code" (default): open a URL, enter a code. "browser": authorization-code + PKCE on
        # the loopback listener http://localhost:1455/auth/callback (the redirect OpenAI registered
        # for the Codex client) — for organizations that disable the device-code grant. Falls back
        # to device code when that port is busy. `hermes auth add openai-codex --browser` opts in
        # for one login without changing this key.
        "codex_login_flow": "device_code",
    },
    "security": {  # Security: URL/private-network guards, redaction and approval presentation.
        "allow_private_urls": False,  # private IPs for web/vision/media + cloud/CDP browsers; not local/sidecar Chromium
        # CIDR blocks a local TUN proxy answers DNS with (Mihomo/Clash fake-ip, Surge enhanced).
        # Answers inside these blocks are the proxy's sentinels, not internal hosts, so the guard
        # dials them instead of rejecting them as private. Empty = normal private-address verdict.
        "fake_ip_ranges": [],
        "redact_secrets": True,
        # US SSNs and authenticator seeds (otpauth:// secrets, labelled setup keys) in redacted output
        # (t_c71c1d43, agent/redact.py). Set false to turn only these two patterns off.
        "redact_ssn_and_otp_seeds": True,
        # Payment card numbers (t_90c8b36c, agent/redact_cards.py). Tool results: mask all but the last four
        # before the result is stored or sent. User messages: the same mask on inbound text; off by default
        # (it changes what the owner typed). browser_vision: OCR the screenshot locally and refuse one that
        # shows a full card number. Set any of these false to turn that part off.
        "mask_card_numbers_tool_results": True,
        "mask_card_numbers_user_messages": False,
        # The turn text handed to external memory providers and the capture queue (t_0171c33b); the stored
        # transcript is not changed.
        "mask_card_numbers_memory_capture": True,
        # The assistant's chat reply at the send boundary (t_abd83687): last line of defence.
        "mask_card_numbers_replies": True,
        # Values scripts/op-cached-read served a session are masked in that session's assistant rows as the
        # session store WRITES them (state.db) and in gateway log lines as they are LOGGED (t_6561e4ed,
        # agent/secret_served.py). What was sent or shown on the platform is NOT changed, streamed or not.
        # Set false to turn both off.
        "redact_served_in_replies_and_logs": True,
        "browser_vision_card_ocr": True,
        # vision_analyze: the same OCR check on the image bytes before any model call (t_56a9d083).
        "image_read_card_ocr": True,
        "redact_phone_numbers": True,  # false: E.164 numbers shown in replies/chat only, never other secrets
        # Ack for unattended model overrides on a vendor-trains-on-prompts tier (startup still warns).
        "allow_data_training_tiers_noninteractive": False,
        # Human-approval presentation transport. "builtin" = CLI/TUI/gateway/ACP surfaces; a plugin
        # transport is used only when named explicitly. Transport timeout/error/invalid response
        # DENIES unless transport_fallback is "builtin". Presentation only: plugins cannot detect,
        # suppress, or auto-approve commands outside a correlated human response.
        "approval": {"transport": "builtin", "transport_fallback": "deny"},
        # Writes to agent-instruction files (AGENTS.md/CLAUDE.md/SOUL.md/.cursorrules, project-local
        # .hermes config) always need human approval, even under yolo. Extra patterns are fnmatch
        # globs on the basename (e.g. "*.mdc").
        "protected_instruction_files": True,
        "protected_instruction_extra_patterns": [],
        "website_blocklist": {"enabled": False, "domains": [], "shared_files": []},
        # IDs of supply-chain advisories the user has read and acted on; acked ones stop the startup
        # banner. Add via `hermes doctor --ack <id>`; remove by editing the list. Catalog:
        # hermes_cli/security_advisories.py.
        "acked_advisories": [],
        # Lazy-install opt-in backend packages from PyPI when a backend that needs them is first
        # enabled (e.g. `elevenlabs`). False = explicit pip installs only (air-gapped setups).
        "allow_lazy_installs": True,
        "require_https_downloads": False,  # True: PM refuses a plain-http npm mirror, even pinned
    },

    # Shared-checkout admission hold (gateway/checkout_admission.py). Off by
    # default. When several long-lived processes import ONE git checkout
    # (e.g. two gateways + a serve backend), enabling this lets an operator
    # hold new work, verify every process acknowledged and drained, and only
    # then fetch/merge -- without idle-poll races or forced interrupts.
    # Operator CLI: python -m gateway.checkout_admission --help.
    "checkout_admission": {
        "enabled": False,
        # Shared directory; empty = <git-common-dir>/checkout-admission of the
        # checkout this code runs from (the same for every consumer of it).
        "dir": "",
        # Consumer name per process kind in THIS profile, e.g.
        # {"gateway": "gateway:default", "serve": "serve:clanker"}.
        "consumers": {"gateway": "", "serve": ""},
    },

    # hermes_cli/studio_agent_pause.py, for recurring agent cron jobs. exempt_cron_jobs: ids or exact names that run during
    # a hold. hold_cron_jobs: the agent start line holds them too (the agent pause always does).
    "studio_agent_pause": {"exempt_cron_jobs": [], "hold_cron_jobs": False},

    "cron": {
        "catch_up_missed": True,  # False skips recurring misses beyond the local grace window.
        # Let cron-spawned agents use the cronjob toolset (the "cron-librarian" pattern). Off by
        # default: policy-denied in cron context to prevent unattended scheduling loops. Jobs
        # created this way are user-owned in the same flat jobs table. Interactive toolsets
        # (messaging/clarify) stay denied in cron regardless.
        "allow_agent_scheduling": False,
        # Pre-dispatch validation: before building any agent machinery, verify the provider API key
        # resolves (unless a fallback chain exists), attached skills are ready, and delivery
        # platforms are configured. Failure -> last_status=blocked_config, ONE alert, no LLM call.
        # False = fail during the run instead.
        "preflight": True,
        # Default model for cron jobs (WHAT model runs). Fire-time resolution: per-job pin >
        # cron.model > model.default (the main agent model). An unpinned job follows the main
        # model on every run; cron.model decouples the whole fleet from chat. "" = fall through.
        "model": "",
        # Inference provider paired with cron.model (NOT the scheduler provider below). "" = resolve
        # from global config.
        "model_provider": "",
        # Cron SCHEDULER provider (WHEN a due job fires). "" = built-in in-process 60s ticker. Name
        # an installed provider (plugins/cron_providers/<name>/ or $HERMES_HOME/plugins/ <name>/),
        # e.g. "chronos" (NAS-mediated managed cron for scale-to-zero). An unknown or unavailable
        # provider falls back to the built-in so cron never loses its trigger.
        "provider": "",
        # Chronos settings; consulted only when provider == "chronos". All non-secret — the agent
        # holds NO scheduler credentials (provision reuses the Nous Portal token).
        "chronos": {
            # NAS/portal base URL that arms/cancels one-shots and mints the inbound fire JWT (used
            # as the expected issuer).
            "portal_url": "https://portal.nousresearch.com",
            # This agent's publicly reachable base URL; NAS POSTs {callback_url}/api/cron/fire. ""
            # -> Chronos unavailable, resolver falls back to the built-in ticker.
            "callback_url": "",
            "expected_audience": "",  # Expected JWT audience (e.g. "agent:{instance_id}").
            # NAS JWKS URL for verifying the fire JWT signature. "" -> the fire endpoint refuses all
            # tokens (never an unsigned decode).
            "nas_jwks_url": "",
        },
        # Wrap delivered cron responses with a task-name header and "The agent cannot see this
        # message" footer. False = clean output.
        "wrap_response": True,
        "delivery": {  # Delivery behaviour for cron output sent through a live gateway adapter.
            # Mark cron deliveries FINAL so the platform pushes them (Telegram's "important" mode
            # otherwise sends with disable_notification=True and briefs look undelivered). False =
            # silent, no-push deliveries.
            "notify": True,
        },
        # Make cron deliveries CONTINUABLE (user can reply to a brief with it in context). False
        # keeps deliveries isolated to the job's session; per-job `attach_to_session` overrides.
        # Thread-capable platforms (Telegram topics, Discord/Slack threads) get a seeded thread per
        # job via create_handoff_thread; DM-only platforms mirror the brief into the target DM
        # session. Appended at a turn boundary via mirror_to_session, cached system prompt
        # untouched. User-written bare platforms address home conversations, unlike `all`
        # broadcast expansions, which do not gain mirror eligibility.
        "mirror_delivery": False,
        # Max due jobs run in parallel per tick. None/0 = unbounded (thread count only); 1 = serial.
        # Env override: HERMES_CRON_MAX_PARALLEL.
        "max_parallel_jobs": None,
        # save_job_output keeps the N most recent .md files per job; 0 or negative disables pruning
        # (for externally managed cleanup).
        "output_retention": 50,
        # Timeout (seconds) for a no-agent cron script. Env: HERMES_CRON_SCRIPT_TIMEOUT. Keep in
        # sync with cron.scheduler._DEFAULT_SCRIPT_TIMEOUT.
        # Restart catch-up window (seconds) for one-shot jobs. A one-shot whose run time fell inside a
        # gateway restart fires late on boot (with a "fired late by N min" note prepended to its
        # prompt) when it is past due by at most this much; beyond it the job is removed and a loud
        # MISSED notice is delivered. 0 = the old 120s grace only. Default 6h.
        "oneshot_catchup_s": 21600,
        # Cron script runner (`hermes cron runner`, cron/script_runner.py): when true in the process
        # home's config, the gateway hands each home's plain-script (no_agent) lane to the runner while it
        # progresses, and ticks it itself otherwise. Only a YAML boolean true enables it.
        # skew_drain_max_s: after an update the runner starts no new script and restarts once the running
        # ones have ended; past this many seconds it terminates them and re-runs each once. 0 = 120 s.
        # parent: the next runner starts the moment one begins that wait. Only a YAML boolean false turns
        # this off, from the next such wait on (hermes_cli/cron_runner_parent.py); the gateway fills in.
        "script_runner": {"enabled": False, "skew_drain_max_s": 7200, "parent": True},
        "script_timeout_seconds": 3600,
        # Timeout (seconds) for SessionDB() init inside cron jobs: state.db open/migrate has no
        # timeout of its own against a wedged sqlite3.connect, and an unbounded hang wedges the
        # job's dispatch guard forever. Env: HERMES_CRON_SESSION_DB_TIMEOUT. 0 = unlimited.
        "session_db_timeout_seconds": 10,
        # Timeout (seconds) per media attachment send during gateway delivery; large attachments
        # (long TTS audio, big exports) need more than 30s. Env: HERMES_CRON_MEDIA_SEND_TIMEOUT.
        # Keep in sync with cron.scheduler._DEFAULT_MEDIA_SEND_TIMEOUT.
    # ── FORK-ONLY knobs (parity merge 2026-08-07) ─────────────────────────
    # Re-homed here from hermes_cli/config.py when upstream extracted
    # DEFAULT_CONFIG into this module. Fork-owned; keep on future syncs.
        # Suppress the IMMEDIATE per-run failure page when a self-healing RECURRING job fails on a
        # TRANSIENT provider-capacity/rate-limit/timeout blip (e.g. the Claude sub relay returns 503
        # "no eligible sub" when the subscription pool is momentarily capped). The run is still
        # recorded (last_status reflects the error, output is saved) and the separate
        # consecutive-sample monitor still pages loud when the condition persists — this only
        # silences the single-blip chat noise from a job that re-fires on its own schedule. One-shot
        # jobs are never suppressed (their only signal is that one delivery). Set false to restore
        # the old page-on-every-transient-failure behavior.
        "suppress_transient_failure_page": True,
        # Deliver target (deliver grammar, e.g. "discord:<logs channel id>") for the "run was cut
        # short by a gateway restart" notice of a RECURRING job, which simply re-runs on schedule.
        # "" = the job's failure lane (failure_deliver, else deliver). Real failures are never
        # rerouted; one-shots, finite repeat.times jobs and failure-lane=local jobs keep their own lane.
        "interrupt_deliver": "",
        "fallback_alert_deliver": "",  # where "ran on a fallback model" alerts go; "" = built-in; a job's own wins
        # Fallback lanes a NEW job on a claude-a* lane gets when it names none; [] = its own lane only.
        "a_lane_fallback_providers": ["claude-dtlr", "claude-btpr"],
        "media_send_timeout_seconds": 300,
        # Managed systemd gateway with no user session (containers, no linger): false runs
        # cron jobs as a direct external subprocess (warns once; no cgroup isolation), true
        # fails closed with the enable-linger remedy. Kanban always requires a scope.
        "require_restart_safe_scope": False,
        # A job failing with the SAME error alerts once, then stays silent for this many hours
        # before one reminder ping (the run is still recorded; `hermes cron incidents` shows it).
        # A green run or a different error alerts again immediately; `hermes cron incidents ack`
        # silences a signature for good. 0 = re-alert on every failing run. Keep in sync with
        # cron.scheduler.DEFAULT_FAILURE_REPEAT_ALERT_HOURS.
        "failure_repeat_alert_hours": 6,
    },
    # Copy-on-write checkouts from a per-host template (hermes_cli/worktree_cache.py; spec
    # hermes-content plans/fleet-worktree-cache). OFF: every creator runs plain git. ``scopes``
    # turns it on per creator: dispatcher_worktree, kanban_clone, port_clone, manual,
    # deploy_selftest, script:<name>. Read per create, so no restart is needed.
    "worktree_cache": {
        "enabled": False,
        "scopes": [],
        "repos": [
            "ANG-Ventures/hermes-home", "ANG-Ventures/hermes-agent", "ANG-Ventures/hermes-skills",
            "ANG-Ventures/hermes-content", "ANG-Ventures/pipecat-house-voice", "ANG-Ventures/prism-router",
        ],
        "max_lag_s": 900,
        "max_diff_files": 2000,
        # Extra templates roots, one per volume checkouts land on (absolute dirs; host root
        # config). A create uses the root on its destination's volume, else
        # <kanban.workspaces_root>/.templates; refresh keeps a template in every root.
        "templates_roots": [],
    },
    # Typed records (hermes_cli/record_switch.py): off | shadow | on, quoted (YAML reads a bare on as true: off here). In the board owner's (root) config.yaml: off writes nothing; shadow writes rows, a failed row never fails the board write; on: it does. prs, reviews, decisions: always written, the switch is for the readers.
    # delegation_units, executions, turn_facts, cron_occurrences: each profile's own; executions is read once per process (a change waits for a restart).
    # conversations: the root config.yaml too, rows in gateway/conversations.db; card_homes: the root config.yaml too, needs conversations, never fails the board write
    # attrs, placement, waits: always on, a value here changes nothing (record_switch.RETIRED). One key per line, A to Z, so two PRs that each add a key merge without a conflict.
    "records": {
        "actors": "off",
        "attrs": "on",
        "board_refs": "off",
        "card_homes": "off",
        "changes": "off",
        "close": "off",
        "conversations": "off",
        "conversation_address": "off",
        "cron_occurrences": "off",
        "decisions": "off",
        "delegation_units": "off",
        "executions": "off",
        "holds": "off",
        "landing": "off",
        "links": "off",
        "mandatory_writes": "on",  # break-glass for prs, reviews, decisions: "shadow" = a failed row is only logged
        "message_origin": "off",
        "owed_wakes": "off",
        "placement": "on",
        "prs": "off",
        "reviews": "off",
        "run_workers": "off",
        "turn_facts": "off",
        "waits": "on",
        "workspaces": "off",
    },
    # Kanban multi-agent coordination. The dispatcher ticks every N seconds, reclaims stale claims,
    # promotes dependency-satisfied todos to ready, and fires `hermes -p <assignee> chat -q ...` per
    # claimable task. Run ONE dispatcher per profile; two on the same kanban.db race for claims.
    "kanban": {
        # Auto-subscribe the originating gateway/TUI session to completion + block events when
        # kanban_create is called from a session with a persistent delivery channel. Disable for
        # profiles that prefer explicit kanban_notify-subscribe calls per task.
        # Undated Apollo todos: remind the oldest quiet cards first.
        "apollo_idle_wake": True,
        "apollo_idle_wake_per_tick": 3, "apollo_idle_wake_per_day": 12,
        "workspaces_root": None,
        "workspaces_root_require_mount": False,
        "clone_skills_shared": True, "clone_browsers": True,  # `kanban clone` of hermes-home also places these two repos
        "studio_pin_requires_reason": "notice",
        # Let the dispatcher itself clear a scratch card stranded by mount
        # loss (persisted path gone, root mounted + writable again) when the
        # lost tree provably held nothing: no worker ever spawned into it, or
        # a survivor pointer records its work on a remote. Off by default;
        # the manual verb is ``hermes kanban workspace reset --all-stranded``.
        "workspaces_auto_unstrand": False,
        "auto_subscribe_on_create": True,
        # Poll and deliver Kanban subscriptions from this gateway. Disable on profiles that do
        # not own notification subscriptions to avoid an idle five-second board probe.
        "notify_in_gateway": True,
        # Run the dispatcher inside the gateway process (~300µs per idle tick). False only if you
        # run it as a separate unit or don't want the gateway spawning workers.
        "dispatch_in_gateway": True,
        # The dispatcher leader holds one idle read-only connection on every live board so other
        # openers do not rebuild the board's -shm on disk (t_1460fa32). Env off switch:
        # HERMES_KANBAN_BOARD_ANCHOR=0. Read when the dispatcher takes its lock. Live switches, read
        # every pass with no restart: ~/.hermes/kanban/board-anchor.off (drop every held
        # connection) and ~/.hermes/kanban/board-anchor-checkpoint.off (no -wal checkpoints).
        "board_anchor": True,
        # Auto-claim tasks in the review column and spawn the assigned profile with the bundled
        # sdlc-review skill. Disable where every review is done manually from the dashboard.
        "review_dispatch": True,
        "dispatch_interval_seconds": 60,  # lower = snappier pickup; higher = less SQL pressure
        "orphan_sweep_shared_scan": True,  # boards share one process-list walk; False: one walk each
        # Auto-block after this many consecutive non-success attempts (spawn_failed, timed_out,
        # crashed) for the same task/profile. Reassignment resets the streak.
        "failure_limit": 2,
        # Worker stdout/stderr log rotation at spawn time (2 MiB + one backup). Raise to keep more
        # early failure evidence from long-running workers.
        # Quota releases are not task failures. Defer the next attempt this long.
        "rate_limit_cooldown_seconds": 300,
        # Case-insensitive substrings that may not be used for Kanban workers
        # without a logged flagship override. None uses model_policy's shared
        # FLAGSHIP_MODEL_SUBSTRINGS; a non-empty list replaces that default.
        "banned_worker_model_substrings": None,
        # Standing per-profile flagship grants: {profile: "<reason>"}. Admits
        # ONLY that profile's resolved model.default route (no pin, no lane)
        # without --allow-flagship, so a no_agent cron can dispatch it. Set by
        # the operator in the root config, e.g. tiresias: Ace D1 (Fable).
        "flagship_profile_allowances": {},
        # Optional provider -> health URL admission probes; disabled by default.
        "provider_health_probes": {},
        # Implicit pre-spawn probe per claude relay FAMILY (used when
        # provider_health_probes has no explicit entry). claude-apr / -bpr are
        # held while their OWN relay reports fewer than
        # provider_health_min_eligible eligible seats; a pin to one
        # subscription seat (claude-apx-N, -bpx-N, -alx-N, ...) is held only when
        # that sub ("local" for N=0, else "sub-vps-N") is listed exhausted /
        # capped_quota by its relay (a-family -> apr, others -> bpr).
        # Unreachable/malformed probe fails OPEN. A partial map overrides only
        # the named family; "" disables that family.
        "pool_health_urls": {
            "claude-apr": "http://127.0.0.1:18810/health",
            "claude-bpr": "http://127.0.0.1:18811/health",
        },
        # A pinned sub its relay does not list is judged on its own box: GET <usage-registry
        # bridge_route_base_url>/health and hold while a usage_limits window (five_hour /
        # seven_day) reports "rejected" and has not reset. Unreachable/unregistered fails OPEN.
        "pool_box_health": True,
        # Per-pool circuit: this many rate_limited run closes on ONE pool within
        # 10 min hold that pool's spawns for 10 min (one #logs line per trip).
        # Non-pool providers never count. 0 disables.
        "rate_limit_trip": 5,
        # After a worker refuses its route because the provider's credential is
        # rate limited (worker_route_pin_refused rate_limited=true, e.g. "Codex
        # credential is in cooldown"), treat that provider as capped for this
        # many seconds: no spawn and no fallback rung onto it. 0 disables.
        "credential_cooldown_seconds": 1800,
        # CPU scheduling priority for dispatcher-spawned worker gateways, and
        # therefore for everything they spawn (terminal-tool children inherit
        # niceness). "background" (default) runs each worker at nice 19 — and,
        # on Linux, SCHED_IDLE — so batch worker load can never outbid a
        # resident gateway on the same host for CPU. This is a floor on
        # interactive responsiveness, not a throughput cap: an otherwise idle
        # machine still gives workers the whole CPU. Set "normal" to opt out
        # and leave workers at the dispatcher's inherited priority.
        # On macOS "background" also clamps the worker tree to utility QoS
        # (exec-form `taskpolicy -c utility`: lower CPU class AND disk I/O
        # tier than an Interactive gateway); "idle" uses darwin background
        # (`taskpolicy -b`: E-cores only, heavy I/O throttle — the gateway
        # always wins, but worker throughput drops sharply under load).
        # (2026-09-20: a worker's runaway busy-loops drove the host to load
        # 538/32 cores and starved the resident gateway's event loop into two
        # watchdog hard-exits and a 12-minute boot.)
        # Default "normal" since 2026-10-19 (Ace 21:52: the dev pipeline,
        # kanban workers included, is first-class on all cores): no nice, no
        # QoS clamp. "background"/"idle" are opt-in per host; admission
        # (dispatch_load_gate) is the lever against a slow gateway.
        "worker_cpu_priority": "normal",
        # Loop of a card with no `loop:` line: "studio" = this host, "host" = its pool host if green (kanban_loop_host.py).
        "worker_loop_default": "studio",
        # With "host": minutes from a host's refusal of a card's loop to a loop here.
        "loop_host_fallback_minutes": 10,
        # Process bounds for worker trees (t_368e9873). A scratch bench that re-spawned itself 18,818 times on
        # 2026-10-01 filled the uid's process table (10,340 / 10,666) and every fork on the host failed.
        # worker_nproc_limit: RLIMIT_NPROC for the worker tree. It counts the whole uid, so "auto" (75% of the inherited
        # limit, 8,000 on macOS default 10,666) keeps 25% of slots for gateways and launchd jobs. Healthy uid totals
        # measured p99 1,815, max 5,516. 0 = off.
        "worker_nproc_limit": "auto",
        # worker_max_procs_per_run: a running worker whose tree (session + env-tagged escapees) exceeds this is
        # terminated, reaped and blocked capability on the next dispatcher tick. 256 = 3 x measured p99 (74) of live
        # per-run tree sizes, rounded up. 0 = off; minimum 32.
        "worker_max_procs_per_run": 256,
        # Worker stdout/stderr logs rotate at spawn time. Defaults preserve the historical 2 MiB + one-backup behavior;
        # long-running workers can raise these to keep more early failure evidence.
        "worker_log_rotate_bytes": 2 * 1024 * 1024,
        "worker_log_backup_count": 1,
        # Profile for the root/orchestration task after Triage decomposition; "" = default profile.
        # Does not control the decomposer LLM path (see auxiliary.kanban_decomposer).
        "orchestrator_profile": "",
        # Both from the root config, at spawn. The "Orchestrator mode" block of the worker prompt goes only to a card that decomposes:
        # assigned to orchestrator_profile, loading skill kanban-orchestrator, or saying decompose / decomposition; false = to every
        # worker. closed_loadout: the card line `loadout: closed` gives a cut-down start (kanban_worker_loadout.py); false = ignored.
        "orchestrator_guidance_gate": True, "closed_loadout": True,
        # Assignee when the orchestrator can't match one to an installed profile; "" = default
        # profile. A task never ends up with assignee=None.
        "default_assignee": "",
        # Global cap: positive int = the HOST never has more than N tasks 'running' across all
        # boards and both dispatch lanes. None = ~MemTotal / 512 MiB clamped to [2, 8]; where
        # MemTotal is unreadable (macOS/Windows) None means no cap.
        # Global concurrency cap (#33488): when set to a positive int, the HOST never has more than N tasks
        # in 'running' at once — counted across every active board and across both the ready and review
        # dispatch lanes (workers are OS processes sharing one machine's memory, so the cap bounds the
        # machine, not each board; OOF-30). Unset (None) means "derive from system memory" (OOF-30/OOF-77):
        # the dispatcher caps concurrency at roughly MemTotal / 512 MiB, clamped to [2, 8] — e.g. 2 workers
        # on a 1 GiB VM. On hosts where total memory can't be read (macOS/Windows), unset falls back to no
        # cap. Set an explicit value to override the derived default in either direction.
        "max_in_progress": None,
        # Per-profile cap: positive int = no single profile runs more than N workers even if the
        # global caps allow; blocked tasks defer to the next tick. None = no per-profile cap. Useful
        # when fan-out would saturate one profile's model/API quota/browser pool.
        # Unset (None) means "no per-profile cap" — backward-compatible with existing installs. Useful for
        # fan-out workflows that would otherwise saturate one profile's local model / API quota / browser
        # pool while leaving other profiles idle. See #21582.
        "max_in_progress_per_profile": None,
        # Per-home claim allowlist for boards shared across Hermes homes (#110995): profile names
        # this home's dispatcher may claim (list or comma-separated string). None = any existing
        # profile is claimable. Set = fail-closed (an empty list claims nothing). Every home has a
        # root profile named "default", so on a shared kanban.db every home can otherwise claim
        # default-assigned cards.
        "dispatch_profiles": None,
        # Auto-run the decomposer on Triage tasks every tick. False = manual via `hermes kanban
        # decompose <id>` or the dashboard's Decompose button.
        # Per-tick spawn cap for the dispatcher (gateway tick and
        # `kanban dispatch`; the CLI --max flag wins over it). None = no cap.
        "max_spawn": None,
        # dispatch_load_gate (below): the spawn gate. Every tick admits by
        # admission.admit_class("kanban") over this host's measured sample
        # (cpu_busy, memory, procs, PSI); load1 is never read (t_b20850d2).
        # See kanban_load_gate.py.
        # Worker pool (KWLB v0.1): while the Studio gate is spilling/paused
        # (or a ready card pins host:<id>), portable cards spawn with their
        # terminal + file tools on a fleet host over ssh. Hosts come from
        # <kanban_home>/fleet/fleet-roles.json (role kanban-worker) + the
        # kanban-pool.json sidecar, not from config. enabled: false = no pool
        # plan, every card local. The old kanban.worker_hosts list is
        # retired: set next to a kanban-worker role, the pool places nothing.
        # See kanban_worker_pool.py.
        # overflow (t_7b1eca07): true = in the admitting band too, a portable
        # card that finds no local slot is placed on the pool (the pool is
        # planned whenever a card is ready); false = remote pins only while
        # admitting (KWLB v0.1 PRD 5.2.5).
        "worker_pool": {"enabled": True, "overflow": True},
        # Login whose uid runs a LOCAL worker's terminal + file tools (over
        # ssh <user>@localhost, the worker-pool placement path). None/"" or
        # the dispatcher's own login = the dispatcher's uid (today). Read per
        # spawn, so a flip and its rollback are one edit. Q8 (a), t_405acdf0.
        "local_worker_uid": None,
        # Browser Sandboxes s7 join (P1-4b, t_2828292d): true = a ready card whose browser gate verdict is a
        # ``browser:ephemeral`` lease on another host (ci-box for an ace-ai worker) gets that lease from
        # hermes-home scripts/browsers/dispatch_relay.py at spawn, into the worker's BROWSER_LEASE_* env only.
        # false = every lease plan waits ``browser_join_off``. Read per tick from the ROOT config.
        "browser_join": False,
        # Browser Sandboxes registry the dispatcher's browser gate reads per tick (t_458bbb42): the SAME host-local
        # file browserd reads. None = this OS's default (/usr/local/etc/browsers/browser-hosts.json on darwin,
        # /opt/browsers/browser-hosts.json on linux); neither present = the repo seed fleet/browser-hosts.json
        # (committed mode off), logged once per process as browser_registry_fallback.
        "browser_hosts_file": None,
        # Placement PRD Phase 1b (t_1e4b9684): read_signal true = the pool probe
        # also reads each host's host-pressure.json (same ssh round-trip); its
        # band.kanban is admit_class's verdict (t_5d7e7171, no streak), warm
        # hosts are picked last by projected load, and kanban's placements are written to
        # <root>/var/placement/host-reservations.kanban.json. false = KWLB v0.1.
        # kanban.placement.capabilities (t_8c474c2e, Fleet Work Placement
        # Phase 1): off | warn | enforce, read per tick from the ROOT
        # config.yaml only, never merged from here (absent = warn). enforce
        # acts on capabilities_enforce [browser-session, screen] (the rest warn)
        # and only while fleet/skill-host-requires.json is the verified output
        # of `fleet-host capabilities --sync` (generated_by + source_hash);
        # a hand-written index runs warn. Absent host-capabilities.json = off.
        # See hermes_cli/kanban_host_capabilities.py.
        # kanban.placement.body_requires_mode (t_640a4ea0, read per tick from
        # the ROOT config): advisory (absent) = a body-sniffed capability no
        # host may serve never holds the card (event requires_body_ignored);
        # enforce = it holds at host=none as before. A `requires:` line always
        # enforces; a host=none hold past one tick gets ONE card comment.
        # route_first (t_7133e03d, read per tick): every ready row is routed
        # and every held row gets a placement_wait, including rows a total
        # gate or an exhausted budget holds; false restores the silent early
        # returns and the old one-shot gate line.
        # default (Control-Plane Protection spec v0.3 §3.1, t_667f1f6a; read
        # per tick, no restart): remote = every portable card is offered to
        # the worker pool first and spawns on this host only as the last
        # resort after the pool refused it (no cap: the load gate is the only
        # local limit); local = today's local-first order. Kill switch: local.
        "placement": {"read_signal": True, "route_first": True, "default": "local",
                      # allocd (Router Core Card B1, t_4187c8f1; read per tick): off | shadow | on.
                      # off = the in-process scorer, allocd never consulted. shadow = allocd also
                      # scores each unpinned pool take (nothing booked), the in-process pick acts,
                      # and <root>/var/alloc/shadow/kanban.jsonl gets one line per decision
                      # (promotion gate: n >= 50 answered, 0 disagreements). on = alloc_client.admit
                      # picks and books; release/renew go through alloc_client.
                      "allocd": "off",
                      # studio_capability_only (t_9965b8d5; read per tick from the ROOT config): the Studio runs a
                      # card only for a named Studio-only capability; files / a worktree are carried or ported,
                      # else the card waits (studio_capability_only:<rule>); a pool refusal waits, never a
                      # Studio last resort. Active only while allocation-policy makes the Studio last resort
                      # and the capability map reads. false = the behaviour before t_9965b8d5 (kill switch).
                      "studio_capability_only": True,
                      # prose_pins_advisory (t_c82eded0; read per tick from the ROOT config): a Studio need read
                      # from card PROSE (CARD_NEEDS / studio_needs, the legacy body list, a capability sniffed from
                      # the body or inferred from a skill NAMED in the body) never holds a card on the Studio; it
                      # is recorded as the placement event's `advisory` plus one card comment, and the card starts
                      # on a pool host; a CARD_NEEDS word only prefers the pool hosts that have what it names. A
                      # `requires:` line, an attached skill or a structural fact still holds it. false = the old hold.
                      "prose_pins_advisory": True,
                      # capability_block_excludes_host (t_ab345afe; ROOT config, read per tick): when a card's
                      # last run blocked kind=capability on pool host H, its next unpinned placement skips H (by
                      # policy and by continuity) and waits capability_host_excluded when no other host takes
                      # it. A host: pin or `kanban admit --host` still wins. false = the behaviour before t_ab345afe (kill switch).
                      "capability_block_excludes_host": True,
                      # studio_default_deny (t_062a5948; ROOT config, read per tick): on top of the rule above, a
                      # Studio-only capability also needs to be in `allow` or carry a live operator override
                      # (`hermes kanban studio-override`), else the card waits studio_default_deny:<cap>.
                      # Operator-assignee and no_worker cards are exempt. Default off; the operator arms it.
                      "studio_default_deny": {"enabled": False, "allow": []}},
        # Admission predicate of the shared placement scorer and unified_filter (t_da6f84f7): legacy = the
        # static scorer; utilization = hermes_cli/fleet_placement/admission.py over the host's measured sample.
        # The spawn gate (dispatch_load_gate) is utilization-only whatever this says (t_b20850d2).
        "admission": "legacy",
        # A tick hands the board's dispatch lock back while it resolves workspaces and spawns, so
        # `kanban admit` / a second dispatcher are not locked out for minutes (t_f60f502f). false =
        # the tick holds the lock for its whole run, as before.
        "dispatch": {"narrow_lock": True},
        "dispatch_load_gate": {
            "enabled": True,
            # A spawn younger than ramp_seconds is a lease candidate (admission settles it after
            # DEFAULT_SETTLE_S); max_spawn_per_tick paces one tick, it is not capacity.
            "ramp_seconds": 600,
            "max_spawn_per_tick": 4,
            # t_b660edb6: pause spawns (state proc_paused, #alerts page) at
            # proc_pause_fraction of this uid's process limit (RLIMIT_NPROC,
            # or proc_limit when set); resume below proc_resume_fraction.
            # At the limit every fork() fails with EAGAIN.
            "proc_pause_fraction": 0.80,
            "proc_resume_fraction": 0.65,
            "proc_limit": None,
        },
        # Reviewer↔implementer round cap. A "round" is one changes_requested
        # verdict; once a card has collected this many, the next request for
        # review does NOT re-spawn the reviewer — the card is blocked
        # (needs_input) for the orchestrator/human to take over. 0 disables.
        "max_review_rounds": 3,
        # Needs-input pager (t_c8ca40b4): a card blocked needs_input with
        # priority >= 100, or whose origin: line names a Discord channel id,
        # pages that channel once per (card, reason) and re-pages every 2 h
        # while it waits; a block that woke a session pages at 20 min. Per card:
        # `hermes kanban edit <id> --no-page`.
        "needs_input_pager": True,
        # Also page a card parked as `dependency` on a parent that is blocked.
        "needs_input_pager_dependency": False,
        # Per-row kill switches for boomerang wake disposition rows, on top of the
        # state/boomerang-wake.disabled stop file (t_6e9f48cc, t_7be18632).
        # review_all_answered: an own-repo review handback whose text answers every
        # open Prism key forks a child to post the lines, coverage and enqueue.
        # review_deadman: a review-deadman tier-1 event on a boomerang-wake card
        # forks a child for the attended read (why-waits comment or surface);
        # false = the owner-wake delivers it as a plain turn (t_1e0ffee4).
        # timer_end: the end of a parked card's timer starts a child beside the chat's own
        # wake for that timer; false = no child, only that wake (t_ab4a0ffa).
        "boomerang_wake_rows": {"review_all_answered": True, "review_deadman": True, "timer_end": True},
        # "platform:chat_id" (e.g. "discord:1480525090331561984"). When set,
        # the notifier posts done / ready-for-review / blocked lines there
        # instead of the subscriber's chat; the wake still goes to the
        # subscriber. A needs_input block on a priority >= 100 card stays put.
        # "file:<path>" (t_89bfcd1f) appends them to a local file instead, one
        # JSON line per post/digest; a relative path is under HERMES_HOME.
        # Empty = post in the subscriber's chat.
        "lifecycle_channel": "",
        # Seconds to batch lifecycle_channel lines into one digest post
        # (0 = one post per line). The wake is never delayed. 1800 since r143
        # (2026-11-11): at 0 #logs carried 1,728 single lifecycle lines in 48 h.
        "lifecycle_digest_seconds": 1800,
        # With lifecycle_channel set: "channel" (default, t_eb8c6fd7, Ace
        # 2026-10-17: receipts go to #logs) sends every done / ready-for-review
        # / blocked line to lifecycle_channel. "home" (opt-in, t_808bc8e6)
        # posts them, plus changes-requested, in the card's HOME chat (its
        # home session's origin); lifecycle_channel is then the fallback,
        # tagged [no-home] / [home-unreachable:<reason>].
        "lifecycle_route": "channel",
        # Seconds to fold home-chat lines into one post per home chat (one
        # operator batch = one line). 0 = one post per line.
        "lifecycle_home_digest_seconds": 120,
        # True (t_1ae0c35b): a needs_input / precondition block, a stuck worker, the last blocker of open
        # children going done, or a review handback whose PR is red/dirty enqueues a handoff TURN into the
        # card's owning session (when it is live in this gateway). Body line `wake: off` opts one card out.
        "wake_owner_session": True,
        # Minutes a ready card waits on the start line (`studio_load`) before its home session is woken; 0 = off.
        "studio_load_wake_minutes": 30,
        # Gateway profiles whose sessions are operator sessions (woken).
        "wake_owner_profiles": ["default", "aegis"],
        # t_4c7da648: withhold the chat line + wake for an event the receiving
        # side caused itself (its own session / operator profile closed the
        # card, or a configured closer landed it within self_window_min of the
        # operator's review_coverage APPROVE). A notify_suppressed event is
        # written on the card instead. Handbacks (review_requested, blocked,
        # changes_requested, block_loop_detected, crashed, timed_out, gave_up)
        # are never suppressed. enabled: false = kill switch.
        "notify_suppress": {
            "enabled": True,
            "kinds": ["completed", "archived"],
            "self_window_min": 30,
            "closers": ["review-card closer", "land-autopilot", "merge-pass",
                        "review-merge-pass", "kanban-review-merge-pass"],
            # t_4f6afb67 (S5): withhold the WAKE (the line still posts) for a
            # red already woken at the same (card, PR, head, red-set), a handback whose card
            # left review, the home session's own send-back/handback/block echo,
            # and a closer's stamped auto-route send-back. Receipts show in
            # `kanban show` under "Withheld notifications".
            "actionable_only": True,
        },
        # True: a worker's completion of a running card with no receipt (no
        # PR, survivor, attachment or structured metadata beyond bookkeeping)
        # is refused with reason code no_receipt (t_e21aa11c). Lint the board:
        # python -m hermes_cli.kanban_receipt --days 7
        "receipt_gate": True,
        # "all" (default): every request_review routes to review_assignee.
        # "milestone_only": the name is kept, the "[milestone]" and
        # "qa:required" markers are retired and select nothing. A card that
        # asks for review is completed in place with a review_skipped event
        # (CI is the gate), even when the worker names a reviewer profile;
        # only reviewer=human or --force bypasses it.
        # "none": no card gets a reviewer session (same bypasses).
        # A present-but-unknown/empty value fails to "none" (never "all")
        # and logs review_policy_invalid.
        "review_policy": "all",
        # Factory first (t_c341e866, Ace 2026-12-03): a new card whose body's
        # ``Repo:`` line(s) name only repos listed here is refused with a
        # pointer to Linear team FAC (skill factory-spec), unless the body
        # carries ``factory-fallback: <reason>`` (10+ chars). Worker follow-up
        # cards and ``main-red:`` / ``main-tip red:`` titles are exempt, and so
        # is a non-code card (t_99429437): a column-0 ``kind: review|measure|
        # operator`` body line, or a Review/Read/Measure/Outside read title.
        # enabled: false (or repos: []) turns it off.
        "factory_first": {"enabled": True, "repos": ["ANG-Ventures/fleet-ops-scripts"]},
        # Mint moratorium deny list (t_74e34bfc, Ace 2026-12-21): while
        # <kanban home>/state/kanban-mint-moratorium exists, only these
        # creators are refused a NEW card (exact names, or prefixes ending
        # in "*"); everyone else is admitted. <profile>/operator, the
        # operator/human names, "default" (delegate_task's spawn creator)
        # and worker follow-ups are admitted even when listed. [] denies nobody.
        # Mirrors kanban_db.MINT_MORATORIUM_DEFAULT_DENIED.
        "mint_moratorium": {"denied_creators": [
            "pager-owner-card", "live-edit-card", "fleetreview-route",
            "gh-webhook-sweep", "prism-page-card", "sendback",
            "home-autocommit", "home-reconcile-tick", "suite-flake-detect",
            "detached-run", "provision-floor", "hacr-voice-inventory-repin",
            "fleetreview-family-outage-watch",
        ]},
        # The one switch for the Linear factory intake (t_a6deca17): "open"
        # runs factory_first above; "paused" (and anything else) admits every
        # card. hermes-home publishes it to the factory poller, which starts
        # no new run while paused.
        "factory_intake": "paused",
        # Scoped board-signing grants for same-model delegate children
        # (hermes_cli/kanban_sign_grants.py): "on" lets an operator session
        # pass delegate_task(sign_grant=...) and the child sign comments under
        # it; anything else refuses every mint and every granted write.
        "sign_grants": "off",
        # Default reviewer profile for request_review. None/blank = no
        # default: a review request with no reviewer is refused rather than
        # leaving the implementer as its own reviewer.
        "review_assignee": None,
        # Machine holder for a handback whose PR is still open (t_54f4fde6): the card waits there, not on
        # review_assignee, until hermes-home's land evaluator hands it on once CI/Prism settle (or after 120 min).
        # None/blank/human:* = off: today's routing (the kill switch).
        "review_hold_assignee": None,
        # Minutes an unclaimed review card may sit before it is reported
        # stale. Non-positive/invalid values fall back to 30.
        "review_stale_minutes": 30,
        # Mutating another session's card: "refuse" (also any unknown value), or "warn": allowed, one stderr line.
        "home_guard": "refuse",
        # Claude Code, Codex, ... on the board (``hermes_tools_mcp_server --kanban-only``); False stops them.
        "external_sessions": True,
        # create / edit --body refuse a body whose Done/close line waits on a green main CI run or train
        # (hermes_cli/kanban_close_on_main.py, t_8236e5d7). "off" = the kill switch.
        "main_green_close": "refuse",
        # Status-changing events carry ``status_after``, the card's status at the end of the step
        # (hermes_cli/kanban_event_status.py, t_52958ca7). False = the off switch: payloads as before.
        "event_status_after": True,
        "auto_decompose": True,
        # Max triage tasks decomposed per tick, bounding the aux-LLM burst from a bulk load. Excess
        # defers to the next tick.
        "auto_decompose_per_tick": 3,
        # Running tasks with no heartbeat (last_heartbeat_at) for this many seconds are reclaimed to
        # ready on the next tick; a still-running local worker is terminated first. 0 = off.
        "dispatch_stale_timeout_seconds": 14400,
        # Each tick, requeue 'running' cards with broken claim bookkeeping (claim_lock or
        # claim_expires NULL with a dead worker) that TTL/crash/stale recovery can't see. False
        # keeps orphans frozen for manual forensics.
        # Wrapper heartbeats do not prove worker progress. Warn after 15 min
        # without agent progress (heartbeat ``progress_at``: API call, stream
        # chunk, tool call) and reclaim after 25 min (0 disables).
        "stall_minutes": 15,
        "stall_reclaim_minutes": 25,
        # For configured provider_health_probes, prefer a healthy fallback
        # if fewer than this many pool seats can serve the selected model.
        "provider_health_min_eligible": 1,
        # Per-tick pool admission budget: eligible relay subs * this value.
        # Pinned apx/bpx lanes each spend one sub's budget. 0 = unlimited.
        "pool_spawns_per_eligible": 2,
        # Relay-family pools (claude-apr/bpr): admit at most the relay's own
        # free turn slots (max_inflight - active_turns); an unreadable
        # /health admits none (fail closed). false = off.
        "pool_relay_capacity": True,
        # Start new worker cards on claude-duet while at least min_lapse_usd of Duet promo credit
        # lapses within 24 h (hermes_cli/kanban_duet_credit.py, t_e57b78b9). enabled: false = off.
        "duet_credit": {"enabled": False, "min_lapse_usd": 100},
        # t_c754f664: `kanban create` / `edit --body` refuse a requires: line naming words the
        # capability map does not define, and a ready card holding one wakes its home session
        # once after 30 min (hermes_cli/kanban_requires_words.py). false = both off.
        "requires_unknown_guard": True,
        # t_542759ce: `kanban create` (CLI and tool) refuses a Studio pin beside a browser need with no
        # Studio-only step named, and a bare `requires: studio-host`; override --studio-pin-ok
        # (hermes_cli/kanban_studio_browser_pin.py). false = off.
        "studio_pin_guard": True,
        # ── Fan-out brakes (2026-09-22 incident) ─────────────────────────
        # ~200 human-carded items became ~730 worked cards / ~$13K in two
        # days: dispatched workers created 310 child cards via kanban_create
        # and every one auto-dispatched, whose workers created more. The
        # split-on-new-defect rule is right; the UNBOUNDED auto-dispatch of
        # worker-created cards was the defect.
        #
        # Status a card lands in when its creator is a DISPATCHED WORKER (the
        # env marker HERMES_KANBAN_TASK, not the profile name). "triage" is
        # the one status no automation ever clears, so a human must promote
        # the card before a worker spends on it. Any VALID_STATUSES value is
        # accepted; "ready" restores the pre-brake behaviour exactly. Cards
        # created by a human/orchestrator are untouched, as are explicit
        # initial_status=blocked holds.
        "worker_created_status": "triage",
        # Rolling-window USD ceiling on a board's worker spend. Concurrency
        # caps above bound how many workers run AT ONCE; they say nothing
        # about what a long fan-out costs in total. When the board's spend in
        # the window reaches the ceiling, the dispatcher stops spawning for
        # that board (reclaim/promotion bookkeeping still runs), writes
        # <board dir>/.budget_paused.json, and pages ONCE per pause episode.
        # Spawning resumes automatically as the window rolls spend back under
        # the ceiling. Spend is measured read-only from the per-profile
        # blackbox turn ledgers; see hermes_cli/kanban_budget.py.
        "budget": {
            # null = OFF (no ceiling). A float sets the ceiling in USD.
            "usd_per_24h": None,
            # Channel the pause page names. The page itself goes out through
            # scripts/notify.py --sev warn.
            "page_channel": "#alerts",
            # Rolling window the spend is summed over.
            "window_hours": 24,
        },
    # ── FORK-ONLY knobs (parity merge 2026-08-07) ─────────────────────────
    # Re-homed here from hermes_cli/config.py when upstream extracted
    # DEFAULT_CONFIG into this module. Fork-owned; keep on future syncs.
        # Auto-subscribe the originating chat when ``hermes kanban create``
        # is run from the CLI *inside an agent session* (the gateway bridges
        # HERMES_SESSION_PLATFORM / HERMES_SESSION_CHAT_ID into terminal
        # subprocess envs). Default False: auto-subscribing every CLI call
        # was over-eager (PR #19718, reverted in #19721) because scripts and
        # cron jobs also drive the CLI. With no session identity present the
        # CLI create stays silent regardless of this knob, so enabling it
        # only affects agent-session creates that have a delivery channel.
        "cli_auto_subscribe": False,
        # Auto-subscriptions (agent tool + CLI create) wake the creating
        # session: notify+wake (Ace 2026-10-03, t_74bf5296). One waker per
        # card is enforced in the store; false = notify-only.
        "auto_subscribe_wake": True,
        "auto_subscribe_boomerang": True,  # every new card's boomerang_wake level unless set explicitly
        # {chat_id: chat_id or ""}: an AUTO subscription to a listed chat (an alert or
        # project channel) moves to the mapped chat, or is dropped when "" (t_66fed2ea).
        "auto_subscribe_redirect_chats": {},
        # Wake -> notify downgrade per EVENT under contention (t_74bf5296).
        # host_axis cpu (default): downgrade at cpu_pause (0.90) busy. host_axis
        # load1 (kill switch): the pause_above / resume_below band set HERE.
        # lane_headroom: also downgrade while the waker profile's model lane is capped.
        "wake_load_gate": {
            "enabled": True,
            "pause_above": None,
            "resume_below": None,
            "lane_headroom": True,
            "sample_seconds": 15,
        },
        # t_b7b31563 (Ace 2026-10-12 06:25): a downgraded wake for a HUMAN-owned card (human:* assignee/reviewer;
        # review_requested / blocked / block_loop_detected) waits, never dropped, until the gate clears or this many s.
        # wake_window: how long a chat's card wakes wait to leave as one; wake_queue: how long in a busy chat's queue.
        "wake_defer_ceiling_s": 1200, "wake_queue": {"fold_after": 0},
        "wake_window": {"min_wait": 0, "per_event": 0, "max_wait": 0, "quiet_first": 0, "max_cards": 12, "straight_to_chat": [],
                        "sendback_line_only": False}, "reconcile_orphans": True,
        # Notify subscriptions survive `done` (completion is reversible) and are removed on archive.
        # On boards that never archive, the notifier GC purges subscriptions for tasks done with no
        # activity for this many days so stale rows aren't scanned forever. 0 = off.
        "done_sub_retention_days": 30,
        # Per-board storage backend, ``boards.<slug>: hermes``. Read ONLY from the board owner's
        # file (kanban_home()/config.yaml) by hermes_cli/kanban_backend_setting.py; a profile's
        # own entry, a default-wide entry or an unbuilt value resolves to hermes (SQLite).
        "backend": {"boards": {}},
    },
    # Bot Mode cross-connection relay (bots/relay.py): envelopes queued by message_agent for
    # agents on other connections wait in an on-disk outbox until the Desktop drains them.
    "bot_mode": {
        # Drain-time TTL (seconds): older envelopes are NOT delivered on drain; the sender gets an
        # error reply (reason 'queued_expired') so a DM can't land hours late as a zombie. 0 = no
        # drain-time expiry (the 6h stale-artifact sweep still applies).
        "envelope_ttl_seconds": 900,
        # How long a second delivery into a busy target profile queues behind the current turn
        # before failing with a structured 'target_busy' error. Deliveries are serialized per
        # profile with a cross-process file lock.
        "turn_wait_seconds": 120,
    },
    "code_execution": {  # execute_code settings (programmatic tool calls).
        # project = run in the session cwd with the active venv/conda python so project deps and
        # relative paths resolve. strict = isolated temp dir with hermes-agent's own python
        # (sys.executable): max isolation, project deps/relative paths won't work. Env scrubbing
        # (*_API_KEY, *_TOKEN, *_SECRET, ...) and the tool whitelist apply in both modes.
        "mode": "project",
        # Session kernels are always on locally (`kernel_mode` is ignored) and remotely
        # (tools/code_kernel_remote.py; a backend that cannot spawn a kernel fails open to
        # per-call). One kernel per (session owner, mode, interpreter, cwd, tool-set) keeps state
        # across calls and turns; subagents get their own. Kernels die with the session, after
        # kernel_idle_timeout idle seconds, or by LRU eviction past max_session_kernels. A
        # timed-out/interrupted cell kills the kernel; env is frozen at spawn (reset=true after
        # changing passthrough). Tool RPC authority (approval, session, allow-list, call budget) is
        # rebound per cell — that runtime boundary is the cross-cell enforcement.
        "kernel_idle_timeout": 1800,
        "max_session_kernels": 4,
        # In-flight tool calls per local kernel from script threads; 1 = serial (kill switch). Read at spawn.
        "max_parallel_tool_calls": 4,
        "git_lane_settings": True,  # script git gets GIT_CONFIG_* useHttpPath/insteadOf/hooksPath; False = helpers only
    },
    # Tool Search replaces deferred tools in the model-facing array with the
    # tool_search / tool_describe / tool_call bridges and surfaces them on demand.
    # Working-set core tools stay eager, while the explicit ``defer`` list below
    # may include cold, event-triggered built-ins as well as plugin/MCP tools.
    "tools": {
        "tool_search": {
            # Tiered: tier 0 (no deferred tools) = everything eager; tier 1 = bridge + a
            # name+description manifest when it fits the budget (degrades to names-only); tier 2
            # (over budget even names-only, e.g. ~3,300-tool APIs) = bare bridge + a
            # one-line-per-server summary (name + tool count). "auto"|"on" = activate when at least
            # one deferred tool exists ("auto" is an alias of "on" today, reserved for a future
            # budget-gated mode; keep it the default so explicit "on"/"off" pins are unaffected).
            # "off" = pass-through, no bridge.
            "enabled": "auto",
            # Listing budget as % of the model's context length; effective budget = min(this % of
            # context, listing_max_tokens). Range 0..100.
            "threshold_pct": 5,
            # Hits per query when the model omits `limit`. Range 1..max_search_limit.
            "search_default_limit": 5,
            # Hard upper bound the model may request via `limit` (per query). Range 1..50.
            "max_search_limit": 25,
            # Catalog listing embedded in the bridge description (name + first sentence ≤60 chars,
            # grouped by server/toolset). "auto" = include when it fits (falls back to names-only,
            # then bare tier-2 bridge); "on" = same rendering, explicit intent; "off" = always the
            # bare bridge.
            "listing": "auto",
            # Absolute cap on the embedded listing in tokens (chars/4), regardless of context size.
            # Range 200..60000.
            "listing_max_tokens": 4000,
            # Tools replaced by the bridge by default. This list intentionally includes cold,
            # event-triggered built-ins; an explicit list replaces it wholesale and [] keeps every
            # tool eager. The runtime fallback in tools/deferral.py derives from this value.
            "defer": [
                "computer_use", "session_search", "image_generate",
                "todo_list", "process_manage", "cronjob_manage", "browser_vault",  # fork R6: text_to_speech stays eager
                # Desktop GUI surface (desktop_ui, project and catalog toolsets)
                "drive_preview", "gui_tour", "desktop_preview", "annotate_preview", "manage_catalog",
                "show_tip", "desktop_project", "close_terminal",
                "set_theme", "read_terminal", "read_window_below", "focus_pane",
            ],
        },
        # Remote connector discovery/lifecycle through the Nous tool gateway.
        # The flag is the user's off switch; availability additionally requires
        # the portal sign-in every managed tool gates on.
        "connectors": {"enabled": True},
    },
    "logging": {  # File logging to ~/.hermes/logs/: agent.log captures INFO+, errors.log WARNING+.
        "level": "INFO",       # minimum level for agent.log: DEBUG, INFO, WARNING
        "max_size_mb": 5,      # max size per log file before rotation
        "backup_count": 3,     # rotated backups to keep
    },
    # Remote model-catalog manifest: curated OpenRouter / Nous Portal model lists fetched from this
    # URL (falls back to the in-repo snapshot on network failure), so picker lists update without a
    # release. Served by the docs-site deploy; the raw GitHub copies follow it. Fork R6: upstream moved
    # its default to a byte-identical mirror (hermes-assets.nousresearch.com/api/model-catalog.json).
    "model_catalog": {
        "enabled": True,
        "url": "https://hermes-agent.nousresearch.com/docs/api/model-catalog.json",
        # Disk cache TTL in minutes. A /model open on an older cache sends one conditional request
        # (If-None-Match); nothing refreshes on a timer. Network failures silently use the stale
        # cache. Legacy `ttl_hours` is honoured if set.
        "ttl_minutes": 20,
        # Per-provider override URLs for self-hosted curation lists using the same schema, e.g.
        # providers: {openrouter: {url: https://example.com/my-curation.json}}.
        "providers": {},
    },
    # Per-model metadata overrides. Fields: context_window, supports_tools,
    # supports_vision, supports_reasoning, model_family. <provider>.<model_id> wins over
    # models.dev/OpenRouter/hardcoded defaults for the fields it sets (chain order in
    # agent/model_metadata.py). <provider>._default and top-level _default fill gaps ONLY for models
    # the catalog does not know, so they never clamp known models. Unknown ids start from safe
    # defaults (200K context, tools on) and get patched; supports_vision / supports_reasoning stay
    # UNKNOWN (fail-open) unless the override sets them — a context_window-only entry must not turn
    # into "text-only" and hide vision_analyze / reasoning controls (#112649). Provider keys: Hermes
    # or models.dev id; model ids match case-insensitively. Example: {"custom:my-local-vllm":
    # {"my-llava-model": {"context_window": 8192}}}
    # Semantics: 1. NOTE: an explicit model.context_length (global) and a custom_providers per-model
    # context_length are user settings at other layers and are consulted in the resolution chain order
    # documented in agent/model_metadata.py. 2. See #84482, #8731.
    "model_overrides": {},
    # models.dev registry (context windows, capabilities, pricing, modalities): fetched on startup,
    # served from cache, refreshed by a background daemon with ETag conditional GET. Override `url`
    # to point at a mirror (e.g. behind a corporate proxy).
    "models_dev": {
        "url": "",  # empty = default https://models.dev/api.json
    },

    "network": {
        # Force IPv4. With broken/unreachable IPv6, Python tries AAAA first and hangs for the full
        # TCP timeout before falling back. True skips IPv6 entirely.
        "force_ipv4": False,
    },
    # Gateway monitoring: service health + redacted operational diagnostics exported over OTLP to an
    # operator endpoint (OTEL Collector, DataDog, ...). Content-free by construction: no prompts,
    # messages, tool args/results, session history, usage analytics, audit logs, or trajectories.
    # Nothing is collected or sent until enabled with an endpoint.
    "monitoring": {
        # Stable install identifier on exported signals so operators can tell instances apart. "" =
        # mint a fresh UUID on first use; clear it to rotate. Carries no account identity.
        "install_id": "",
        "gateway_health_export": {  # Gateway health & diagnostics export.
            "enabled": False,
            "metrics_enabled": True,
            "diagnostic_events_enabled": True,
            "warning_error_events_enabled": True,
            "export_interval_seconds": 60,
            "logs_export_interval_seconds": 5,
            "resource_attributes": {
                "service.name": "hermes-gateway", "deployment.environment.name": "production"
            },
        },
        # OTLP destination. headers_env maps header names to ENVIRONMENT VARIABLE NAMES (never
        # secret values); values are read from the environment at export time.
        "export": {"otlp": {"enabled": False, "endpoint": "", "headers_env": {}}},
    },
    # Native hosted-room Discussion ceilings, shared by all members per discussion.
    # Positive integers only (no unlimited/0). Read from the root owner's config at service
    # startup for all hosted rooms; restart the owning service after changing them.
    "hosted_rooms": {
        "discussion": {
            "max_rounds": 3,
            "max_messages": 10,
        },
    },
    "gateway": {  # Gateway settings (messaging platforms: Telegram, Discord, Slack, ...).
        "unmanaged_idle_exit_seconds": 600,  # client-auto-started gateway only; 0 disables
        "api_port": 0,  # native clients' private loopback listener; 0 = ephemeral, pin it for an OS sandbox
        # Seconds a SIGTERM-interrupted agent unwinds before teardown (short: service stop budgets).
        "signal_interrupt_grace_timeout": 1,
        "service_install_choice": None,  # null | install | decline; never authorizes ordinary launch installation.
        # New-install recommendation; raw configs omitting the turn cap stay unbounded.
        "max_concurrent_turns": 8,
        # Turn slots held back for USER turns. Internal turns (post-conversation
        # memory/skill hooks, kind=internal) may occupy at most
        # max_concurrent_turns - user_turn_reserve slots, so a burst of hooks
        # can never queue a human behind them. 2 is the historical hard-coded
        # value; raise it alongside a larger max_concurrent_turns. 0 disables
        # the reserve. Clamped to [0, max_concurrent_turns - 1].
        "user_turn_reserve": 2,
        # None = unbounded boot-resume fan-out; a positive int throttles.
        "startup_resume_concurrency": None,
        # Durable delivery-obligation ledger: final responses are recorded in state.db around the platform send; a
        # gateway that died between finalize and platform ACK redelivers on next boot (ambiguous cases carry a
        # "recovered reply — may be a duplicate" marker; at-least-once). Disable to lose in-flight final responses.
        "delivery_ledger": True,
        # Fork: a chat message that arrives mid-turn goes to the in-process queue, which the /queue verbs,
        # /stop hold, steer, person-first order and restart spool act on. false moves chats to the session
        # authority's durable queue instead, which those do not see.
        "chat_queue_in_process": True,
        # Seconds the gateway waits for a single messaging platform to finish connecting during startup (and
        # on reconnect). Discord in particular can blow past the old fixed 30s when an account has many
        # slash commands to sync (#19776: 90-173 skills → ~28-31s sync). Raise this if your gateway hits
        # "discord connect timed out" / "Timeout waiting for connection to Discord" restart loops. ``0`` or
        # negative disables the timeout entirely (wait indefinitely). Bridged to
        # HERMES_GATEWAY_PLATFORM_CONNECT_TIMEOUT, which wins if set explicitly.
        "platform_connect_timeout": 30,
        # Event-loop liveness watchdog: a daemon thread probes the asyncio loop; after consecutive
        # missed probes it dumps all-thread stacks and hard-exits with the service-restart code so
        # systemd/launchd revives the process instead of leaving a wedged-but-alive zombie.
        # Set to false to disable. See #69089.
        "loop_watchdog": True,
        # Watchdog tuning (defaults mirror gateway/shutdown_watchdog.py): probe_interval = seconds
        # between probes; probe_timeout = seconds before an unprocessed probe counts as a miss;
        # max_strikes = consecutive misses before hard-exit 75 (~90-120s of sustained loop block at
        # the defaults).
        "loop_watchdog_probe_interval_s": 30.0,
        "loop_watchdog_probe_timeout_s": 10.0,
        "loop_watchdog_max_strikes": 3,
        # Debug: flag SessionDB calls made on the event loop ("warn" logs each site once, "raise" fails it).
        "sessiondb_loop_guard": "off",
        # Allow all users without allowlists (security opt-in).
        "allow_all_users": False,
        # Bot-to-bot loop guard: max_events per window before a cooldown; max_hops bot messages per exchange.
        # Fork R6: upstream ships max_hops 4 and bot_replies_expect_reply False, which end an agent-to-agent
        # exchange after 4 messages; the fork keeps the window budget as the only limit.
        "bot_loop_guard": {"enabled": True, "max_events": 20, "window_seconds": 300, "cooldown_seconds": 600, "max_hops": 1000, "bot_replies_expect_reply": True},
        # Startup-liveness watchdog: stdlib-only daemon thread armed at process entry that
        # hard-exits 75 if the loop isn't live within the deadline. Armed before config loads, so
        # run_gateway() bridges these to HERMES_STARTUP_WATCHDOG / HERMES_STARTUP_WATCHDOG_TIMEOUT_S
        # and re-arms the live handle; explicit env wins.
        "startup_watchdog": True,
        "startup_watchdog_timeout_seconds": 300,
        # Keep writing the legacy ~/.hermes/sessions/sessions.json mirror of the routing index
        # (primary copy: state.db gateway_routing table). True for external tooling and downgrade
        # safety; False stops producing the file.
        # Host-starvation classification for the loop watchdog's missed-probe
        # escalation (gateway/shutdown_watchdog.py). Exit 75 assumes a WEDGED
        # loop that a supervised restart recovers; a CPU-starved host is not a
        # wedge, and the restart contends for the same CPU — measured
        # 2026-09-20, when load 538 on 32 cores made the watchdog self-exit
        # twice and launchd relaunched into a 12-minute boot. When
        # load1 > max(liveness_starvation_load_factor * ncpu, an absolute
        # floor), the watchdog logs PHASE=liveness_starved and HOLDS instead of
        # exiting. The hold is bounded: after liveness_starvation_max_hold_s of continuous
        # starvation with no successful probe it exits 75 anyway with PHASE=liveness_starved_giveup.
        "liveness_starvation_load_factor": 2.0,
        "liveness_starvation_max_hold_s": 900.0,
        "gc_full_collection_threshold": 10,  # third gc.set_threshold value, read at start; higher = fewer all-thread stops, cycles freed later
        "object_count_interval_hours": 0,  # hours between two PHASE=object_count log lines (live objects by type), read at start; 0 = never
        "write_sessions_json": False,
        # One gateway for every profile on this host: the DEFAULT profile's gateway also connects
        # each named profile's bots (their own .env / config.yaml, per-profile secret scope) and
        # stamps the profile into session keys. This is the ONLY supported topology — there is no
        # `false` opt-out any more: an explicit `false` still parses (it is the runtime mode flag
        # every scoped code path reads) but is warned about and IGNORED for process topology, and
        # `hermes gateway migrate --multiplex` folds any per-profile fleet that is left.
        # An UNSET key is a request, not a verdict: at boot the gateway runs the migration
        # preflight and stays standalone (logging why) while a secondary still runs its own
        # gateway or a blocker exists, then converges once that is resolved.
        # TWO things DO change on a host that had pinned `false`, and neither is a process:
        #   • INGRESS — `/p/<profile>/` on the default listener goes 404 -> served
        #     (gateway/api_server.py::_resolve_request_profile, gateway/webhook.py). A host that
        #     opted out GAINS that HTTP surface; it is authenticated exactly like the default
        #     profile's, but it is new reachable surface, so audit any reverse proxy that assumed
        #     /p/ was dead.
        #   • SECRET SCOPE — eager multi-profile activation no longer consults the flag
        #     (tui_gateway/launch_profile_policy.py), so a host with a leftover servable profile
        #     dir flips eager=false/reads-open -> eager=true/fail-closed: an UNSCOPED `get_secret`
        #     now raises UnscopedSecretError, and a key that lives ONLY in the unit's
        #     `Environment=` (no .env) disappears from file-built scopes. A genuinely
        #     single-profile host never activates and is byte-identical.
        # Two profiles configuring the same bot token cannot be served together — the duplicate
        # adapter is parked; `hermes profile create --clone` therefore leaves messaging channels
        # behind unless --clone-channels is passed.
        "multiplex_profiles": True,
        # May `hermes update` fold this install onto a multiplexed default gateway by itself?
        # True (the default) keeps today's behaviour: a multi-profile install whose secondaries run
        # their own gateways is migrated automatically after an update when nothing blocks it.
        # Set to False to choose WHEN you converge, not whether: the fold is left to you to run by
        # hand (it is not an opt-out from the one-gateway-per-host model, which has none). Only the
        # AUTOMATIC path reads this: `hermes gateway migrate --multiplex` is explicit and proceeds.
        "auto_multiplex_migration": True,
        # Route inbound chats of the default profile's bots to another profile
        # (gateway/profile_routing.py): [{profile, platform, chat_id|user_id|guild_id|...}].
        # Most-specific match wins; only read by the multiplexing default gateway.
        "profile_routes": [],
        # Scale-to-zero idle TIMEOUT only. When an instance is opted in via the NAS "Labs" toggle
        # (HERMES_SCALE_TO_ZERO env stamp) AND messaging is relay-only/absent AND a wakeUrl is
        # registered, the relay transport goes dormant so the platform (e.g. Fly autostop) can
        # suspend the machine; it wakes on the wakeUrl poke. Enablement is the Labs toggle, never a
        # config key. 0/negative = default.
        "scale_to_zero": {"idle_timeout_minutes": 2},
        # Auto-resume restart-loop breaker. A supervisor-revived gateway auto-resumes the
        # SIGTERM-interrupted session; if that turn keeps triggering the kill, boots no more than
        # `max_gap_seconds` apart (floored by `window_seconds`) chain, and after `max_restarts`
        # auto-resume is SKIPPED for that boot (inbound messages still served). Gap-based chaining
        # also catches SLOW ~150s crash cycles. max_restarts=0 disables.
        "restart_loop_guard": {"max_restarts": 3, "window_seconds": 60, "max_gap_seconds": 300},
        # Respawn-storm circuit breaker (complements restart_loop_guard): counts (re)starts in a
        # sliding window and sleeps an exponential backoff before booting so a crash-looping
        # supervisor can't hammer the process. max_starts <= 0 disables. Env escape hatches:
        # HERMES_GATEWAY_MAX_STARTS / HERMES_GATEWAY_START_WINDOW_S.
        "respawn_storm": {"max_starts": 5, "window_seconds": 120},
        # Prefix user messages IN THE MODEL'S CONTEXT with a timestamp (e.g. "[Tue 2026-04-28
        # 13:40:53 CEST]") for temporal awareness. Persisted transcripts stay clean (timestamp is
        # message metadata regardless), so enabling later surfaces past send-times too.
        "message_timestamps": {"enabled": False},
        # Max bytes of inbound image/audio/video the gateway buffers into RAM and caches to disk.
        # Media is read fully into memory first, so unbounded uploads (Discord Nitro: 500 MB) or
        # huge remote URLs (incl. image URLs in agent replies) can OOM-kill constrained deployments.
        # Enforced in gateway/platforms/base.py for every adapter. 0 = no cap. Default 128 MiB.
        "max_inbound_media_bytes": 134217728,
        # Let adapters read HTTP_PROXY/HTTPS_PROXY/NO_PROXY/SSL_CERT_FILE from the environment and
        # auto-detect generic/macOS system proxies. False when the gateway inherits a proxy it must
        # not use (e.g. a scheduled task picking up a Clash/V2Ray HTTP_PROXY -> "Cannot connect to
        # host 127.0.0.1:7890"). Per-platform vars (DISCORD_PROXY, TELEGRAM_PROXY, ...) are still
        # honored.
        "trust_env": True,
        **OPERATOR_DEFAULTS,  # page_on_turn_error, owner_*, profile_secret_cache
        # Media delivery. False: any emitted file path is delivered natively unless under the
        # credential/system denylist (/etc, /proc, ~/.ssh, ~/.aws, ~/.hermes/.env, auth.json). True:
        # files must be under the Hermes cache, media_delivery_allow_dirs, or fresher than
        # trust_recent_files_seconds — recommended for public-facing gateways so prompt injection
        # can't exfiltrate host secrets. Bridged to HERMES_MEDIA_DELIVERY_STRICT.
        "strict": False,
        # Extra roots (project/scratch dirs, mounted shares) from which bare file paths may be
        # uploaded; the Hermes cache is always trusted. List of absolute paths or one
        # os.pathsep-separated string; tildes expanded. Bridged to HERMES_MEDIA_ALLOW_DIRS. Honored
        # in both modes.
        "media_delivery_allow_dirs": [],
        # Trust files whose mtime is within trust_recent_files_seconds even outside the cache/
        # allowlist (e.g. `pandoc -o /tmp/report.pdf`); system paths stay blocked. False =
        # pure-allowlist mode. Bridged to HERMES_MEDIA_TRUST_RECENT_FILES. Only consulted when
        # strict is true.
        "trust_recent_files": True,
        # Recency window in seconds; 600 covers a multi-tool turn. Bridged to
        # HERMES_MEDIA_TRUST_RECENT_SECONDS. Only consulted when strict is true.
        "trust_recent_files_seconds": 600,
        "api_server": {  # OpenAI-compatible API server platform (gateway/platforms/api_server.py).
            # Max concurrent agent runs. Requests to /v1/chat/completions, /v1/responses, and
            # /v1/runs beyond this get HTTP 429 + Retry-After, bounding CPU/memory/LLM-quota
            # exhaustion from a request flood. 0 = no cap.
            "max_concurrent_runs": 10,
            # Cap (chars) on each tool output and tool-call argument string in the stored
            # /v1/responses conversation history used for previous_response_id chaining. The
            # stored history is cumulative, so a few large tool outputs can make one
            # response_store.db write several hundred KB. 0 = store tool outputs verbatim
            # (default: the capped text is what the model is replayed on the next turn).
            "history_tool_output_max_chars": 0,
        },
    },
    # Real-time token streaming to messaging platforms (gateway; restart after enabling). Off by
    # default: costs extra edit/draft API calls per response.
    "streaming": {
        "enabled": False,  # When false, each response is delivered as one final message.
        # auto = native drafts where supported (Telegram DMs, Bot API 9.5+), edits elsewhere
        # (Discord, Slack, Matrix, Telegram groups); draft = drafts with edit fallback; edit =
        # progressive editMessageText only; off = disabled.
        "transport": "auto",
        # Minimum seconds between progressive edits (Telegram's ~1 edit/s flood envelope).
        "edit_interval": 0.8,
        # Flush the buffer once this many chars accumulate, so short replies feel instant.
        "buffer_threshold": 24,
        "cursor": " \u2589",  # Cursor glyph appended to the in-progress message.
        # Telegram only: when >0, if the preview was visible at least this many seconds the final
        # edit is sent as a fresh message so the timestamp reflects completion.
        "fresh_final_after_seconds": 0.0,
    },
    # Automatic cleanup of ~/.hermes/state.db, which otherwise grows without bound and slows FTS5
    # inserts, /resume listing, and insights queries.
    "sessions": {
        # Prune ENDED sessions inactive for retention_days (activity = freshest of live activity /
        # latest message / creation) about once per min_interval_hours at CLI/gateway/cron startup.
        # Open, pinned, or mid-turn sessions are never deleted; stale automation sessions whose
        # process died are *closed*, then get a full retention window before removal.
        # On by default in the fork (R6: upstream flipped it to False with no migration). While the
        # user's config.yaml has no auto_prune key, every surface asks once the disk holding state.db
        # runs low (hermes_cli/prune_advisor.py); either answer writes the key and ends the question.
        "auto_prune": True,
        # Inactive days of ended-session history to keep (= `hermes sessions prune`).
        "retention_days": 90,
        # Auto-archive (soft-hide, never delete) sessions with no activity for auto_archive_days,
        # once per min_interval_hours. Pinned sessions are exempt.
        "auto_archive": False,
        # Idle days before auto-archive hides a session (only when auto_archive is true).
        "auto_archive_days": 3,
        # List delegate_task subagent runs in session lists (desktop sidebar, dashboard, session.list),
        # nested under their parent. Off by default: they are machinery, not conversations.
        "show_subagents": False,
        # VACUUM after a prune that deleted rows (SQLite never reclaims disk on DELETE, #54189). It blocks
        # writes (~seconds per 100MB): only at startup, only when ≥1 session went AND freelist/page_count > 25%.
        "vacuum_after_prune": True,
        # Minimum days between VACUUM rewrites; pruning keeps its normal cadence.
        "min_vacuum_interval_days": 30,
        # Minimum hours between auto-maintenance runs (tracked in state.db state_meta, shared across
        # processes).
        "min_interval_hours": 24,

        # Notice about the compact FTS layout (reclaims ~60%+ of state.db). OPT-IN: legacy indexes
        # stay until `hermes sessions optimize-storage` runs, since the rebuild is disk-heavy on
        # large DBs. advise = `hermes update` prints a one-line notice with reclaimable size when a
        # legacy index is detected (a later layout change gets a rebuild notice without a size estimate);
        # require = the same notices worded as REQUIRED (tooling may gate on it); off = none.
        "fts_optimize_notice": "advise",
        # Slow session-search threshold (ms): searches at/above it log one INFO line with the
        # routing path (fts5 / trigram / like_scan). 0 logs every search. Bridged to
        # HERMES_SEARCH_SLOW_MS.
        "search_slow_ms": 1000,
        # Transcript guards (a runaway 100k+ row session can exhaust memory when materialized at
        # once; 0 disables). Max active messages (across the compression lineage) for interactive
        # resume.
        "max_resume_messages": 20000,
        # Max active messages per session for in-memory export (`hermes sessions export`); checked
        # per session, so full-DB backups of small sessions work.
        "max_export_messages": 20000,
        # Seconds before a local session with no viewer is ended (resumable) once its turn settles; 0 = never; after a
        # restart also >= 6h idle. Unset: dashboard.ws_orphan_reap_grace_s: 0 / startup_orphan_sweep: false opt out.
        "orphan_end_grace_s": 300.0,
    },
    "onboarding": {
        "seen": {},
        "profile_build": "ask",  # first-ever message: ask = offer; off = plain intro only
        # Desktop first run, root profile only (onboarding_run.py): None = fresh install; true = next launch; false = done
        "run": None,
        "step": None,  # preferences | model after explicit guide start; None preserves remote eligibility
    },
    # Privacy-safe aggregate metrics in this profile's local telemetry dir. Collection (`enabled`)
    # and upload to Nous (`send`) are separate keys that every consent surface sets together; see
    # apps/docs/content/en/developer-guide/relay-shared-metrics.md Appendix A for consent/retention.
    "telemetry": {
        "shared_metrics": {
            "enabled": False,
            # Requires `enabled` (`send` alone logs an error). A package is sent only if its whole
            # period is inside a recorded consent window.
            "send": False,
            # Ingest endpoint (override for staging/local). Deliberately NOT env- overridable.
            # Non-HTTPS refused unless the host is localhost.
            "endpoint": "https://telemetry.nousresearch.com/v1/telemetry",
        },
    },

    "doctor": {
        # Per-probe timeout (seconds) for `hermes doctor --live` real-call probes.
        "live_probe_timeout": 10,
    },

    "updates": {
        # True on a host whose administrator installs updates: /update answers that in every chat and
        # starts nothing. Read from the ROOT config for all profiles; `hermes update` still runs.
        "managed": False,
        # Passive version/banner checks only; explicit `hermes update --check` remains enabled.
        "check": True,
        # Pre-update backup. quick = snapshot small critical state (pairing JSONs, cron jobs,
        # config.yaml, .env, auth.json, profile DBs) into <HERMES_HOME>/state-snapshots/, skipping
        # files >1 GiB; restore via ``/snapshot``. full = quick PLUS a ``hermes backup`` zip in
        # <HERMES_HOME>/backups/ (``hermes import`` restores; slow on large homes; ``--backup``
        # forces once). off = none (``--no-backup`` forces once). Legacy booleans: true -> full,
        # false -> off.
        # Pre-update safety backup — ONE consolidated mechanism, three modes: Files over 1 GiB (e.g. a
        # bloated state.db) are skipped with a warning so the snapshot stays fast. This is the #48200
        # (wrong-path wipe) safety net.
        "pre_update_backup": "quick",
        # Full backup zips to retain (older pruned after each success; floored to 1 so the newest is
        # always kept). The quick snapshot always keeps exactly 1.
        "backup_keep": 5,
        # Uncommitted source-tree changes during NON-interactive updates (desktop, gateway — no TTY;
        # interactive updates always stash and ask). stash = stash, pull, restore on top (conflicts
        # stay in a git stash). discard = stash and drop after the pull (stash-and-drop, not reset
        # --hard + clean -fd, so ignored paths like node_modules/venv are never touched).
        "non_interactive_local_changes": "stash",
        # If the checkout is parked on a feature branch and the tree is clean, switch to the update
        # target (commits stay on the branch; a loud notice names it) so non-interactive updates
        # keep working. A DIRTY tree blocks the switch and the code update is SKIPPED with a loud
        # warning. False = never auto-switch.
        "auto_switch_parked_branch": True,
        # Clean parked branch with unmerged commits: switch = move to the update target, commits
        # stay on the branch (never conflicts). update_in_place = for a maintained custom branch:
        # merge origin/<target> INTO it after leaving a pre-update-<stamp> tag; a conflict stops the
        # update cleanly. `hermes update --switch-branch` overrides to switch for one run.
        "parked_branch_strategy": "switch",
        # Refresh an installed cua-driver during `hermes update` (best-effort, macOS only). Turn off
        # e.g. on non-admin accounts where /Applications isn't writable.
        "refresh_cua_driver": True,
    },
    # LSP diagnostics (pyright, gopls, rust-analyzer...) in the post-write lint check of
    # write_file/patch. Runs only when the cwd or edited file is inside a git worktree; otherwise
    # dormant and the in-process syntax check is the only tier.
    "lsp": {
        # False disables the whole subsystem: no servers, no event loop, no cost. Fork R6: on (upstream: False).
        "enabled": True,
        # document = wait up to wait_timeout seconds for the current file's diagnostics; full = also
        # request workspace-wide diagnostics (slower).
        "wait_mode": "document",
        "wait_timeout": 5.0,
        # Budget for the FIRST request against a workspace whose server is not running yet (spawn +
        # initialize + the server's initial program build; tsserver on a large project can need a
        # minute). Once the client is up, wait_timeout applies again. 0 = same as wait_timeout.
        "warmup_timeout": 0.0,
        # After a server fails (spawn error or outer timeout) its (server, workspace root) pair is
        # skipped. 0 = for the process lifetime (until `hermes lsp restart`); N = retried after N
        # seconds, so one transient stall does not silence a workspace forever.
        "broken_retry_seconds": 0.0,
        # Workspace roots (glob patterns, ~ expanded; a bare path also matches everything under
        # it) where no language server runs at all, e.g. one huge monorepo whose server cannot
        # finish in budget, while every other workspace keeps its diagnostics. Must be a list —
        # any other shape logs a warning and skips LSP for every workspace until fixed.
        "exclude_roots": [],
        # Directories (~ expanded; everything under an entry counts) whose projects a language
        # server may load code from: the project's own .venv/venv interpreter, node_modules
        # TypeScript SDK, svelte.config.js, build files (cargo, Gradle, mix, ...). The worktree of
        # the launch dir or the session's workspace (hermes -w, a Desktop project, terminal.cwd) is
        # always trusted; in any other checkout (a clone the agent made) only servers that run no
        # project code start, pinned to Hermes-side tools, and the npx tsc / rustfmt lint fallbacks
        # are skipped.
        "trusted_workspaces": [],
        # manual = use servers already in <HERMES_HOME>/lsp/bin/, Hermes tool envs or on PATH, download
        # nothing; auto = also npm/go/pip-install a missing one there on first use; off = manual.
        # Fork R6: auto (upstream: "manual").
        "install_strategy": "auto",
        # Node package manager for the npm-recipe servers: npm | pnpm | yarn. Installs still land in
        # <HERMES_HOME>/lsp/node_modules; a configured manager that is not installed, or an unknown
        # value, skips the install (no silent fallback to npm) so a pnpm/yarn supply-chain policy is
        # never bypassed.
        "package_manager": "npm",
        # Idle seconds before a server is shut down (respawned on demand), so long- running
        # processes don't accumulate stale children (hundreds of MB + pipe FDs each) across
        # worktrees. 0 = keep servers for process lifetime.
        "idle_timeout": 600.0,
        # Per-server overrides keyed by registry server_id (pyright, gopls...): disabled: true;
        # command: ["path/to/server", "--stdio"] (bypasses auto- install); env: {...};
        # initialization_options: {...} (merged into LSP initializationOptions).
        # A key that is NOT a built-in id declares a custom server (matched before the built-ins):
        # command: ["my-ls", "--stdio"]; extensions: [".ext"]; optional root_markers: [...],
        # language_id: "..." (didOpen languageId), description: "...". Manual install only.

        # Running language servers allowed per OS user across EVERY agent
        # process on the box (each worker otherwise runs its own pyright,
        # 200-950 MB apiece).  Past the cap a process runs without LSP
        # (shell linter only), logs one line, and retries on a later edit
        # once a slot frees.  Slots are flock'd files, released by the
        # kernel when a holder dies.  0 = unlimited.
        "max_servers_per_host": 3,
        "servers": {},
    },
    # write_file/patch syntax tier. shell: `bash -n` on .sh/.bash/bash-shebang writes plus
    # bash-3.2 warnings (unguarded "${arr[@]}" under set -u, declare -A, mapfile, ${x,,});
    # never blocks a write. false = shell files are not linted.
    "file_lint": {
        "shell": True,
    },
    # X (Twitter) Search via xAI's x_search Responses tool. Registers when xAI creds exist
    # (SuperGrok OAuth or XAI_API_KEY) AND the toolset is enabled in `hermes tools`.
    "x_search": {
        "provider": None,  # "xai-oauth" | "xai" | null (auto: prefers XAI_API_KEY, falls back to OAuth)
        "model": "grok-4.5",  # xAI model for Responses call; any Grok model with x_search access works.
        "reasoning_effort": None,  # Optional reasoning effort; null keeps the model default.
        "timeout_seconds": 180,  # Request timeout in seconds (minimum 30); complex queries take 60-120s.
        "retries": 2,  # Retries on 5xx / ReadTimeout / ConnectionError (backoff 1.5x attempt s, cap 5s).
    },
    # External secret sources — pull credentials from secret managers at startup instead of storing
    # them in ~/.hermes/.env.
    # Browser credential vault: which login sources browser_vault may draw from. The local
    # encrypted vault (`hermes vault add`, Desktop → Settings → Credential Vault) is always on.
    # External password managers are unlocked per session with a masked master-password prompt;
    # headless sessions (cron, webhook, API) never prompt and see them as locked.
    "vault": {
        # Ask the user (gateway button / CLI panel) before a saved payment card is written into a page.
        # false = the user's own instruction to pay is the consent; the https-only + exact-page-origin
        # guards and the card-bytes redaction still apply. Only a literal false disables the prompt.
        "payment_fill_confirm": True,
        "key_storage": "file",  # NEW vault's key: file (0600 vault.key) | keychain (OS; file if none). See `hermes vault key`.
        "onepassword": {  # detected managers are login sources unless the user opts out (enabled: false)
            "enabled": True,        # `op` CLI: Login items with a website URL become fillable handles.
            "account": "",          # account shorthand for `op --account`; empty = default account.
            "binary_path": "",      # absolute path to op; empty = PATH.
            # Env var holding a service-account token (headless auth, no unlock prompt). Unset = prompt.
            "service_account_token_env": "OP_SERVICE_ACCOUNT_TOKEN",
        },
        "bitwarden": {
            "enabled": True,        # `bw` CLI (Password Manager, not Secrets Manager); run `bw login` once first.
            "binary_path": "",      # absolute path to bw; empty = PATH.
        },
    },
    "secrets": {
        "inherit_env": [],  # Name patterns a named profile reads from the root .env; its own value wins.
        # Optional ordering of enabled sources (e.g. [onepassword, bitwarden]); default registration
        # order. Mapped sources (explicit VAR→ref) always beat bulk sources (BSM project dumps);
        # first claim on a var wins, later ones warn. "sources": [],
        "bitwarden": {
            "enabled": False,  # When false, BSM is never contacted and bws is never auto-installed.
            # Env var holding the machine-account token — the one bootstrap secret; lives in
            # ~/.hermes/.env (or the shell), never in config.yaml.
            "access_token_env": "BWS_ACCESS_TOKEN",
            "project_id": "",  # UUID of the BSM project to sync from.
            # Seconds to reuse a fresh disk/memory cache entry before asking Bitwarden again; 0 disables.
            "cache_ttl_seconds": 300,
            # Last-good fallback for NETWORK/TIMEOUT outages: AES-GCM cache under ~/.hermes/cache/,
            # reused up to max_stale_seconds. Auth failures never fall back.
            "encrypted_cache": {"enabled": False, "max_stale_seconds": 0},
            # BSM values overwrite existing env vars, so rotating in Bitwarden takes effect without
            # clearing the matching .env line.
            "override_existing": True,
            # Auto-download bws into ~/.hermes/bin/ on first use; False = bws must be on PATH.
            "auto_install": True,
            # Passed to bws as BWS_SERVER_URL. Empty = US Cloud (bws default);
            # https://vault.bitwarden.eu for EU; your own URL for self-hosted.
            "server_url": "",
        },
        "onepassword": {
            "enabled": False,  # When false, the op CLI is never invoked.
            "env": {},  # env-var name → op://vault/item/field; each resolved with one `op read`.
            # Account shorthand / sign-in address for `op read --account`; empty = default.
            "account": "",
            # Env var holding a service-account token for headless auth (exported to op as
            # OP_SERVICE_ACCOUNT_TOKEN). Unset = interactive/desktop op session.
            "service_account_token_env": "OP_SERVICE_ACCOUNT_TOKEN",
            # Absolute path to op, used verbatim (avoids trusting PATH). Empty = PATH.
            "binary_path": "",
            # Seconds to cache values in-process and on disk; 0 disables BOTH layers.
            "cache_ttl_seconds": 300,
            # Overwrite existing env vars so rotation takes effect; False lets .env win.
            "override_existing": True,
        },
    },
    # Paste collapse thresholds (TUI + CLI); 0 disables each. threshold: bracketed pastes with this
    # many newlines collapse to a file reference. fallback: same test for terminals without
    # bracketed paste, gated by chars/newlines-added heuristics. char_threshold: single-line pastes
    # this long collapse too.
    "paste_collapse_threshold": 5,
    "paste_collapse_threshold_fallback": 5,
    "paste_collapse_char_threshold": 2000,

    # Bot Desktop: a headless Xfce screen per profile on the gateway host (Linux), streamed to Hermes
    # Desktop where a human can watch, take over (logins, 2FA, CAPTCHAs) and hand back. `hermes computer-use screen`.
    "bot_desktop": {
        "geometry": "1440x900",
        # Opt-in: start the screen automatically the first time computer_use needs a display on a headless
        # host. Off by default so installing TigerVNC for other reasons never yields a screen nobody asked
        # for; Hermes Desktop's Screen pane offers Start and this toggle.
        "auto_start": False,
        # Refuse to start below this much free memory (MB), measured on the host or its container cgroup,
        # whichever is tighter. Xvnc + Xfce idle at ~220 MB and a takeover's browser adds 0.5-1 GB, so a
        # screen with one page runs past 1 GB; the kernel OOM killer picks its victim by score, so on a
        # small instance the loser is the dashboard or the gateway rather than the desktop. 0 disables the
        # check.
        "min_free_memory_mb": 1536,
        # Stop a screen nobody has used (no computer_use action, browser spawn, viewer or takeover) for this
        # long, and close a computer_use driver unused as long (it keeps an idle-pausing sandbox awake); both
        # come back on the next use. Idle Xvnc + Xfce hold ~220 MB. 0 keeps both up until stopped.
        "idle_stop_minutes": 30,
        # Where the screen (and with it computer_use and the bot's browser) runs.
        #   auto      follow the terminal backend: inside the docker / ssh / streaming plugin sandbox when one is
        #             configured, on the gateway host when terminal.backend is local. A sandbox backend that
        #             cannot host a screen (modal, daytona, vercel) REFUSES rather than quietly running the
        #             desktop on the host beside the sandbox you chose for the agent.
        #   terminal  always inside the terminal backend (error when it cannot host one).
        #   gateway   always on the gateway host, even with a sandbox terminal: the agent's screen, browser
        #             and computer_use then act OUTSIDE the terminal sandbox. Explicit opt-in.
        # The sandbox image needs the desktop stack: nousresearch/hermes-sandbox:desktop.
        "placement": "auto",
    },
    "computer_use": {
        # cua-driver's upstream PostHog telemetry defaults ON; Hermes sets
        # CUA_DRIVER_RS_TELEMETRY_ENABLED=0 in every child env unless this is true.
        "cua_telemetry": False,
        # Windows only: opt IN to the per-boot cua-driver-serve logon task. False (default)
        # keeps the driver on-demand — Computer Use starts it per session, exactly as on
        # macOS/Linux, and install/enable flows register no scheduled task (#97389). True
        # registers (or repairs) the task at install time — needed to drive Windows over SSH,
        # where Session 0 has no interactive desktop (see the computer-use guide).
        "autostart": False,
        "native_wayland": False,
        # Cap driver screenshot longest edge (pixels) via set_config at session start; shrinks SOM
        # multimodal payloads. 0 disables.
        "max_image_dimension": 1456,
        # capture_after mode: som = screenshot + overlays; ax = elements only, no PNG (faster);
        # vision = pixels only.
        "capture_after_mode": "som",
        # Bound cua-driver's accessibility-tree WALK on every capture (get_window_state max_elements).
        # _DEFAULT_MAX_ELEMENTS in tools/computer_use/tool.py caps the SURFACED element list at 100 and
        # spills the rest to a cache file, so an unbounded walk pays for nodes the model never sees:
        # measured on macOS (cua-driver 0.28.2, M-series) a 1,444-node Chrome window went 540 ms -> 83 ms
        # and a 456-node Finder window 6.9 s -> 0.6 s at 200, with the returned elements a prefix of the
        # unbounded walk. 0 omits max_elements: driver default (250 nodes on Cua >= 0.35), not unlimited.
        # ~400 keeps the full first 100 visible elements on a pathological tree, at ~1.4 s on Finder;
        # the walk's cost grows with the bound, so keep it in the low hundreds. This caps the nodes
        # COLLECTED, not the walk's wall clock: a target whose AX surface exceeds the driver's own 20 s
        # walk timeout still fails at every bound (measured; a depth bound does not help there either).
        "ax_max_elements": 200,
        # Disable cua-driver's cursor overlay, which can peg a core when idle (macOS redraw loop;
        # Linux/WSL2 idle spin). None = auto (off on macOS + headless/ WSL2 Linux, on elsewhere);
        # True = always disable; False = always enable.
        # The overlay shows where agent actions land but can peg a core when idle (macOS vImage redraw loop
        # #47032; Linux/WSL2 idle spin #28152). cua-driver ≥ 0.6.x supports --no-overlay; Hermes also calls
        # set_agent_cursor_enabled(false) after start_session when this is on.
        "no_overlay": None,
        # standard = cua-driver's own approval boundary; bounded = no runtime prompts, anything
        # outside capability_manifest fails closed. `unrestricted` is NOT accepted here: it stays on
        # the per-session YOLO toggle so config can't bypass approvals.
        "permission_mode": "standard",
        # Path (~ ok) to the reviewed manifest for permission_mode bounded; passed as
        # --capability-manifest. See cua.ai/docs/reference/cua-driver/permission-modes
        "capability_manifest": "",
        # macOS only: allow an UNSIGNED CuaDriver.app for the private-session daemon. False fails
        # closed unless signed with the official com.trycua.driver identity. Only for local driver
        # development from source.
        "allow_unsigned_driver": False,
    },
    # Egress credential-injection proxy (iron-proxy) for remote terminal sandboxes (Docker today):
    # the sandbox sees opaque tokens and iron-proxy swaps in real credentials at egress, so a
    # compromised sandbox leaks only tokens that work behind the trusted proxy. Configure with
    # `hermes egress setup`.
    "proxy": {
        "enabled": False,  # When false, nothing starts, no docker mounts, no binary installs.
        # Tunnel listener port; sandboxes get HTTPS_PROXY=http://<host>:<port>.
        "tunnel_port": 9090,
        # Auto-download the pinned binary into ~/.hermes/bin/; False = iron-proxy on PATH.
        "auto_install": True,
        # Upstream secret source: env = process env; bitwarden = refetch via `bws secret list` on
        # each proxy restart (requires secrets.bitwarden.enabled).
        "credential_source": "env",
        # True: the Docker backend refuses to start a sandbox if the proxy is enabled but not
        # running. False: fall back to direct outbound with real credentials.
        "enforce_on_docker": True,
        # With credential_source bitwarden, a missing BWS token/project_id or an empty fetch makes
        # the daemon raise. True silently falls back to host env (useful mid-migration). A leftover
        # fail_on_uncovered_providers key is ignored.
        "allow_env_fallback": False,
        # SSRF deny list. None/empty = loopback, link-local (incl. 169.254.169.254 metadata),
        # RFC1918. Explicit [] opts out (only for hermetic loopback tests).
        "upstream_deny_cidrs": None,
        # Extra allowed upstream hosts beyond the bundled major-provider defaults; wildcards
        # (`*.foo.com`) supported.
        "extra_allowed_hosts": [],
    },
    "desktop": {  # Hermes Desktop (Electron) launch options; only affect `hermes desktop`.
        # CSS font-family for the app's chat and UI text (e.g. "OpenDyslexic"). Layered in front
        # of the active theme's own sans stack so missing glyphs still fall through. Empty = the
        # theme's face. The terminal pane is terminal.font_family.
        "font_family": "",
        # Git repo discovery for the Projects sidebar. Empty roots are a safe
        # no-op; users must explicitly configure roots for filesystem scanning.
        # Session-derived projects remain available.
        "repo_scan_enabled": True,
        "repo_scan_roots": [],
        "repo_scan_exclude_paths": [],
        # Extra Electron flags per launch, e.g. ["--ozone-platform=x11"] or GPU workarounds. List of
        # strings; a single string is shell-split.
        "electron_flags": [],
        # V8 old-space ceiling (MB) for the renderer, applied as --js-flags=--max-old-space-size=N by
        # the app itself (also for Start-menu / .desktop launches). 0 = Chromium's default limit.
        # A ceiling turns a machine-wide freeze into a bounded renderer reload (#77311).
        "renderer_max_old_space_mb": 0,
        # Linux Ozone backend, bridged to ELECTRON_OZONE_PLATFORM_HINT (explicit env wins). auto =
        # Chromium default; x11 = XWayland, for compositors that ignore always-on-top for Wayland
        # clients (e.g. COSMIC) — also puts the HUD on the solid-window input path; wayland = force
        # a native Wayland surface.
        # See #84011.
        "ozone_platform_hint": "auto",
        # Bridged to HERMES_DESKTOP_DISABLE_GPU: auto = disable GPU only on remote displays
        # (SSH/VNC/RDP); true = always software rendering (no-GPU VMs where the GPU path hangs);
        # false = always keep GPU on.
        "disable_gpu": "auto",
        # Linux keychain for token storage (Chromium --password-store). auto = detect KWallet (KDE
        # env) or any org.freedesktop.secrets provider via D-Bus;
        # gnome-libsecret|kwallet|kwallet5|kwallet6|basic force one (basic = unencrypted). Bridged
        # to HERMES_DESKTOP_PASSWORD_STORE; ignored off-Linux.
        "password_store": "auto",
        # Expose the renderer's accessibility tree to the OS (macOS/Windows) so dictation/IME tools
        # that insert text via the accessibility APIs can reach the composer (#118271, #92607).
        # False bridges to HERMES_DESKTOP_RENDERER_ACCESSIBILITY=0 and skips the tree (perf opt-out).
        "renderer_accessibility": True,
        # Linux: False preserves an existing custom XDG launcher entry; missing entries
        # are still created. True keeps the generated entry current on each launch.
        "manage_launcher_entry": True,
        # macOS only: code-signing identity (login-keychain cert; self-signed works) to re-sign
        # locally rebuilt apps so the Designated Requirement — and thus TCC grants — survives
        # updates. Empty = default ad-hoc identifier-pinned signing.
        "macos_signing_identity": "",
        # Windows only: explicit ssh client for SSH connections, the -G config probe and SSH
        # terminals, e.g. "C:\\Program Files\\Git\\usr\\bin\\ssh.exe" when the in-box OpenSSH is
        # missing or broken. Empty = System32 OpenSSH, then Git for Windows' ssh.exe, then PATH.
        # Read by the app before its first window; restart to apply. Ignored off-Windows.
        "ssh_path": "",
        # Auto-continue a turn killed by a crash: resuming re-submits the interrupted prompt if
        # fresh; a stale one just shows the recovered partial transcript.
        "auto_continue": {
            "enabled": True,
            # How recent the interruption must be to auto-continue (minutes).
            "freshness_minutes": 15,
            "max_attempts": 2,  # Crash-loop breaker: max automatic re-runs of one interrupted turn.
        },
    },

    "nous": {
        # Upper bound (seconds) on the Nous auth keepalive tick, which derives from the
        # server-issued credential lifetime (raising above it has no effect). 0 disables the
        # keepalive thread.
        "keepalive_interval_seconds": 900,
        # anthropic_wire: which Portal route carries anthropic/* models. "chat" =
        # /v1/chat/completions (default for now); "native" = /v1/messages, the Anthropic
        # Messages wire (signed thinking passthrough, native cache_control scopes); "auto" =
        # start on chat and, per session, switch to native from the first response when the
        # Portal upstream serving the model is one where native is known clean. Native is the
        # better wire but on the OpenRouter-served path it re-writes the previous turn's cache on
        # 14-20% of consecutive calls in concurrent tool loops (measured 2026-09-06;
        # NousResearch/api#227), so chat is the default until that is fixed.
        "anthropic_wire": "chat",
        # Nous free tier: with no other provider configured, Hermes sets up a free Nous identity on
        # first use (inference on nous/welcome + connectors) and offers `/login` (terminal:
        # `hermes auth upgrade`) to sign in. false turns the free tier off entirely: nothing is set
        # up and nothing is used.
        "guest": True,
    },
    # Google Vertex AI (Gemini). Auth is OAuth2 from a service-account JSON or ADC, NOT an API key;
    # the credential path lives in .env (VERTEX_CREDENTIALS_PATH / GOOGLE_APPLICATION_CREDENTIALS).
    # Bridged to VERTEX_PROJECT_ID / VERTEX_REGION.
    "vertex": {
        # GCP project ID. Empty → project_id from the service-account JSON (or ADC).
        "project_id": "",
        # "global" is required for Gemini 3.x preview models (regional endpoints silently 404); use
        # e.g. "us-central1" only if your models are region-pinned.
        "region": "global",
    },
    # Managed llama.cpp runtime (docs: user-guide/local-models): official binaries, one supervised
    # llama-server in router mode. No context/VRAM knobs by design.
    "local_runtime": {
        # Off = detection-only (Hermes still finds an external llama-server you run).
        "enabled": False,
        # Engine versions and every dependent library are pinned by pm/lock.json.
        # auto = CUDA on NVIDIA, Metal on macOS, Vulkan on other GPUs, else CPU. Explicit:
        # cuda|metal|vulkan|hip|cpu.
        "backend": "auto",
        "models_max": 4,  # Router process: how many models may be resident at once.
        "port": 0,  # Port for the managed server. 0 = pick a free port at spawn.
        # Extra ports detection probes for an external llama-server (besides 8080).
        "detect_ports": [],
    },
    "_config_version": 61,  # Config schema version - bump this when adding new required fields
    # ── FORK-ONLY knobs (parity merge 2026-08-07) ─────────────────────────
    # Re-homed here from hermes_cli/config.py when upstream extracted
    # DEFAULT_CONFIG into this module. Fork-owned; keep on future syncs.
    # Session store (state.db) tuning.
    "session_store": {
        # Trigram FTS index over message content for CJK/substring search.
        # Costs roughly 2x the on-disk size of every message (a second full
        # copy of content plus the trigram token index); on large installs it
        # can dominate state.db size and slow synchronous queries enough to
        # stall the dashboard event loop. Set false to disable: the index and
        # its triggers are dropped on next open (run `hermes sessions
        # optimize` afterwards to reclaim the pages), and CJK/substring
        # message search degrades to a LIKE scan. Re-enabling rebuilds and
        # backfills the index on next open. English keyword search
        # (messages_fts) and session/title search are unaffected.
        "trigram_fts": True,
    },
    # ── FORK-ONLY knobs (parity merge 2026-08-07) ─────────────────────────
    # Re-homed here from hermes_cli/config.py when upstream extracted
    # DEFAULT_CONFIG into this module. Fork-owned; keep on future syncs.
    "session_reset": {
        # Manual /new and /reset rotate transcript identity while retaining
        # deliberate session /model and /reasoning choices. Runtime-read by
        # the gateway so setting false restores legacy clearing immediately.
        "preserve_route_preferences_on_manual_reset": True,
    },
}


from hermes_cli.config_defaults_env import OptionalEnvVars, _base_url, _env, _msg, _prov, _setting, _skill, _tool


# Optional environment variables that enhance functionality. Feeds the dashboard keys page and setup
# checklists; category: provider|tool|skill|messaging|setting, advanced=True hides from checklists,
# tools=[...] lists the model tools the key unlocks. Provider entries: config_provider_env (on first read).
OPTIONAL_ENV_VARS = OptionalEnvVars({
    # ── Provider (handled in provider selection, not shown in checklists) ──
    "NOUS_BASE_URL": _base_url("Nous Portal"),
    "HERMES_ANON_API_SECRET": _env(
        "Shared secret for the Nous free-tier sign-up endpoints while they are in their gated "
        "integration phase (not needed once the gate is removed)",
        "Nous free-tier shared secret (leave empty unless given one)", password=True,
        category="provider", advanced=True),
    "OPENROUTER_API_KEY": _env("OpenRouter API key (for vision, web scraping helpers, and MoA)",
        "OpenRouter API key", url="https://openrouter.ai/keys", password=True, tools=["vision_analyze"],
        category="provider", advanced=True),
    "GOOGLE_API_KEY": _prov("Google AI Studio API key (also recognized as GEMINI_API_KEY)",
        "Google AI Studio API key", "https://aistudio.google.com/app/apikey"),
    "GEMINI_API_KEY": _prov("Google AI Studio API key (alias for GOOGLE_API_KEY)", "Gemini API key",
        "https://aistudio.google.com/app/apikey"),
    "GEMINI_BASE_URL": _base_url("Google AI Studio", "Gemini"),
    "VERTEX_CREDENTIALS_PATH": _prov(
        "Path to a Google Cloud service account JSON for Vertex AI (Gemini). Vertex uses "
        "OAuth2, not a static API key — this points at the credentials Hermes mints short-lived "
        "tokens from. Falls back to GOOGLE_APPLICATION_CREDENTIALS, then to ADC (gcloud auth "
        "application-default login). Set project/region under vertex: in config.yaml.",
        "Vertex service account JSON path (leave empty to use ADC / "
        "GOOGLE_APPLICATION_CREDENTIALS)", "https://cloud.google.com/iam/docs/keys-create-delete",
        password=False),
    "XAI_API_KEY": _prov("xAI API key", "xAI API key", "https://console.x.ai/"),
    "XAI_BASE_URL": _base_url("xAI"),
    "NVIDIA_API_KEY": _prov("NVIDIA NIM API key (build.nvidia.com or local NIM endpoint)",
        "NVIDIA NIM API key", "https://build.nvidia.com/"),
    "NVIDIA_BASE_URL": _prov(
        "NVIDIA NIM base URL override (e.g. http://localhost:8000/v1 for local NIM)",
        "NVIDIA NIM base URL (leave empty for default)", None, password=False),
    "LM_API_KEY": _prov("LM Studio bearer token for auth-enabled local servers",
        "LM Studio API key / bearer token", None),
    "LM_BASE_URL": _base_url("LM Studio"),
    "GLM_API_KEY": _prov("Z.AI / GLM API key (also recognized as ZAI_API_KEY / Z_AI_API_KEY)",
        "Z.AI / GLM API key", "https://z.ai/"),
    "ZAI_API_KEY": _prov("Z.AI API key (alias for GLM_API_KEY)", "Z.AI API key", "https://z.ai/"),
    "Z_AI_API_KEY": _prov("Z.AI API key (alias for GLM_API_KEY)", "Z.AI API key", "https://z.ai/"),
    "GLM_BASE_URL": _base_url("Z.AI / GLM"),
    "KIMI_API_KEY": _prov("Kimi / Moonshot API key", "Kimi API key",
        "https://platform.moonshot.cn/"),
    "KIMI_BASE_URL": _base_url("Kimi / Moonshot", "Kimi"),
    "KIMI_CN_API_KEY": _prov("Kimi / Moonshot China API key", "Kimi (China) API key",
        "https://platform.moonshot.cn/"),
    "STEPFUN_API_KEY": _prov("StepFun Step Plan API key", "StepFun Step Plan API key",
        "https://platform.stepfun.com/"),
    "STEPFUN_BASE_URL": _base_url("StepFun Step Plan"),
    "ARCEEAI_API_KEY": _prov("Arcee AI API key", "Arcee AI API key", "https://chat.arcee.ai/"),
    "ARCEE_BASE_URL": _base_url("Arcee AI", "Arcee"),
    "GMI_API_KEY": _prov("GMI Cloud API key", "GMI Cloud API key", "https://www.gmicloud.ai/"),
    "GMI_BASE_URL": _base_url("GMI Cloud"),
    "ACTUAL_API_KEY": _prov("Actual Computer inference key (ac_...)",
        "Actual Computer inference key", "https://actual.inc/user/keys"),
    "FIREWORKS_API_KEY": _prov("Fireworks AI API key", "Fireworks AI API key",
        "https://app.fireworks.ai/settings/users/api-keys"),
    "MINIMAX_API_KEY": _prov("MiniMax API key (international)", "MiniMax API key",
        "https://www.minimax.io/"),
    "MINIMAX_BASE_URL": _base_url("MiniMax"),
    "MINIMAX_CN_API_KEY": _prov("MiniMax API key (China endpoint)", "MiniMax (China) API key",
        "https://www.minimaxi.com/"),
    "MINIMAX_CN_BASE_URL": _base_url("MiniMax (China)"),
    "DEEPSEEK_API_KEY": _prov("DeepSeek API key for direct DeepSeek access", "DeepSeek API Key",
        "https://platform.deepseek.com/api_keys", advanced=False),
    "DEEPSEEK_BASE_URL": _prov("Custom DeepSeek API base URL (advanced)", "DeepSeek Base URL", "",
        password=False, advanced=False),
    "DASHSCOPE_API_KEY": _prov("Alibaba Cloud DashScope API key (Qwen + multi-provider models)",
        "DashScope API Key", "https://modelstudio.console.alibabacloud.com/", advanced=False),
    "DASHSCOPE_BASE_URL": _prov(
        "Custom DashScope base URL (default: coding-intl OpenAI-compat endpoint)",
        "DashScope Base URL", "", password=False),
    "HERMES_QWEN_BASE_URL": _prov(
        "Qwen Portal base URL override (default: https://portal.qwen.ai/v1)",
        "Qwen Portal base URL (leave empty for default)", None, password=False),
    "OPENCODE_ZEN_API_KEY": _prov("OpenCode Zen API key (pay-as-you-go access to curated models)",
        "OpenCode Zen API key", "https://opencode.ai/auth"),
    "COMMANDCODE_API_KEY": _prov(
        "CommandCode API key (GOAT/Pro/Max/Provider plans — 30+ models via one key)",
        "CommandCode API key", "https://commandcode.ai/studio/"),
    "OPENCODE_ZEN_BASE_URL": _base_url("OpenCode Zen"),
    "OPENCODE_GO_API_KEY": _prov("OpenCode Go API key ($10/month subscription for open models)",
        "OpenCode Go API key", "https://opencode.ai/auth"),
    "OPENCODE_GO_BASE_URL": _base_url("OpenCode Go"),
    "HF_TOKEN": _prov(
        "Hugging Face token for Inference Providers (20+ open models via router.huggingface.co)",
        "Hugging Face Token", "https://huggingface.co/settings/tokens", advanced=False),
    "HF_BASE_URL": _base_url("Hugging Face Inference Providers", "HF"),
    "OLLAMA_API_KEY": _prov("Ollama Cloud API key (ollama.com — cloud-hosted open models)",
        "Ollama Cloud API key", "https://ollama.com/settings"),
    "OLLAMA_BASE_URL": _prov("Ollama Cloud base URL override (default: https://ollama.com/v1)",
        "Ollama base URL (leave empty for default)", None, password=False),
    "XIAOMI_API_KEY": _prov(
        "Xiaomi MiMo API key for MiMo models (mimo-v2.5-pro, mimo-v2.5, mimo-v2-pro, "
        "mimo-v2-omni, mimo-v2-flash)", "Xiaomi MiMo API Key", "https://platform.xiaomimimo.com",
        advanced=False),
    "XIAOMI_BASE_URL": _prov(
        "Xiaomi MiMo base URL override (default: https://api.xiaomimimo.com/v1)",
        "Xiaomi base URL (leave empty for default)", None, password=False),
    "UPSTAGE_API_KEY": _prov("Upstage API key for Solar LLM models", "Upstage API Key",
        "https://console.upstage.ai/api-keys", advanced=False),
    "UPSTAGE_BASE_URL": _prov("Upstage base URL override (default: https://api.upstage.ai/v1)",
        "Upstage base URL (leave empty for default)", None, password=False),
    "AWS_REGION": _prov("AWS region for Bedrock API calls (e.g. us-east-1, eu-central-1)",
        "AWS Region", "https://docs.aws.amazon.com/bedrock/latest/userguide/bedrock-regions.html",
        password=False),
    "AWS_PROFILE": _prov("AWS named profile for Bedrock authentication (from ~/.aws/credentials)",
        "AWS Profile", None, password=False),
    "AZURE_FOUNDRY_API_KEY": _prov("Azure Foundry API key for custom Azure endpoints",
        "Azure Foundry API Key", "https://ai.azure.com/", advanced=False),
    "AZURE_FOUNDRY_BASE_URL": _prov(
        "Azure Foundry base URL (set via 'hermes model' for endpoint-specific config)",
        "Azure Foundry base URL", None, password=False),
    # ── Tool API keys ──
    "EXA_API_KEY": _tool("Exa API key for AI-native web search and contents", "Exa API key",
        "https://exa.ai/", tools=["web_search", "web_extract"]),
    "PARALLEL_API_KEY": _tool("Parallel API key for AI-native web search and extract",
        "Parallel API key", "https://parallel.ai/", tools=["web_search", "web_extract"]),
    "FIRECRAWL_API_KEY": _tool("Firecrawl API key for web search and scraping", "Firecrawl API key",
        "https://firecrawl.dev/", tools=["web_search", "web_extract"]),
    "FIRECRAWL_API_URL": _tool("Firecrawl API URL for self-hosted instances (optional)",
        "Firecrawl API URL (leave empty for cloud)", None, password=False, advanced=True),
    "FIRECRAWL_GATEWAY_URL": _tool(
        "Exact Firecrawl tool-gateway origin override for Nous Subscribers only (optional)",
        "Firecrawl gateway URL (leave empty to derive from domain)", None, password=False,
        advanced=True),
    "TOOL_GATEWAY_URL": _tool(
        "Exact shared tool-gateway origin for on-origin vendors and media uploads (optional)",
        "Shared tool-gateway URL (leave empty to derive from domain)", None,
        password=False, advanced=True),
    "CONNECTOR_GATEWAY_URL": _tool(
        "Exact connector-gateway origin for the connectors API (optional)",
        "Connector-gateway URL (leave empty to derive from domain)", None,
        password=False, advanced=True),
    "TOOL_GATEWAY_DOMAIN": _tool(
        "Shared tool-gateway domain suffix for Nous Subscribers only, used to derive vendor "
        "hosts, e.g. nousresearch.com -> firecrawl-gateway.nousresearch.com",
        "Tool-gateway domain suffix", None, password=False, advanced=True),
    "TOOL_GATEWAY_SCHEME": _tool(
        "Shared tool-gateway URL scheme for Nous Subscribers only, used to derive vendor hosts "
        "(`https` by default, set `http` for local gateway testing)", "Tool-gateway URL scheme",
        None, password=False, advanced=True),
    "TOOL_GATEWAY_USER_TOKEN": _tool(
        "Explicit Nous Subscriber access token for tool-gateway requests (optional; otherwise "
        "read from the Hermes auth store)", "Tool-gateway user token", None, advanced=True),
    "TAVILY_API_KEY": _tool(
        "Tavily API key for AI-native web search and extract (optional — keyless works when "
        "Tavily is selected)", "Tavily API key", "https://app.tavily.com/home",
        tools=["web_search", "web_extract"]),
    "PERPLEXITY_API_KEY": _tool(
        "Perplexity API key for the Search API web backend (ranked results + query-relevant page "
        "snippets)", "Perplexity API key", "https://www.perplexity.ai/account/api",
        tools=["web_search", "web_extract"]),
    "KEENABLE_API_KEY": _tool(
        "Keenable API key for fast independent-index web search and page fetch (optional — "
        "keyless free tier works without it)", "Keenable API key", "https://keenable.ai",
        tools=["web_search", "web_extract"]),
    "SEARXNG_URL": _tool("URL of your SearXNG instance for free self-hosted web search",
        "SearXNG URL (e.g. http://localhost:8080)", "https://searxng.github.io/searxng/",
        tools=["web_search"], password=False),
    "BRAVE_SEARCH_API_KEY": _tool(
        "Brave Search API subscription token (free tier: 2,000 queries/mo)",
        "Brave Search subscription token", "https://brave.com/search/api/", tools=["web_search"]),
    "BROWSERBASE_API_KEY": _tool(
        "Browserbase API key for cloud browser (optional — local browser works without this)",
        "Browserbase API key", "https://browserbase.com/",
        tools=["browser_exec", "browser_navigate", "browser_click"]),
    "BROWSERBASE_PROJECT_ID": _tool(
        "Browserbase project ID (optional — only needed for cloud browser)",
        "Browserbase project ID", "https://browserbase.com/",
        tools=["browser_exec", "browser_navigate", "browser_click"], password=False),
    "BROWSER_USE_API_KEY": _tool(
        "Browser Use API key for cloud browser (optional — local browser works without this)",
        "Browser Use API key", "https://browser-use.com/",
        tools=["browser_exec", "browser_navigate", "browser_click"]),
    "FIRECRAWL_BROWSER_TTL": _tool(
        "Firecrawl browser session TTL in seconds (optional, default 300)",
        "Browser session TTL (seconds)", tools=["browser_exec", "browser_navigate", "browser_click"],
        password=False),
    "AGENT_BROWSER_ENGINE": _env(
        "Local browser engine: auto (default Chrome), lightpanda (faster, no screenshots; Browser Use mode "
        "spawns lightpanda serve), chrome", "Browser engine (auto/lightpanda/chrome)",
        url="https://lightpanda.io/docs/run-locally/installation/one-liner",
        tools=["browser_exec", "browser_navigate", "browser_snapshot", "browser_click", "browser_vision"],
        password=False, category="tool", advanced=True),
    "CAMOFOX_URL": _tool(
        "Camofox browser server URL for local anti-detection browsing (e.g. http://localhost:9377)",
        "Camofox server URL", "https://github.com/jo-inc/camofox-browser",
        tools=["browser_navigate", "browser_click"], password=False),
    "CAMOFOX_API_KEY": _tool(
        "Optional bearer token sent as Authorization header to a remote/authenticated Camofox "
        "server", "Camofox API key", "https://github.com/jo-inc/camofox-browser",
        tools=["browser_navigate", "browser_click"], advanced=True),
    "FAL_KEY": _tool("FAL API key for image and video generation", "FAL API key", "https://fal.ai/",
        tools=["image_generate", "video_generate"]),
    "KREA_API_KEY": _tool("Krea API key for Krea 3 and Krea 2 image generation",
        "Krea API key", "https://www.krea.ai/settings/api-tokens", tools=["image_generate"]),
    "VOICE_TOOLS_OPENAI_KEY": _tool(
        "OpenAI API key for voice transcription (Whisper) and OpenAI TTS",
        "OpenAI API Key (for Whisper STT + TTS)", "https://platform.openai.com/api-keys",
        tools=["voice_transcription", "openai_tts"]),
    "ELEVENLABS_API_KEY": _tool(
        "ElevenLabs API key for premium text-to-speech voices and Scribe transcription",
        "ElevenLabs API key", "https://elevenlabs.io/",
        tools=["elevenlabs_tts", "voice_transcription"]),
    "MISTRAL_API_KEY": _tool("Mistral API key for Voxtral TTS and transcription (STT)",
        "Mistral API key", "https://console.mistral.ai/"),
    "PORCUPINE_ACCESS_KEY": _tool(
        "Picovoice access key for the Porcupine 'Hey Hermes' wake word engine (optional; "
        "openWakeWord is the free default)", "Picovoice access key",
        "https://console.picovoice.ai/"),
    "GITHUB_TOKEN": _tool("GitHub token for Skills Hub (higher API rate limits, skill publish)",
        "GitHub Token", "https://github.com/settings/tokens"),
    # ── Bundled skills (opt-in) ── category="skill" (not "tool") so the sandbox env blocklist in
    # terminal_backends/local.py does NOT rewrite them; skills need them passed through to curl
    # via terminal_backends/env_passthrough.py.
    "NOTION_API_KEY": _skill("Notion integration token (used by the Teams meeting pipeline's Notion sink)",
        "Notion API key", "https://www.notion.so/my-integrations"),
    "LINEAR_API_KEY": _skill("Linear personal API key (used by the `linear` skill)",
        "Linear API key", "https://linear.app/settings/account/security"),
    "TENOR_API_KEY": _skill("Tenor API key for GIF search (used by the `gif-search` skill)",
        "Tenor API key", "https://developers.google.com/tenor/guides/quickstart"),
    # ── Honcho ──
    "HONCHO_API_KEY": _tool("Honcho API key for AI-native persistent memory", "Honcho API key",
        "https://app.honcho.dev", tools=["honcho_context"]),
    "HONCHO_BASE_URL": _tool("Base URL for self-hosted Honcho instances (no API key needed)",
        "Honcho base URL (e.g. http://localhost:8000)", password=None),
    # ── Hindsight ──
    "HINDSIGHT_API_KEY": _tool("Hindsight API key for graph-aware persistent memory",
        "Hindsight API key", "https://hindsight.vectorize.io", tools=["hindsight_recall"]),
    "HINDSIGHT_API_URL": _tool(
        "Base URL for the Hindsight API (default: https://api.hindsight.vectorize.io)",
        "Hindsight API URL", password=None, advanced=True),
    # ── Supermemory ──
    "SUPERMEMORY_API_KEY": _tool("Supermemory API key for conversation-scoped persistent memory",
        "Supermemory API key", "https://supermemory.ai", tools=["supermemory_search"]),
    # ── Mem0 ──
    "MEM0_API_KEY": _tool("Mem0 Platform API key for semantic persistent memory", "Mem0 API key",
        "https://app.mem0.ai", tools=["memory_search"]),
    # ── OpenViking ──
    "OPENVIKING_API_KEY": _tool("OpenViking API key (leave blank for local dev mode)",
        "OpenViking API key", tools=["viking_search"]),
    "OPENVIKING_ENDPOINT": _tool("OpenViking server URL (default: http://127.0.0.1:1933)",
        "OpenViking endpoint", password=None, advanced=True),
    # ── Messaging platforms ──
    "TELEGRAM_BOT_TOKEN": _msg(
        "Complete Telegram bot token created by @BotFather (numeric bot ID followed by a colon "
        "and secret)", "Telegram bot token", "https://t.me/BotFather", password=True),
    "TELEGRAM_ALLOWED_USERS": _msg(
        "Optional comma-separated numeric Telegram user IDs allowed immediately; leave blank to "
        "approve new users through DM pairing", "Allowed Telegram user IDs (comma-separated)",
        "https://t.me/userinfobot"),
    "TELEGRAM_PROXY": _msg(
        "Proxy URL for Telegram connections (overrides HTTPS_PROXY). Supports http://, "
        "https://, socks5://", "Telegram proxy URL (optional)"),
    "DISCORD_BOT_TOKEN": _msg("Discord bot token from Developer Portal", "Discord bot token",
        "https://discord.com/developers/applications", password=True),
    "DISCORD_ALLOWED_USERS": _msg("Comma-separated Discord user IDs allowed to use the bot",
        "Allowed Discord user IDs (comma-separated)", None),
    "DISCORD_REPLY_TO_MODE": _msg(
        "Discord reply threading mode: 'off' (no reply references), 'first' (reply on first "
        "message only, default), 'all' (reply on every chunk)",
        "Discord reply mode (off/first/all)", None),
    "SLACK_BOT_TOKEN": _msg(
        "Slack bot token (xoxb-). Get from OAuth & Permissions after installing your app. "
        "Required scopes: chat:write, app_mentions:read, channels:history, groups:history, "
        "im:history, im:read, im:write, mpim:history, mpim:read, users:read, files:read, "
        "files:write", "Slack Bot Token (xoxb-...)", "https://api.slack.com/apps",
        help=("In your Slack app, add the required bot scopes, install the app to the workspace, "
        "then copy OAuth & Permissions > Bot User OAuth Token."), password=True),
    "SLACK_APP_TOKEN": _msg(
        "Slack app-level token (xapp-) for Socket Mode. Get from Basic Information → App-Level "
        "Tokens. Also ensure Event Subscriptions include: message.im, message.channels, "
        "message.groups, message.mpim, app_mention", "Slack App Token (xapp-...)",
        "https://api.slack.com/apps",
        help=("In your Slack app, enable Socket Mode, then create Basic Information > App-Level "
        "Tokens with the connections:write scope."), password=True),
    "SLACK_ALLOWED_USERS": _msg(
        "Comma-separated Slack member IDs allowed to use Hermes, e.g. U01ABC2DEF3. Without "
        "this, Slack may connect but deny messages by default.", "Allowed Slack member IDs",
        "https://api.slack.com/apps",
        help=("In Slack, open your profile, choose More or the three-dot menu, then Copy member "
        "ID. Add multiple IDs comma-separated.")),
    "MATTERMOST_URL": _msg("Mattermost server URL (e.g. https://mm.example.com)",
        "Mattermost server URL", "https://mattermost.com/deploy/"),
    "MATTERMOST_TOKEN": _msg("Mattermost bot token or personal access token",
        "Mattermost bot token", None, password=True),
    "MATTERMOST_ALLOWED_USERS": _msg("Comma-separated Mattermost user IDs allowed to use the bot",
        "Allowed Mattermost user IDs (comma-separated)", None),
    "MATTERMOST_REQUIRE_MENTION": _msg(
        "Require @mention in Mattermost channels (default: true). Set to false to respond to "
        "all messages.", "Require @mention in channels", None),
    "MATTERMOST_FREE_RESPONSE_CHANNELS": _msg(
        "Comma-separated Mattermost channel IDs where bot responds without @mention",
        "Free-response channel IDs (comma-separated)", None),
    "MATRIX_HOMESERVER": _msg("Matrix homeserver URL (e.g. https://matrix.example.org)",
        "Matrix homeserver URL", "https://matrix.org/ecosystem/servers/"),
    "MATRIX_ACCESS_TOKEN": _msg("Matrix access token (preferred over password login)",
        "Matrix access token", None, password=True),
    "MATRIX_USER_ID": _msg("Matrix user ID (e.g. @hermes:example.org)",
        "Matrix user ID (@user:server)", None),
    "MATRIX_ALLOWED_USERS": _msg(
        "Comma-separated Matrix user IDs allowed to use the bot (@user:server format)",
        "Allowed Matrix user IDs (comma-separated)", None),
    "MATRIX_REQUIRE_MENTION": _msg(
        "Require @mention in Matrix rooms (default: true). Set to false to respond to all "
        "messages.", "Require @mention in rooms (true/false)", None, advanced=True),
    "MATRIX_FREE_RESPONSE_ROOMS": _msg(
        "Comma-separated Matrix room IDs where bot responds without @mention",
        "Free-response room IDs (comma-separated)", None, advanced=True),
    "MATRIX_AUTO_THREAD": _msg("Auto-create threads for messages in Matrix rooms (default: true)",
        "Auto-create threads in rooms (true/false)", None, advanced=True),
    "MATRIX_DM_AUTO_THREAD": _msg("Auto-create threads for DM messages in Matrix (default: false)",
        "Auto-create threads in DMs (true/false)", None, advanced=True),
    "MATRIX_DEVICE_ID": _msg(
        "Stable Matrix device ID for E2EE persistence across restarts (e.g. HERMES_BOT)",
        "Matrix device ID (stable across restarts)", None, advanced=True),
    "MATRIX_RECOVERY_KEY": _msg(
        "Matrix recovery key for cross-signing verification after device key rotation (from "
        "Element: Settings → Security → Recovery Key)", "Matrix recovery key", None, password=True,
        advanced=True),
    "BLUEBUBBLES_SERVER_URL": _msg(
        "BlueBubbles server URL for iMessage integration (e.g. http://192.168.1.10:1234)",
        "BlueBubbles server URL", "https://bluebubbles.app/"),
    "BLUEBUBBLES_PASSWORD": _msg(
        "BlueBubbles server password (from BlueBubbles Server → Settings → API)",
        "BlueBubbles server password", None, password=True),
    "BLUEBUBBLES_ALLOWED_USERS": _msg(
        "Comma-separated iMessage addresses (email or phone) allowed to use the bot",
        "Allowed iMessage addresses (comma-separated)", None),
    "BLUEBUBBLES_ALLOW_ALL_USERS": _msg("Allow all BlueBubbles users without allowlist",
        "Allow All BlueBubbles Users", password=None),
    "IRC_SERVER": _msg("IRC server hostname (e.g. irc.libera.chat)", "IRC server", None),
    "IRC_CHANNEL": _msg("IRC channel to join (e.g. #hermes)", "IRC channel", None),
    "IRC_NICKNAME": _msg("Bot nickname on IRC (default: hermes-bot)", "IRC nickname", None),
    "IRC_SERVER_PASSWORD": _msg("IRC server password (if required)", "IRC server password", None,
        password=True, advanced=True),
    "IRC_NICKSERV_PASSWORD": _msg("NickServ password for nick identification", "NickServ password",
        None, password=True, advanced=True),
    "GATEWAY_ALLOW_ALL_USERS": _msg(
        "Allow all users to interact with messaging bots (true/false). Default: false.",
        "Allow all users (true/false)", None, advanced=True),
    "API_SERVER_ENABLED": _msg(
        "Enable the OpenAI-compatible API server (true/false). Allows frontends like Open "
        "WebUI, LobeChat, etc. to connect.", "Enable API server (true/false)", None, advanced=True),
    "API_SERVER_KEY": _msg(
        "Bearer token for API server authentication. Required whenever the API server is "
        "enabled; server refuses to start without it.", "API server auth key", None, password=True,
        advanced=True),
    "API_SERVER_PORT": _msg("Port for the API server (default: 8642).", "API server port", None,
        advanced=True),
    "API_SERVER_HOST": _msg(
        "Host/bind address for the API server (default: 127.0.0.1). API_SERVER_KEY is still "
        "required even on loopback binds.", "API server host", None, advanced=True),
    "API_SERVER_MODEL_NAME": _msg(
        "Model name advertised on /v1/models. Defaults to the profile name (or 'hermes-agent' "
        "for the default profile). Useful for multi-user setups with OpenWebUI.",
        "API server model name", None, advanced=True),
    "GATEWAY_PROXY_URL": _msg(
        "URL of a remote Hermes API server to forward messages to (proxy mode). When set, the "
        "gateway handles platform I/O only — all agent work is delegated to the remote server. "
        "Use for Docker E2EE containers that relay to a host agent. Also configurable via "
        "gateway.proxy_url in config.yaml.",
        "Remote Hermes API server URL (e.g. http://192.168.1.100:8642)", None, advanced=True),
    "GATEWAY_PROXY_KEY": _msg(
        "Bearer token for authenticating with the remote Hermes API server (proxy mode). Must "
        "match the API_SERVER_KEY on the remote host.", "Remote API server auth key", None,
        password=True, advanced=True),
    "WEBHOOK_ENABLED": _msg(
        "Enable the webhook platform adapter for receiving events from GitHub, GitLab, etc.",
        "Enable webhooks (true/false)", None),
    "WEBHOOK_PORT": _msg("Port for the webhook HTTP server (default: 8644).", "Webhook port", None),
    "WEBHOOK_SECRET": _msg(
        "Global HMAC secret for webhook signature validation (overridable per route in "
        "config.yaml).", "Webhook secret", None, password=True),
    # ── Agent settings ── (MESSAGING_CWD is gone: use terminal.cwd, which the gateway bridges to TERMINAL_CWD.)
    "SUDO_PASSWORD": _setting(
        "Sudo password for terminal commands requiring root access; set to an explicit empty "
        "string to try empty without prompting", "Sudo password", None, password=True),
    "HERMES_PROXY_TOKEN": _setting("Pins the token `hermes proxy` clients must send as their API key (unset: the "
        "proxy_token file's, else a minted one)", "hermes proxy caller token", None, password=True, advanced=True),
    # HERMES_TOOL_PROGRESS_MODE (deprecated; use display.tool_progress) is intentionally NOT listed: this dict feeds
    # user-facing surfaces, so deprecated knobs stay in config._EXTRA_ENV_KEYS only. HERMES_TOOL_PROGRESS is unsupported.
    "HERMES_PREFILL_MESSAGES_FILE": _setting(
        "Path to JSON file with ephemeral prefill messages for few-shot priming",
        "Prefill messages file path", None),
    "HERMES_EPHEMERAL_SYSTEM_PROMPT": _setting(
        "Ephemeral system prompt injected at API-call time (never persisted to sessions)",
        "Ephemeral system prompt", None),
})
