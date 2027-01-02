"""The ``delegate_task`` model tool: its schema, the description built for each session, the shaping of a
model-sent call and the registration. ``agent.subagents.spawn.delegate_task`` does the work."""

from typing import Any

from agent.subagents import config as delegate_tool_config
from agent.subagents.results_folder import KEEP_DAYS, MAX_BYTES, MAX_FILES
from agent.subagents.spawn import delegate_task
from agent.subagents.config import (
    _get_max_concurrent_children, _get_max_spawn_depth, _get_max_subagents_per_turn, _get_orchestrator_enabled,
)
from tools.delegate_tool_tasks import _MAX_TASK_IMAGES
from tools.registry import registry


def check_delegate_requirements() -> bool:
    """Delegation has no external requirements -- always available."""
    return True


# ── OpenAI function-calling schema ──────────────────────────────────────────

def _build_top_level_description(*, independent_completions=None) -> str:
    """delegate_task description: ONLY guidance stated nowhere else in the schema
    (limits live in the 'tasks' parameter description, rebuilt per get_definitions())."""
    try:
        orchestration_available = _get_max_spawn_depth() >= 2 and _get_orchestrator_enabled()
    except Exception:
        orchestration_available = False
    # Mention recursion only where it's actually available. send_message is deliberately not named (gateway-internal
    # vocabulary); model_tools session-filters the list to tools the session has.
    # Delegation is opt-in per child via role='orchestrator' (fork #1541): mention recursion only where available.
    if orchestration_available:
        restrictions_rule = (
            "- Children cannot call clarify, memory, or cronjob.\n"
            "- Children cannot delegate unless you pass role='orchestrator' "
            f"(tree capped at max_spawn_depth={_get_max_spawn_depth()}).\n"
        )
    else:
        restrictions_rule = "- Children cannot call delegate_task, clarify, memory, or cronjob.\n"
    from agent.subagents.config import _get_independent_completions

    if independent_completions is None:
        independent_completions = _get_independent_completions()
    delivery = _DELIVERY_INDEPENDENT if independent_completions else _DELIVERY_JOINED
    placement_rule = _POOL_DEFAULT_RULE if _pool_is_default() else ""
    return _DESCRIPTION_HEAD.format(delivery=delivery) + restrictions_rule + placement_rule + _DESCRIPTION_TAIL

def _pool_is_default() -> bool:
    from tools.delegate_pool_placement import MODE_DEFAULT, mode

    return mode() == MODE_DEFAULT

_POOL_DEFAULT_RULE = (
    "- A child's terminal, file and execute_code commands run on a fleet pool host by default, not here: it sees none "
    "of your files, so name the repo and ref to fetch and have it push what must be kept. Its starting folder is deleted "
    "days after it ends: a goal that asks for files must say where to save them (or set results_folder), or the call is refused. Only a child that needs "
    "something that exists on this host alone gets placement='studio', and that needs a studio_reason.\n"
)

# The independent variant states the dispatch-time choice and its cost: a parent that meant to answer once but left
# tasks ungrouped is woken per result and spends a filler turn on each.
_DELIVERY_JOINED = " (one message per call)"
_DELIVERY_INDEPENDENT = (
    ", one message per `group`. Choose at dispatch: if you will respond only once ALL tasks are done, give every "
    "task the same `group`; give a task its own `group` only when you will act on its result the moment it lands, "
    "because each separate result re-enters alone and costs a turn"
)

