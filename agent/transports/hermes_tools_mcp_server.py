"""Hermes-tools-as-MCP server for the codex_app_server runtime.

Codex owns the loop and tool list there, so a curated subset of Hermes tools is
exposed over stdio MCP; codex registers it via ``~/.codex/config.toml
[mcp_servers.hermes-tools]``. Run: ``python -m agent.transports.hermes_tools_mcp_server``.

``--kanban-only <harness>`` is the other use: the board, and nothing else, for a person's own session in Claude
Code, Codex or another harness (``tools/kanban_external_session.py``).
"""

from __future__ import annotations

# First, like every entry point: stdio, import-path and environ-lifetime fixes (hermes_bootstrap).
# Only as ``python -m``: codex_runtime & co. import this module for a constant, and the
# bootstrap's scratch/TMPDIR exports must not fire in those library importers.
if __name__ == "__main__":
    try:
        import hermes_bootstrap
    except ModuleNotFoundError:
        pass  # a partial ``hermes update`` can leave the bootstrap unregistered

import argparse
import inspect
import json
import logging
import os
import sys
from typing import Annotated, Any, Optional

logger = logging.getLogger(__name__)

# The ``[mcp_servers.<name>]`` key under which the runtime migration registers this server. Every
# codex-side reference to it (worker ``-c mcp_servers.<name>.env.*`` overrides, elicitation
# auto-accept, display-name stripping) must use this constant: a drifted name materialises a
# second env-only entry that codex rejects at bootstrap ("invalid transport").
HERMES_TOOLS_MCP_SERVER_NAME = "hermes-tools"

# JSON Schema type -> Python type mapping for signature generation
_JSON_TO_PY = {"string": str, "integer": int, "number": float, "boolean": bool, "array": list, "object": dict}


def _signature_from_schema(schema: dict | None) -> tuple[inspect.Signature, dict[str, type]]:
    """KEYWORD_ONLY signature + annotations from a JSON schema (optional params default to None)."""
    # Here, not at module top: the CLI imports this module for a constant and must not load pydantic.
    from pydantic import Field

    props = (schema or {}).get("properties") or {}
    required = set((schema or {}).get("required") or [])
    params, annots = [], {}
    for pname, pspec in props.items():
        if pname.startswith("_"):
            continue
        py = _JSON_TO_PY.get((pspec or {}).get("type"), Any)
        ann, default = (py, inspect.Parameter.empty) if pname in required else (Optional[py], None)
        # The SDK lists only what the annotation carries. Description, default, enum, limits and
        # item shape ride as schema text, never as a check: the Hermes handler applies its limits.
        advertised = {key: value for key, value in (pspec or {}).items() if key != "type"}
        if advertised:
            ann = Annotated[ann, Field(json_schema_extra=advertised)]
        annots[pname] = ann
        params.append(inspect.Parameter(pname, inspect.Parameter.KEYWORD_ONLY, annotation=ann, default=default))
    return inspect.Signature(params, return_annotation=str), annots


# Each name MUST match a registered Hermes tool ``tools.calls.handle_function_call()`` can dispatch.
# NOT exposed: terminal/file/search/process/clarify (codex built-ins + its own approval UI);
# delegate_task/memory/session_search/todo (need the running AIAgent context); browser_exec (runs
# model-written Python on the Hermes host, outside codex's sandbox and approval UI).
EXPOSED_TOOLS: tuple[str, ...] = (
    "web_search", "web_extract",
    "browser_navigate", "browser_click", "browser_type", "browser_press", "browser_snapshot", "browser_scroll",
    "browser_back", "browser_get_images", "browser_console", "browser_vision",
    "vision_analyze", "image_generate", "skill_view", "skills_list", "text_to_speech",
    # Kanban handoff tools: stateless (read HERMES_KANBAN_TASK, write kanban.db).
    # Without them a codex-runtime worker can't report completion and hangs.
    "kanban_complete", "kanban_block", "kanban_schedule", "kanban_request_review",
    "kanban_request_changes", "kanban_comment",
    "kanban_heartbeat", "kanban_show", "kanban_list",
    # Orchestrator-only (the kanban tool gates them on HERMES_KANBAN_TASK unset).
    "kanban_create", "kanban_unblock", "kanban_link",
)


