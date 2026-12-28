#!/usr/bin/env python3
"""Fail when provider code builds an HTTP client, an opener or an SDK client without ``agent/fork_ext/lane_door.py``.

A loopback-only relay lane's caller key may never leave this machine. Any code that is handed a provider's URL and key
may be handed a lane's, so in the packages below every transport is built by the door, which decides per route.

Flagged in ``PACKAGES``:

* a call of ``httpx.Client`` / ``AsyncClient`` / ``get`` / ``post`` / ..., ``requests.*``, ``urllib.request.urlopen`` /
  ``build_opener``, ``http.client.HTTPConnection`` / ``HTTPSConnection``, ``open_credentialed_url`` or
  ``build_keepalive_http_client``, under any import alias, and one of those functions passed on without a call;
* a construction of ``OpenAI`` / ``AsyncOpenAI`` / ``Anthropic`` / ``AsyncAnthropic``.

Not flagged: a one-shot request whose URL is fixed in the source (a constant, or an ALL_CAPS name that is imported or
only ever bound to a constant), since a lane's never is. ``ELSEWHERE`` names the modules whose requests go to something
that is no model route, with why and how many such calls each has: one more is a finding. A single call that is safe is
marked on its line, with the reason::

    urlopen(req)  # lane-door: ok -- <why no relay lane can reach this call>

It reads the source only: a client class kept in a variable or returned by a helper is not followed. ``sdk_client``
checks the transport again at run time for that case.

Usage: python3 scripts/check_lane_door.py [--root DIR] [files...]
"""
from __future__ import annotations

import argparse
import ast
import re
import sys
from collections.abc import Collection, Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACKAGES = ("agent", "hermes_cli", "acp_adapter", "providers", "plugins/image_gen", "plugins/memory/mem0",
            "plugins/model-providers")
DOOR = ("agent/fork_ext/lane_door.py", "agent/fork_ext/loopback_transport.py")
MARK = re.compile(r"# lane-door: ok -- \S")

_ONE_SHOT = {f"{lib}.{verb}" for lib in ("httpx", "requests")
             for verb in ("get", "post", "put", "patch", "delete", "head", "options", "request", "stream")}
_FUNCTIONS = _ONE_SHOT | {
    "urllib.request.urlopen", "urllib.request.build_opener", "hermes_cli.urllib_security.open_credentialed_url",
    "agent.process_bootstrap.build_keepalive_http_client"}
_CLASSES = {"httpx.Client", "httpx.AsyncClient", "requests.Session", "requests.session", "http.client.HTTPConnection",
            "http.client.HTTPSConnection"}
_SDK = {"OpenAI", "AsyncOpenAI", "Anthropic", "AsyncAnthropic"}
_LAST_PARTS = {name.rsplit(".", 1)[-1] for name in _FUNCTIONS | _CLASSES}
_ANY = re.compile(r"httpx|requests|urllib\.request|urlopen|build_opener|http\.client|from http import"
                  r"|build_keepalive_http_client|open_credentialed_url|OpenAI|Anthropic")