_DESCRIPTION_DELIVERY = (
    "Sessions without a later-result consumer (including one-shot CLI and cron) join parallel children "
    "and return results in this tool call. "
    "Otherwise runs in the background: dispatch returns live transcript paths and results re-enter "
    "as a new message when subagents finish{delivery}. Background results are delivered only "
    "BETWEEN your turns: finish whatever does not depend on them, then give a one-line status and END YOUR TURN. Never "
    "wait or poll on transcripts, artifact files, or CI for a child. "
    "A result with status 'timed_out_running' means timed out ≠ dead: that child is still working and delivers "
    "later; never re-delegate its task, use `action` on the listed ids.\n\n"
)
_ONESHOT_DESCRIPTION_DELIVERY = "Parallel children are joined and their results return in this tool call.\n\n"
_DESCRIPTION_HEAD = (
    "Spawn isolated subagents. Each gets its own conversation, terminal session, and toolset, and only its final "
    "summary returns to you.\n\n"
    + _DESCRIPTION_DELIVERY +
    "USE FOR: reasoning-heavy subtasks, work that would flood your context, or independent parallel workstreams.\n"
    "DO NOT USE FOR (use these instead):\n"
    "- Mechanical multi-step work with no reasoning needed -> execute_code\n"
    "- A single tool call -> call the tool directly\n"
    "- Tasks needing user interaction -> subagents cannot ask questions\n"
    "- Durable work that must survive this session -> cronjob or terminal(background=True, notify=True, "
    "persist_on_release=True); /new or process exit halts running subagents (whole tree), /stop halts only this "
    "turn's synchronous ones; each returns an 'interrupted' completion with partial output.\n\n"
    "RULES:\n"
    "- Children know nothing of this conversation: pass everything needed via 'context', including any required "
    "output language, tone, or style (e.g. \"respond in Chinese\").\n"
    "- Trust a child's finished work: never redo or re-test it. Results list the checks it ran, recorded by "
    "Hermes; run only what is missing, failed or stale. Exception: external side effects (uploads, remote "
    "writes, publishing) need a verifiable handle (URL, ID, absolute path) that you confirm before reporting "
    "success.\n"
    "- Children cannot close tracked work: a child asked to close it returns findings instead; "
    "the parent applies the transition.\n"
)
_DESCRIPTION_TAIL = (
    "- Children inherit the parent model unless pinned via delegation.provider / delegation.model in config.yaml."
)

_ROLE_PARAM_DESCRIPTION = (
    "leaf (default): does the work itself, cannot delegate. orchestrator: "
    "may fan out; use only for a lead that must decompose. "
    "Gathering/research/coding workers are leaves."
)

def _build_role_param_description() -> str:
    """Description of the `role` parameter (top-level and per-task).

    Orchestrator is explicit opt-in: a child is a leaf unless its parent
    passes role='orchestrator'; delegation.max_spawn_depth is the ceiling
    and delegation.orchestrator_enabled the kill switch (see the
    role-resolution block in _build_child_agent). Kept as a function
    because external callers import this symbol.
    """
    return _ROLE_PARAM_DESCRIPTION

def _build_dynamic_schema_overrides() -> dict:
    """Per-call schema overrides (ToolEntry.dynamic_schema_overrides): every
    get_definitions() pass rewrites the descriptions to the user's actual limits."""
    from agent.subagents.config import _get_independent_completions

    independent_completions = _get_independent_completions()
    overrides_params = {**DELEGATE_TASK_SCHEMA["parameters"]}
    # Copy properties so the static schema dict is never mutated.
    overrides_params["properties"] = {k: dict(v) for k, v in DELEGATE_TASK_SCHEMA["parameters"]["properties"].items()}
    tasks = overrides_params["properties"]["tasks"]
    tasks["maxItems"] = max_children = _get_max_concurrent_children()
    tasks["description"] += f" Takes up to {max_children} per call."
    if per_turn := _get_max_subagents_per_turn():
        # The guard checks the count before it adds a call's tasks, so one call may pass the number.
        tasks["description"] += (
            f" Once a turn has spawned {per_turn} or more, further spawns in that turn are refused."
        )
    if independent_completions:
        tasks["items"] = {**tasks["items"], "required": ["goal", "group"]}
    else:
        tasks["items"] = {**tasks["items"], "properties": {
            k: v for k, v in tasks["items"]["properties"].items() if k != "group"
        }}

    if _pool_is_default():
        tasks = overrides_params["properties"]["tasks"]
        props = tasks["items"]["properties"]
        tasks["items"] = {**tasks["items"], "properties": {
            **props, "placement": {**props["placement"], "description": _PLACEMENT_DEFAULT_DESCRIPTION}}}

    # The active delegation provider's per-task parameters and guidance (delegation.backend; none for the
    # built-in default). Built from config with the rest of the definition, never per turn.
    from agent.subagents.routes import schema_extension
    extra_params, addendum = schema_extension(delegate_tool_config._load_config())
    if extra_params:
        tasks = overrides_params["properties"]["tasks"]
        tasks["items"] = {**tasks["items"], "properties": {**tasks["items"]["properties"], **extra_params}}
    description = _build_top_level_description(independent_completions=independent_completions)
    return {
        "description": f"{description}\n{addendum}" if addendum else description,
        "parameters": overrides_params,
    }