_CODEX_INSTRUCTIONS = (
    "Hermes Agent's tool surface, exposed for use inside a Codex "
    "session. Use these for capabilities Codex's built-in toolset "
    "doesn't cover: web search/extract, browser automation, "
    "subagent delegation, vision, image generation, persistent "
    "memory, skills, and cross-session search."
)


def _build_server(board_harness: Optional[str] = None) -> Any:
    """Create the MCP server with Hermes tools attached (lazy imports: importable without ``mcp``).
    ``board_harness`` names the harness of a ``--kanban-only`` server."""
    try:
        # mcp 2.0 renamed `mcp.server.fastmcp` to `mcp.server.MCPServer` (same surface).
        from mcp.server import MCPServer
    except ImportError as exc:  # pragma: no cover - install hint
        raise ImportError(f"hermes-tools MCP server requires the 'mcp' package: {exc}") from exc

    from agent.route_note_ingest import relabel_route_note_text
    from agent.skill_utils import parse_config_string_list
    from hermes_cli import kanban_identity
    from hermes_cli.config import load_config_readonly
    from tools import kanban_external_session as external
    from tools.schemas import get_tool_definitions
    from tools.calls import handle_function_call

    exposed, instructions = EXPOSED_TOOLS, _CODEX_INSTRUCTIONS
    if board_harness:
        kanban_identity.external_server = True
        if external.in_worker_session():  # it keeps the identity its dispatcher gave it
            exposed, instructions = external.WORKER_TOOLS, external.WORKER_INSTRUCTIONS
        else:
            # No heartbeat: the session owns no run, and the call would refresh another worker's liveness.
            exposed = tuple(n for n in EXPOSED_TOOLS if n.startswith("kanban_") and n != "kanban_heartbeat")
            instructions = external.INSTRUCTIONS
            external.start(board_harness)
        if not external.enabled():
            exposed, instructions = (), external.OFF_MESSAGE

    mcp = MCPServer(
        HERMES_TOOLS_MCP_SERVER_NAME,
        instructions=instructions,
    )

    # Authoritative Hermes schemas so MCP clients see the same parameter docs the model does. A tool in
    # agent.disabled_toolsets is never registered, so it is neither listed nor callable (#165766).
    agent_cfg = load_config_readonly().get("agent") or {}
    disabled = parse_config_string_list(agent_cfg.get("disabled_toolsets")) or None
    all_defs = {
        td["function"]["name"]: td["function"]
        for td in (get_tool_definitions(
            # Naming the toolset is the opt-in the kanban tools ask for; no tool_search bridge in front of them.
            enabled_toolsets=["kanban"] if board_harness else None, disabled_toolsets=disabled, quiet_mode=True,
            skip_tool_search_assembly=bool(board_harness)) or [])
        if isinstance(td, dict) and td.get("type") == "function"
    }

    def _make_handler(tool_name: str, schema: dict | None, description: str):
        # The SDK derives the input schema from the callable's signature, so synthesize it from the JSON Schema.
        sig, annots = _signature_from_schema(schema)

        def _dispatch(**kwargs: Any) -> str:
            try:
                # Drop None so unset optionals aren't forwarded to the handler.
                # handle_function_call returns through the E11 boundary (tools.calls), so its result is final.
                # t_110f649d (Prism 875afa3a8d9a): this result reaches Codex (and its projected transcript) without
                # make_tool_result_message, so the card mask runs here; read_file/search_files stay exempt.
                from agent.tool_dispatch_helpers import mask_cards_for_tool
                arguments = {k: v for k, v in kwargs.items() if v is not None}
                if board_harness:
                    if not external.enabled():
                        return json.dumps({"error": external.OFF_MESSAGE, "tool": tool_name})
                    arguments = external.with_home(tool_name, arguments)
                result = handle_function_call(tool_name, arguments)
                if isinstance(result, dict) and result.get("_multimodal"):
                    # Native vision envelope: its text part and summary echo the question, and meta carries
                    # page text (annotation labels) and the caller's image_url (Prism c5d4f1214b21).
                    def _meta(v):
                        if isinstance(v, str):
                            return mask_cards_for_tool(tool_name, v)
                        if isinstance(v, dict):
                            return {k: _meta(x) for k, x in v.items()}
                        if isinstance(v, list):
                            return [_meta(x) for x in v]
                        return v
                    return {**result, **{k: mask_cards_for_tool(tool_name, result[k])
                                         for k in ("content", "text_summary") if k in result},
                            **({"meta": _meta(result["meta"])} if "meta" in result else {})}
                return mask_cards_for_tool(tool_name, result)
            except Exception as exc:
                logger.exception("tool %s raised", tool_name)
                # An exception message is harness/handler text, never file content: relabel always.
                from agent.redact_cards import mask_tool_result_content
                return json.dumps({"error": mask_tool_result_content(relabel_route_note_text(str(exc))), "tool": tool_name})

        _dispatch.__name__ = tool_name
        _dispatch.__doc__ = description
        _dispatch.__signature__ = sig
        _dispatch.__annotations__ = {**annots, "return": str}
        return _dispatch

    exposed_count = 0
    for name in exposed:
        spec = all_defs.get(name)
        if spec is None:
            logger.debug("skipping %s — not registered in this Hermes process", name)
            continue
        description = spec.get("description") or f"Hermes {name} tool"
        params_schema = spec.get("parameters") or {"type": "object", "properties": {}}
        try:
            mcp.add_tool(_make_handler(name, params_schema, description), name=name, description=description)
        except TypeError:
            # Older mcp SDK: decorator-style registration; __signature__ still drives schema.
            mcp.tool(name=name, description=description)(_make_handler(name, params_schema, description))
        exposed_count += 1

    logger.info("hermes-tools MCP server registered %d/%d tools", exposed_count, len(exposed))
    return mcp