# why no relay lane reaches these modules' requests: {module: number of calls}
ELSEWHERE: dict[str, dict[str, int]] = {
    "sign-in, token refresh and account pages of a vendor: OAuth credentials, never a lane's caller key": {
        "agent/anthropic_credentials.py": 1,
        "hermes_cli/auth.py": 2,
        "hermes_cli/auth_codex.py": 1,
        "hermes_cli/auth_minimax.py": 2,
        "hermes_cli/auth_oauth_pkce_plugin.py": 1,
        "hermes_cli/auth_xai.py": 2,
        "hermes_cli/auth_zai_kimi.py": 1,
        "hermes_cli/dashboard_register.py": 1,
        "hermes_cli/experiments.py": 1,
        "hermes_cli/nous_account.py": 1,
        "hermes_cli/nous_billing.py": 1,
        "hermes_cli/plugin_oauth.py": 1,
        "hermes_cli/provider_auth_health.py": 1,
        "hermes_cli/web_routers/oauth.py": 2,
        "hermes_cli/web_server_oauth.py": 2,
        "plugins/model-providers/_google_official/account_auth.py": 2,
    },
    "a sign-in sent only to the origins on that provider's own allowlist": {
        "hermes_cli/plugin_provider_requests.py": 1,
    },
    "the llama.cpp server Hermes runs itself, with its own key, and the files it downloads": {
        "agent/review_idle_queue.py": 1,
        "hermes_cli/local_runtime/catalog.py": 1,
        "hermes_cli/local_runtime/detect.py": 1,
        "hermes_cli/local_runtime/endpoint.py": 1,
        "hermes_cli/local_runtime/hf_browse.py": 1,
        "hermes_cli/local_runtime/load_progress.py": 1,
        "hermes_cli/local_runtime/supervisor.py": 2,
        "hermes_cli/web_routers/local_models.py": 1,
    },
    "an image vendor's own API, with that vendor's key": {
        "plugins/image_gen/_common.py": 1,
        "plugins/image_gen/krea/__init__.py": 2,
        "plugins/image_gen/openrouter/__init__.py": 1,
        "plugins/image_gen/xai/__init__.py": 1,
    },
    "the memory store, not a model": {
        "plugins/memory/mem0/__init__.py": 4,
        "plugins/memory/mem0/gbrain_recall.py": 1,
        "plugins/memory/mem0/live_e2e_capture.py": 1,
    },
    "a relay's or a proxy's /health, sent without a key": {
        "hermes_cli/kanban_provider_health.py": 1,
        "agent/proxy_sources/iron_proxy.py": 1,
    },
    "Hermes's own gateways, dashboards and peers": {
        "hermes_cli/cloud_agents/portal.py": 1,
        "hermes_cli/cloud_agents/transfer.py": 1,
        "hermes_cli/fleet_placement/alloc_client.py": 1,
        "hermes_cli/gateway_connections_oauth.py": 1,
        "hermes_cli/gateway_connections_reach.py": 2,
        "hermes_cli/gateway_connections_ssh.py": 1,
        "hermes_cli/gateway_migrate_backends_host.py": 5,
        "hermes_cli/main_dashboard.py": 1,
        "hermes_cli/plugin_host_child.py": 1,
        "hermes_cli/shared_session_attach.py": 1,
        "hermes_cli/subcommands/peer.py": 1,
        "hermes_cli/web_routers/files.py": 1,
        "hermes_cli/web_routers/peer.py": 1,
        "hermes_cli/web_routers/webapp_relay_proxy.py": 1,
        "hermes_cli/web_server.py": 1,
        "hermes_cli/web_server_gateway.py": 1,
        "hermes_cli/webapp_relay_target.py": 1,
    },
    "another service or a public file: no provider key is in reach": {
        "agent/models_dev.py": 1,
        "agent/outbound_webhooks.py": 1,
        "agent/provider_media.py": 1,
        "agent/verify/runner.py": 1,
        "hermes_cli/browser_connect.py": 1,
        "hermes_cli/debug.py": 2,
        "hermes_cli/diagnostics_upload.py": 1,
        "hermes_cli/doctor_live.py": 1,
        "hermes_cli/github_pr_preview.py": 1,
        "hermes_cli/linear_client.py": 1,
        "hermes_cli/linear_issue_preview.py": 1,
        "hermes_cli/model_catalog.py": 1,
        "hermes_cli/observability/shared_metrics_sender.py": 1,
        "hermes_cli/plugin_catalog.py": 1,
        "hermes_cli/plugin_catalog_presence.py": 1,
        "hermes_cli/plugin_packs.py": 1,
        "hermes_cli/plugins_activation.py": 1,
        "hermes_cli/plugins_updates.py": 2,
        "hermes_cli/release_channels.py": 1,
        "hermes_cli/security_audit.py": 1,
        "hermes_cli/source_check.py": 1,
        "hermes_cli/source_releases.py": 1,
        "hermes_cli/telegram_managed_bot.py": 2,
        "hermes_cli/web_routers/audio.py": 1,
        "hermes_cli/web_server_messaging.py": 1,
        "hermes_cli/webhook.py": 2,
    },
    "the generic opener the door itself uses for every other route": {
        "hermes_cli/urllib_security.py": 2,
    },
}


def _elsewhere() -> dict[str, int]:
    return {module: count for modules in ELSEWHERE.values() for module, count in modules.items()}


class _Names(ast.NodeVisitor):
    """What every imported name in a module stands for, wherever it is imported."""

    def __init__(self) -> None:
        self.origin: dict[str, str] = {}

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            if alias.asname:
                self.origin[alias.asname] = alias.name
            else:
                self.origin.setdefault(alias.name.split(".")[0], alias.name.split(".")[0])

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        for alias in node.names:
            self.origin[alias.asname or alias.name] = f"{node.module}.{alias.name}" if node.module else alias.name


