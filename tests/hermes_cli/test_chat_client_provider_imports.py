"""A chat client whose config names a provider starts without importing one (t_23b7c3c2).

The gateway runs the turn. The client only asks "is a provider configured?", and answering that from the provider
registry imported every provider plugin of the home: 5 to 14 s in front of each `hermes -z` on a busy host.
"""

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from tests.fixtures.child_env import hermes_child_env

_REPO = Path(__file__).resolve().parents[2]
_CHILD = textwrap.dedent("""
    import json, sys
    from types import SimpleNamespace
    sys.path.insert(0, sys.argv[1])
    from hermes_cli.gateway_chat_startup import ensure_launch_provider
    ready = ensure_launch_provider(SimpleNamespace())
    print(json.dumps({"ready": ready, "imported": any(m.startswith("_hermes_user_provider") for m in sys.modules)}))
""")


@pytest.mark.parametrize("model, env, imported", [
    ("{default: demo-1, provider: demo}", {}, False),
    ("{default: local-1, base_url: 'http://127.0.0.1:9/v1'}", {}, False),
    ("demo-1", {"DEMO_API_KEY": "k"}, True),  # only the plugin knows that this key makes a provider usable
])
def test_the_client_imports_provider_plugins_only_when_the_config_names_none(tmp_path, model, env, imported):
    plugin = tmp_path / "plugins" / "model-providers" / "demo"
    plugin.mkdir(parents=True)
    (plugin / "__init__.py").write_text(
        "from providers import register_provider\nfrom providers.base import ProviderProfile\n"
        "register_provider(ProviderProfile(name='demo', base_url='http://127.0.0.1:9', env_vars=('DEMO_API_KEY',),\n"
        "                                  auth_type='api_key'))\n")
    (tmp_path / "config.yaml").write_text(f"model: {model}\nplugins:\n  isolation: in-process\n")

    done = subprocess.run(
        [sys.executable, "-c", _CHILD, str(_REPO)], cwd=_REPO, capture_output=True, text=True, timeout=120,
        env=hermes_child_env(("PATH", "PYTHONPATH"), HOME=str(tmp_path), HERMES_HOME=str(tmp_path), **env))

    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout.splitlines()[-1]) == {"ready": True, "imported": imported}
    assert os.path.isdir(tmp_path / "runtime" / "provider-plugins") is imported