def _p(type_: str, description: str, **extra) -> dict:
    return {"type": type_, **extra, "description": description}

_PLACEMENT_DEFAULT_DESCRIPTION = (
    "Where this child's terminal, file and execute_code commands run. Omitted = 'pool', the default: a fleet pool host "
    "leased from the allocator, as the pool worker account with that host's own credentials (the model loop and the "
    "web/browser/kanban/memory tools stay here). Its edits stay on that host unless it pushes. A child that gets no "
    "host waits (10 min unless delegation.pool_wait_seconds says otherwise) and then fails; it never runs here instead. "
    "A line `requires: docker` in its context keeps it to hosts with that capability. "
    "'studio' = run on this host. Only for a child that must read live state here (the agent home, state.db, logs, "
    "the vault, macOS tools) or your checkout; it needs studio_reason and is refused without one. While the operator "
    "has paused new agents here, every child waits for a pool host and a 'studio' child waits for the resume. "
    "The dispatch result's `placement` list says where each task runs."
)

DELEGATE_TASK_SCHEMA: dict[str, Any] = {
    "name": "delegate_task",
    # description is a placeholder: the real text, and tasks.maxItems, are built per get_definitions() call by
    # _build_dynamic_schema_overrides() so the model sees the user's actual max_concurrent_children / max_spawn_depth.
    # Lazy (not at import) so cli.CLI_CONFIG isn't forced to load before the test conftest redirects HERMES_HOME.
    "description": (
        "Spawn one or more subagents in isolated contexts. "
        "Description is rebuilt at every get_definitions() call to reflect the user's current delegation limits."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            # The handler also accepts the legacy single-goal shape (top-level `goal`/`context`/`output_schema`),
            # wrapped into a one-entry batch at dispatch. Unadvertised on purpose (old transcripts only); do not
            # re-add. maxItems is the
            # user's delegation.max_concurrent_children, set by _build_dynamic_schema_overrides(); a constant
            # here would misstate a configured limit. delegate_task() refuses a longer list with a clear error.
            "tasks": {
                "type": "array",
                "minItems": 1,
                "items": {
                    "type": "object",
                    "properties": {
                        "goal": _p(
                            "string",
                            "What this subagent should accomplish. Be specific and self-contained.",
                        ),
                        "context": _p(
                            "string",
                            "Background THIS child needs: file paths, error messages, constraints. Each child "
                            "sees only its own context — repeat shared background in every task that needs it.",
                        ),
                        "output_schema": _p(
                            "object",
                            "JSON Schema this child's final answer must validate against (told to the "
                            "child up front; parent validates with one bounded correction retry; result gains "
                            "schema_valid, plus schema_errors on failure — the child's raw text is still returned "
                            "as summary, never discarded). Keep it forgiving — require only fields you will read.",
                        ),
                        "images": _p(
                            "array",
                            "Images this child must SEE: local file paths or http(s) URLs — e.g. a "
                            "screenshot the user sent, a design mock, a chart. Vision-capable children receive the "
                            "pixels on their first turn; non-vision children get path hints for vision_analyze. Text "
                            "files do NOT belong here — put paths in 'context' instead.",
                            items={"type": "string"},
                            maxItems=_MAX_TASK_IMAGES,
                        ),
                        "group": _p(
                            "string",
                            "Result-delivery bucket. Tasks sharing a group return together in ONE message once all of "
                            "them finish; a task with its own group returns alone when it finishes. Does not order "
                            "execution; if B needs A's output, dispatch B after A returns.",
                        ),
                        # Fork: per-task overrides of the top-level boomerang / skill-promotion / role params.
                        "inherit_context": _p(
                            "boolean",
                            "Per-task boomerang inheritance override. See top-level 'inherit_context'. Defaults to the "
                            "top-level value.",
                        ),
                        "inherit_mode": _p(
                            "string", "Per-task inheritance mode override. See top-level 'inherit_mode'.",
                            enum=["fork", "branch"],
                        ),
                        "skills": _p(
                            "array", "Per-task skill promotion override. See top-level 'skills'.", items={"type": "string"},
                        ),
                        "role": _p(
                            "string", "Per-task role; overrides the top-level 'role'.", enum=["leaf", "orchestrator"],
                        ),
                        "placement": _p(
                            "string",
                            "Optional. 'pool' = run this child's terminal, file and execute_code commands on a fleet "
                            "pool host (ci-box, ace-ai, ...) leased from the allocator, as the pool worker account "
                            "with that host's own credentials; its model loop and the web/browser/kanban/memory "
                            "tools stay here. Use it only for a child that needs nothing but a repo at a ref it can "
                            "fetch itself: it must not read live state here (the agent home, state.db, logs, the vault, "
                            "macOS tools) and must not edit your checkout (its edits stay on that host unless it "
                            "pushes). Honoured only when delegation.pool_placement is on; otherwise, or when no "
                            "host can be leased within 45 s, the child runs here, its goal says so and the operator is paged. "
                            "'studio' = this child needs this host (the live state above) and must never go to the pool. "
                            "While the operator has paused new agents here, every child waits for a pool host and a "
                            "'studio' child waits for the resume. "
                            "The dispatch result's `placement` list says where each task runs.",
                            enum=["pool", "studio"],
                        ),
                        "studio_reason": _p(
                            "string",
                            "Only with placement='studio': what this child needs that exists only on this host. Required "
                            "(non-blank) when delegation.pool_placement is default; shown in the dispatch reply and "
                            "the child's goal.",
                        ),
                        "results_folder": _p(
                            "string",
                            "Optional. A short name (not a path) for a folder of result files kept after this child "
                            "ends; its workspace may be deleted. The child is told where to write, its result lists the "
                            f"path and files. Limit {MAX_BYTES // (1024 * 1024)} MB and {MAX_FILES} files; pruned "
                            f"after {KEEP_DAYS} days.",
                        ),
                        "sign_grant": _p(
                            "object",
                            "Optional scoped board-signing grant (needs kanban.sign_grants: on, inherit_context, "
                            "and an operator session): {cards: [t_...], verbs: [verdict, approve, "
                            "request_changes, release], expires_in_min: <=120 (default 45), by: 'reviewer'}. The child "
                            "may sign comments as `by` on those cards only. A grant-signed not-a-bug or by-design "
                            "verdict line never answers a P0, nor a P1 under prism_gate serious-holds: only the "
                            "operator's own line does. In the background (the default where a later "
                            "result can reach you) it ends with the batch: a completed child's stamps stay valid until "
                            "expiry, any other outcome voids them. With background=false it ends with your turn.",
                        ),
                    },
                    "required": ["goal"],
                },
                "description": (
                    "One entry per subagent; several run in parallel. The user sets the entry limit with "
                    "delegation.max_concurrent_children. Required when spawning."
                ),
            },
            # Fork (boomerang / skill promotion / explicit orchestrator opt-in #1541 / audited model override).
            "inherit_context": _p(
                "boolean",
                "Boomerang: when true, the subagent is a fork of THIS conversation (same as inherit_mode='fork'). "
                "Default false (the subagent starts blank + your goal/context).",
            ),
            "inherit_mode": _p(
                "string",
                "Boomerang inheritance mode (implies inheritance). 'fork' (alias 'branch'): the subagent continues "
                "THIS conversation with its exact context and prompt cache. When a cache-identical fork is not "
                "possible no subagent runs and you get one line saying why; then call again without "
                "inheritance and write the whole brief in goal/context.",
                enum=["fork", "branch"],
            ),
            "skills": _p(
                "array",
                "Skill names to promote in the subagent's skill index. Subagents get a compact names-only index by "
                "default; skills named here keep their full descriptions so the child loads them reliably. Pass the "
                "skills the task's domain needs (e.g. ['systematic-debugging']). The child can still browse/load ANY "
                "skill via skills_list/skill_view.",
                items={"type": "string"},
            ),
            "role": _p("string", _ROLE_PARAM_DESCRIPTION, enum=["leaf", "orchestrator"]),
            "sign_grant": _p(
                "object", "Scoped board-signing grant for every task without its own; see tasks[].sign_grant.",
            ),
            "model": _p("string", "Optional per-call model override. Flagship models require allow_flagship_reason."),
            "provider": _p("string", "Provider for per-call model override; requires model."),
            "allow_flagship_reason": _p(
                "string", "Nonblank audited justification for an explicit flagship model override.",
            ),
            "force_model": _p(
                "string", "Reason to use a model id the provider's live model list does not know "
                "(otherwise refused with the valid list).",
            ),
            # Honoured only on a call carrying a sign_grant (_model_background_value, t_34bddd1c); every other
            # top-level call runs in the background whatever it says.
            "background": _p(
                "boolean",
                "Only read on a call carrying a sign_grant (any other call already runs in the background). Omitted: "
                "background when this session can receive a later result, else this turn. false = foreground: the "
                "batch holds your turn, and the chat, until every child ends.",
            ),
            "action": _p(
                "string",
                "Live control of running children: "
                "'list' = ids/goals/status/transcripts; 'steer' = queue "
                "course-correction text into one child without stopping it; 'stop' = end one child "
                "early (partial result still returns); 'continue' = give a FINISHED child a follow-up: "
                "it resumes its own conversation and returns like a spawn. "
                "Control actions return immediately; tasks are ignored unless spawning.",
                enum=["spawn", "list", "steer", "stop", "continue"], default="spawn",
            ),
            "subagent_id": _p("string", "Required for action='steer'/'stop'/'continue' (ids from the spawn response or action='list')."),
            "message": _p(
                "string",
                "Required for action='steer': the course correction, delivered to the child as a user "
                "message after its current tool calls. Be directive and specific. "
                "For 'continue': the child's next instruction.",
            ),
        },
        "required": [],
    },
}