def _dotted(node: ast.AST, origin: dict[str, str]) -> str:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return ""
    return ".".join([origin.get(node.id, node.id), *reversed(parts)])


def _sink(dotted: str, names: set[str]) -> str:
    """The sink ``dotted`` ends in: ``auth.httpx.Client`` is httpx's too."""
    if dotted.rsplit(".", 1)[-1] not in _LAST_PARTS:
        return ""
    return next((name for name in names if dotted == name or dotted.endswith("." + name)), "")


def _fixed_text(node: ast.AST | None) -> bool:
    """A string constant, or an f-string whose scheme and host are constant."""
    if isinstance(node, ast.JoinedStr):
        first = node.values[0] if node.values else None
        return isinstance(first, ast.Constant) and bool(re.match(r"https?://[^/]+/", str(first.value)))
    return isinstance(node, ast.Constant) and isinstance(node.value, str)


def _fixed_names(tree: ast.AST, origin: dict[str, str]) -> set[str]:
    """The ALL_CAPS names that are imported, or bound in this module and only to fixed text."""
    bound: dict[str, list[bool]] = {}
    fixed: set[int] = set()
    for node in ast.walk(tree):   # breadth first: an assignment is seen before its targets
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and _fixed_text(node.value):
            fixed.update(id(t) for t in (node.targets if isinstance(node, ast.Assign) else [node.target]))
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            bound.setdefault(node.id, []).append(id(node) in fixed)
        elif isinstance(node, ast.arg):
            bound.setdefault(node.arg, []).append(False)
    return {name for name in {*origin, *bound} if name.isupper() and all(bound.get(name, []))}


def _fixed_url(call: ast.Call, dotted: str, fixed_names: set[str]) -> bool:
    position = 1 if dotted.rsplit(".", 1)[-1] in ("request", "stream") else 0
    url = call.args[position] if len(call.args) > position else next((k.value for k in call.keywords if k.arg == "url"), None)
    return _fixed_text(url) or (isinstance(url, ast.Name) and url.id in fixed_names)


def sites(source: str) -> Iterator[tuple[int, str]]:
    """``(line, what is built)`` of every transport in ``source`` that does not come from the door."""
    tree, lines = ast.parse(source), source.splitlines()
    names = _Names()
    names.visit(tree)
    fixed_names = _fixed_names(tree, names.origin)
    called: set[int] = set()
    for node in ast.walk(tree):   # breadth first: a call is seen before the name it calls
        if not isinstance(node, (ast.Call, ast.Attribute, ast.Name)):
            continue
        what = ""
        if isinstance(node, ast.Call):
            called.add(id(node.func))
            dotted = _dotted(node.func, names.origin)
            what = _sink(dotted, _FUNCTIONS | _CLASSES) or (dotted if dotted.rsplit(".", 1)[-1] in _SDK else "")
            if what in _ONE_SHOT and _fixed_url(node, dotted, fixed_names):
                what = ""
        elif isinstance(node.ctx, ast.Load) and id(node) not in called:
            what = _sink(_dotted(node, names.origin), _FUNCTIONS)
        if what and not any(MARK.search(line) for line in lines[node.lineno - 1:node.end_lineno]):
            yield node.lineno, what


def _modules(root: Path) -> Iterator[tuple[str, Path]]:
    for package in PACKAGES:
        for path in sorted((root / package).rglob("*.py")):
            rel = path.relative_to(root)
            if not {"tests", "__pycache__"} & set(rel.parts) and not path.name.startswith("test_"):
                yield rel.as_posix(), path


def findings(root: Path = ROOT, only: Collection[str] = ()) -> list[str]:
    allowed, out = _elsewhere(), []
    for rel, path in _modules(root):
        if rel in DOOR or (only and rel not in only):
            continue
        source = path.read_text(encoding="utf-8-sig")
        found = sorted(set(sites(source))) if _ANY.search(source) else []
        if len(found) > allowed.get(rel, 0):
            out += [f"{rel}:{line}: {what}" for line, what in found]
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("files", nargs="*", help="judge only these, relative to the root (default: every module)")
    args = parser.parse_args()
    found = findings(args.root, args.files)
    if not found:
        return 0
    print("\n".join(found))
    print(f"\n{len(found)} transport(s) built without agent/fork_ext/lane_door.py. Use its http_client / get / post / urlopen /"
          "\nopenai_http_client / sdk_client: they keep a relay lane's key on this machine and are the ordinary client for"
          "\nevery other route. A module that never talks to a model route goes in ELSEWHERE in scripts/check_lane_door.py.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
