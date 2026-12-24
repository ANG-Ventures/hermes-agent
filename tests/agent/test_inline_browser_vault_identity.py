"""``browser_vault`` (upstream's single vault tool, which this fork does not register) stays out of plugin forks."""


def test_plugin_fork_never_holds_browser_vault():
    # Why the executor forwards no turn_origin: only a plugin fork's worker sets one, and its
    # allowlist drops every pre-registry (inline) tool, browser_vault included.
    from agent.plugin_session_fork import fork_tool_allowlist

    assert "browser_vault" not in fork_tool_allowlist(["browser_vault", "my_plugin_tool"])