_LIVE_CONTROL_PARAMS = frozenset({"action", "subagent_id", "message"})


def oneshot_delegate_function(function: dict) -> dict:
    """A built delegate_task definition minus live control and ``group``, for a one-shot or inline-gateway session
    (agent/oneshot_footprint.py): its children are joined inside the call, so ``action`` list/steer/stop never has a
    running child to reach, ``group`` never changes delivery, and the background-delivery paragraph never applies.
    The handler still accepts those arguments."""
    description = function.get("description") or ""
    for delivery in (_DELIVERY_INDEPENDENT, _DELIVERY_JOINED):
        description = description.replace(_DESCRIPTION_DELIVERY.format(delivery=delivery), _ONESHOT_DESCRIPTION_DELIVERY)
    params = function["parameters"]
    properties = {k: v for k, v in params["properties"].items() if k not in _LIVE_CONTROL_PARAMS}
    items = properties["tasks"]["items"]
    properties["tasks"] = {**properties["tasks"], "items": {
        **items, "properties": {k: v for k, v in items["properties"].items() if k != "group"},
        "required": [k for k in items["required"] if k != "group"],
    }}
    return {**function, "description": description, "parameters": {**params, "properties": properties}}


def session_joins_delegation(agent: Any) -> bool:
    """Whether *agent*'s top-level delegations join in the call because the ``delegate_task`` the model sees is the
    joined variant (a gateway session with ``delegation.gateway_mode`` inline). Dispatch follows the schema bytes,
    which ride the session's tools[] pin: a config change can never leave the model reading "results return in
    this tool call" while children detach, or the reverse. One-shot sessions keep their own fallback (and note)."""
    if getattr(agent, "_oneshot_session", None) is True:
        return False
    for tool in getattr(agent, "tools", None) or ():
        function = tool.get("function") if isinstance(tool, dict) else None
        if isinstance(function, dict) and function.get("name") == "delegate_task":
            return _ONESHOT_DESCRIPTION_DELIVERY in (function.get("description") or "")
    return False


