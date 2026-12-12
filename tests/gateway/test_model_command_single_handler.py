"""The /model handler has one copy: GatewaySlashCommandsMixin's (t_fabc3108).

A shadowed second copy in gateway/slash_commands_model.py once received a fix
that never ran. This pins the live owner so a new copy cannot shadow or be
shadowed unnoticed.
"""

from gateway.run import GatewayRunner
from gateway.slash_commands_model import GatewayModelCommandsMixin


def test_model_command_locked_resolves_to_slash_commands():
    handler = GatewayRunner._handle_model_command_locked
    assert handler.__module__ == "gateway.slash_commands"
    assert "_handle_model_command_locked" not in vars(GatewayModelCommandsMixin)
