"""TEST-ONLY: give the scaffold's upstream-side files the fork names their own lanes still have to restore.

Never committed. Names are copied verbatim from the fork side (HEAD) and appended only when missing.
"""
import ast
import subprocess

MARK = "\n\n# --- t_dd7fefd8 local test shim (not committed) ---\n"
SHIMS = {
    "gateway/status.py": ("gateway/status.py", ["get_current_boot_id", "is_boot_id_alive"]),
    "gateway/run_config_loaders.py": ("gateway/run_config_loaders.py", ["provider_routing_agent_kwargs"]),
    "gateway/session_context.py": ("gateway/session_context.py", [
        "restore_session_vars", "_SESSION_DELEGATION_ASYNC", "delegation_async_supported",
        "declare_stateless_for_delegation"]),
    "agent/subagents/config.py": ("tools/delegate_tool_config.py", [
        "_get_detached_background", "_get_kanban_launch_fallback"]),
}


def names_of(node):
    if hasattr(node, "name"):
        return {node.name}
    if isinstance(node, ast.Assign):
        return {t.id for t in node.targets if isinstance(t, ast.Name)}
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        return {node.target.id}
    return set()


def main():
    for target, (source, wanted) in SHIMS.items():
        text = open(target).read()
        if MARK in text:
            print(target, "already shimmed")
            continue
        src = subprocess.check_output(["git", "show", f"HEAD:{source}"], text=True)
        have = set().union(*(names_of(n) for n in ast.parse(text).body))
        defs = {}
        for node in ast.parse(src).body:
            for name in names_of(node):
                start = node.decorator_list[0].lineno if getattr(node, "decorator_list", None) else node.lineno
                defs[name] = ("\n".join(src.split("\n")[start - 1:node.end_lineno]), node)
        todo, blocks, order = list(wanted), {}, []
        while todo:
            name = todo.pop(0)
            if name in have or name in blocks or name not in defs:
                if name not in have and name not in blocks:
                    print("  NOT ON FORK:", target, name)
                continue
            block, node = defs[name]
            blocks[name] = (node.lineno, block)
            order.append(name)
            todo += [x.id for x in ast.walk(node) if isinstance(x, ast.Name) and x.id in defs and x.id not in have]
        body = "\n\n\n".join(b for _, b in sorted(set(blocks.values())))
        if body:
            open(target, "w").write(text.rstrip("\n") + MARK + body + "\n")
        print(target, "added", sorted(blocks))
    path = "utils/url_safety.py"
    text = open(path).read()
    if "SENSITIVE_PERSIST_PARAM_NAMES" not in text:
        base = "_SENSITIVE_QUERY_PARAM_NAMES" if "_SENSITIVE_QUERY_PARAM_NAMES" in text else "SENSITIVE_QUERY_PARAM_NAMES"
        open(path, "w").write(text.rstrip("\n") + MARK + f"SENSITIVE_PERSIST_PARAM_NAMES = {base} | frozenset({{\n"
                              '    "sig", "signature", "x-amz-signature", "x-goog-signature", "sas", "sastoken"})\n')
        print(path, "added from", base)


if __name__ == "__main__":
    main()