def adopt_session_delegation_mode(agent: Any) -> None:
    """Re-freeze *agent*'s inline decision (``agent_joins_delegation``) from the ``delegate_task`` it carries once a
    fresh agent has restored its session's tools[] pin, so the pin is authoritative: a later rebuild from fresh
    definitions (compaction boundary, ``/reload mcp``, Bot Chat refresh) derives the session's variant, not the one
    the current config would build."""
    tools = getattr(agent, "tools", None) or ()
    if any(isinstance(tool, dict) and (tool.get("function") or {}).get("name") == "delegate_task" for tool in tools):
        agent._delegation_inline = session_joins_delegation(agent)


def _model_background_value(args: dict, parent_agent=None) -> bool:
    """Background flag for the MODEL-facing dispatch path (registry fallback). Top-level delegations always run in the
    background — the model does not choose — for single tasks and fan-out batches alike (one async unit, one
    consolidated result); an orchestrator subagent (depth > 0) is the exception since it needs its workers' results
    within its own turn. The live path is ``run_agent._dispatch_delegate_task``; this mirrors it for the rare case
    the intercept is bypassed. Direct Python callers keep the synchronous default.

    A call carrying a ``sign_grant`` is the one place the model chooses. An explicit ``background`` wins. Omitted, it
    runs in the background when this session can receive a later result (gateway chat, interactive CLI: the grant then
    ends with its batch, t_4548202f), so a granted batch never holds the chat (t_34bddd1c); a session with no
    later-result consumer (cron, one-shot, Kanban worker, stateless HTTP) keeps the foreground, turn-bound grant."""
    from tools.delegate_tool_sign_grant import carries_sign_grant

    if getattr(parent_agent, "_delegate_depth", 0) > 0:
        return False
    if carries_sign_grant(args):
        raw = args.get("background")
        if raw is None:
            return _parent_receives_later_result(parent_agent)
        return raw is True or str(raw).strip().lower() == "true"
    return True


