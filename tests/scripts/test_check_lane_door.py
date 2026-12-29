"""scripts/check_lane_door.py: provider code gets its HTTP transport from agent/fork_ext/lane_door.py (t_2ec276a6)."""
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location("check_lane_door", ROOT / "scripts" / "check_lane_door.py")
lint = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(lint)


@pytest.mark.slow_test(180, reason="parses every provider module of the tree")
def test_the_tree_is_clean_and_every_exemption_is_real():
    assert lint.findings() == []
    assert [p for p in lint.PACKAGES if not (ROOT / p).is_dir()] == []   # a moved package would be judged by nobody
    assert [m for m in lint.DOOR if not (ROOT / m).is_file()] == []
    stale = {module: count for module, count in lint._elsewhere().items()
             if len(set(lint.sites((ROOT / module).read_text(encoding="utf-8")))) != count}
    assert stale == {}, "fix the counts in ELSEWHERE"


@pytest.mark.parametrize("source", [
    "import httpx\nhttpx.Client(timeout=1)",
    "import httpx as h\nh.AsyncClient()",
    "from httpx import Client as C\nC()",
    "def f(url):\n    import httpx\n    return httpx.get(url)",
    "import requests\nrequests.post(url, json={})",
    "import requests\nrequests.request('GET', url)",
    "import urllib.request\nurllib.request.urlopen(req, timeout=3)",
    "import urllib.request as _u\n_u.build_opener()",
    "from urllib.request import urlopen\nurlopen(req)",
    "import urllib.request as _u\nsend = _u.urlopen",
    "import http.client\nhttp.client.HTTPSConnection(host)",
    "from hermes_cli.urllib_security import open_credentialed_url as send\nsend(req, timeout=1)",
    "from agent.process_bootstrap import build_keepalive_http_client\nbuild_keepalive_http_client(url)",
    "from openai import OpenAI as X\nX(api_key=k)",
    "import anthropic\nanthropic.Anthropic(api_key=k)",
    "sdk.AsyncOpenAI(base_url=u)",
    "import httpx\nhttpx.Client()  # lane-door: ok --",   # a mark without a reason
    "import httpx\nhttpx.get(f'{base}/models')",
    "import httpx\nhttpx.get(f'https://{host}/models')",
    "import requests\nrequests.session()",
    "import httpx\nBASE_URL = os.environ['X']\nhttpx.get(BASE_URL)",
    "import httpx\nBASE_URL = 'https://a.example'\nBASE_URL = load()\nhttpx.get(BASE_URL)",
    "import httpx\ndef f(BASE_URL):\n    httpx.get(BASE_URL)",
])
def test_a_transport_built_outside_the_door_is_found(source):
    assert len(list(lint.sites(source))) == 1


@pytest.mark.parametrize("source", [
    "from agent.fork_ext import lane_door\nlane_door.http_client(url)\nlane_door.urlopen(req, timeout=1)",
    "from agent.fork_ext import lane_door\nlane_door.sdk_client(openai.OpenAI, api_key=k)",
    "import httpx\nhttpx.get('https://api.example/v1')",
    "import httpx\nhttpx.get(f'https://api.example/{name}')",
    "import httpx\nTOKEN_URL = 'https://api.example/token'\nhttpx.post(TOKEN_URL, data={})",
    "import httpx\nfrom vendor import TOKEN_URL\nhttpx.post(TOKEN_URL, data={})",
    "import httpx\nhttpx.Client()  # lane-door: ok -- a vendor's sign-in page",
    "import httpx\nhttpx.Timeout(3)\nisinstance(x, httpx.Client)",
    "client.get(url)",
])
def test_the_door_a_fixed_url_and_a_marked_line_pass(source):
    assert list(lint.sites(source)) == []


def test_findings_name_the_file_and_an_exempt_module_may_not_grow(tmp_path, monkeypatch):
    (tmp_path / "agent" / "fork_ext").mkdir(parents=True)
    (tmp_path / "agent" / "fork_ext" / "lane_door.py").write_text("import httpx\nhttpx.Client()\n")
    module = tmp_path / "agent" / "probe.py"
    module.write_text("import httpx\nhttpx.Client()\n")
    assert lint.findings(tmp_path) == ["agent/probe.py:2: httpx.Client"]
    assert lint.findings(tmp_path, ["agent/other.py"]) == []
    module.write_text("from http import client\nclient.HTTPSConnection(host)\n")   # no other word names the library
    assert lint.findings(tmp_path) == ["agent/probe.py:2: http.client.HTTPSConnection"]
    module.write_text("import httpx\nhttpx.Client()\n")
    monkeypatch.setattr(lint, "ELSEWHERE", {"a page of the vendor": {"agent/probe.py": 1}})
    assert lint.findings(tmp_path) == []
    module.write_text("import httpx\nhttpx.Client()\nhttpx.get(url)\n")
    assert lint.findings(tmp_path) == ["agent/probe.py:2: httpx.Client", "agent/probe.py:3: httpx.get"]