def main(argv: Optional[list[str]] = None) -> int:
    """Entry point for `python -m agent.transports.hermes_tools_mcp_server`."""
    from hermes_cli.kanban_identity import HARNESSES
    parser = argparse.ArgumentParser(prog="hermes_tools_mcp_server", allow_abbrev=False)
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("--kanban-only", metavar="HARNESS", choices=HARNESSES,
                        help=f"serve the kanban board alone, to a session in: {', '.join(HARNESSES)}")
    options, _ = parser.parse_known_args(argv or sys.argv[1:])
    from hermes_logging import DisplayNameFormatter
    stderr_handler = logging.StreamHandler(sys.stderr)  # MCP uses stdio for protocol — logs MUST go to stderr
    stderr_handler.setFormatter(DisplayNameFormatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    logging.basicConfig(level=logging.INFO if options.verbose else logging.WARNING, handlers=[stderr_handler])
    # Keep Hermes' own banners off stdout (the MCP wire).
    os.environ.setdefault("HERMES_QUIET", "1")
    os.environ.setdefault("HERMES_REDACT_SECRETS", "true")
    from agent.delegation_context import claim_kanban_worker_authority
    from agent.execution import enter_process_from_env
    claim_kanban_worker_authority()
    enter_process_from_env()  # a Codex worker hands its card to this process (codex_app_server)

    try:
        server = _build_server(options.kanban_only) if options.kanban_only else _build_server()
    except ImportError as exc:
        sys.stderr.write(f"hermes-tools MCP server cannot start: {exc}\n")
        return 2
    try:
        server.run()  # defaults to stdio transport, which codex spawns us on
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        logger.exception("hermes-tools MCP server crashed")
        sys.stderr.write(f"hermes-tools MCP server error: {exc}\n")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