def _parent_receives_later_result(parent_agent=None) -> bool:
    """True only on a surface KNOWN to drain detached completions into a later turn: a gateway chat (session platform
    bound), a TUI prompt turn (UI session id bound) or the interactive CLI (agent platform ``cli``), each with async
    delivery not declared off and not a finite -Q/--oneshot chat. An unbound async-delivery flag means "unknown", not
    "has a consumer": ACP and any other surface answer False and keep the foreground (t_34bddd1c round 1). A one-turn
    side agent (CLI/TUI /bg) answers False: it ends before a later result could reach it. So does a gateway
    ``/background`` task agent (``background_task_agent``): it is one turn whose reply is its own message, and a later
    result would arrive as a new turn of the main chat instead (t_cf8d3646). Any read error answers False."""
    if getattr(parent_agent, "side_agent", False) is True or getattr(parent_agent, "background_task_agent", False) is True:
        return False
    try:
        from gateway.session_context import delegation_async_supported, get_session_env

        # delegation_async_supported() also honours declare_stateless_for_delegation() (t_02b39be4).
        if get_session_env("HERMES_SINGLE_QUERY_SESSION") == "1" or not delegation_async_supported():
            return False
        if get_session_env("HERMES_SESSION_PLATFORM") or get_session_env("HERMES_UI_SESSION_ID"):
            return True
        return getattr(parent_agent, "platform", None) == "cli"
    except Exception:
        return False

_MODEL_HIDDEN_TASK_FIELDS = {"acp_command", "acp_args"}

def _strip_model_hidden_task_fields(tasks: Any) -> Any:
    """Drop trusted-config-only task fields from model-supplied tasks (same list object back when nothing changed)."""
    if not isinstance(tasks, list) or not any(isinstance(t, dict) and _MODEL_HIDDEN_TASK_FIELDS & t.keys() for t in tasks):
        return tasks
    return [{k: v for k, v in t.items() if k not in _MODEL_HIDDEN_TASK_FIELDS} if isinstance(t, dict) else t for t in tasks]


registry.register(
    name="delegate_task",
    toolset="delegation",
    schema=DELEGATE_TASK_SCHEMA,
    # Reject undeclared args (e.g. an imaginary per-call `model=`): the handler below
    # reads args by name, so anything not in the schema would be silently dropped
    # and the children would run on the config default (2026-09-09).
    refuse_undeclared_args=True,
    handler=lambda args, **kw: delegate_task(
        goal=args.get("goal"), context=args.get("context"), tasks=_strip_model_hidden_task_fields(args.get("tasks")),
        max_iterations=args.get("max_iterations"), role=args.get("role"),
        background=_model_background_value(args, kw.get("parent_agent")),
        inherit_context=args.get("inherit_context"), skills=args.get("skills"), output_schema=args.get("output_schema"),
        inherit_mode=args.get("inherit_mode"),
        model=args.get("model"), provider=args.get("provider"), allow_flagship_reason=args.get("allow_flagship_reason"),
        force_model=args.get("force_model"), images=args.get("images"), action=args.get("action"), subagent_id=args.get("subagent_id"), message=args.get("message"),
        parent_agent=kw.get("parent_agent"), sign_grant=args.get("sign_grant"),
    ),
    check_fn=check_delegate_requirements,
    emoji="🔀",
    dynamic_schema_overrides=_build_dynamic_schema_overrides,
    # The single-task top-level shape, kept for old transcripts and off the model-facing schema (see the NOTE on
    # DELEGATE_TASK_SCHEMA); listed so strict mode never rejects a valid goal= call.
    compat_args=("goal", "context", "images", "max_iterations", "output_schema"),
)
