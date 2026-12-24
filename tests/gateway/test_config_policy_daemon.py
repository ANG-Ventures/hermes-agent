import json

import pytest


@pytest.mark.slow_test(120, reason="boots real daemons: 33 s alone, past 60 s beside seven workers")
def test_config_policy_recovery_on_ordinary_daemon(tmp_path):
    from tests.gateway.fixtures.config_policy_recovery_probe import probe
    print(json.dumps(probe(tmp_path)))
