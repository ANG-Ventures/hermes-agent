"""The memory tools are named for what they do, not for a store. Their names began with ``mem0_`` until 2026-12-27."""


def current_name(tool_name: str) -> str:
    """``tool_name`` as it is spelled now: a held write or a direct caller may still carry the old name."""
    return "memory_" + tool_name.removeprefix("mem0_") if tool_name.startswith("mem0_") else tool_name
