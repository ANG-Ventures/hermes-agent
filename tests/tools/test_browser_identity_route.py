"""browser_navigate refuses sites the fleet route table marks refuse-builtin (t_6e974382).

The route table is a stand-in script in a temp Hermes root, run for real as a subprocess."""

import json
import sys

import pytest

from tools import browser_tool, browser_tool_cdp, browser_tool_session

PICK = """
import sys
assert sys.argv[1] == "pick"
site = sys.argv[2].removeprefix("--site=")
with open(__file__ + ".calls", "a") as f:
    f.write(site + "\\n")
if "broken.example" in site:
    print("browser_route pick: identity inventory unreadable; no route decided", file=sys.stderr)
    sys.exit(2)
if "banned.example" in site or "several.example" in site:
    print("browser_route pick: default login retired", file=sys.stderr)
    if "banned" in site:
        print("refuse-builtin")
    sys.exit(5)
for host, identity in (("github.com", "id-github-kyzcreig"), ("google.com", "id-google-alex"),
                       ("unflagged.example", "id-ebay-alex")):
    if host in site:  # an identity browser, no refuse-builtin line (also all an older script prints)
        print("R2 " + identity + " read")
        sys.exit(0)
if "ebay.com" not in site:
    print("R1")
    sys.exit(0)
print("browser_route pick: also id-ebay-nick (--account to choose)", file=sys.stderr)
print("R2 id-ebay-alex " + ("act" if "/cart" in site else "read"))
print("refuse-builtin")
sys.exit(3 if "notready" in site else 0)
"""


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("BROWSER_CDP_URL", raising=False)
    script = tmp_path / "scripts" / "browsers" / "browser_route.py"
    script.parent.mkdir(parents=True)
    script.write_text(PICK, encoding="utf-8")
    return tmp_path


@pytest.fixture
def opened(root, monkeypatch):
    """URLs the browser was told to open."""
    urls = []

    def run(_key, command, args, **_kw):
        if command == "open":
            urls.append(args[0])
        return {"success": True, "data": {"title": "ok", "url": args[0] if args else ""}}

    monkeypatch.setattr(browser_tool_session, "_run_browser_command", run)
    monkeypatch.setattr(browser_tool_session, "_get_session_info", lambda _key: {"_first_nav": False})
    return urls


def navigate(url):
    return json.loads(browser_tool.browser_navigate(url))


def calls(root):
    path = root / "scripts" / "browsers" / "browser_route.py.calls"
    return path.read_text(encoding="utf-8").split() if path.exists() else []


@pytest.mark.parametrize("path, klass", [("/itm/1", "read"), ("/cart", "act"), ("/notready", "read")])
def test_flagged_site_is_refused_with_the_lease_command(opened, path, klass):
    result = navigate("https://www.ebay.com" + path)
    assert result["success"] is False
    assert f"browserctl with id-ebay-alex --class {klass} -- <cmd>" in result["error"]
    assert "id-ebay-nick" in result["error"]
    assert opened == []


@pytest.mark.parametrize("prefix", ["Welcome to the host\n", "\n"], ids=["banner", "blank"])
def test_output_before_the_route_line_does_not_open_a_flagged_site(opened, root, prefix):
    script = root / "scripts" / "browsers" / "browser_route.py"
    script.write_text(f"import sys\nsys.stdout.write({prefix!r})\n" + PICK, encoding="utf-8")
    result = navigate("https://www.ebay.com/itm/1")
    assert result["success"] is False
    assert "browserctl with id-ebay-alex --class read -- <cmd>" in result["error"]
    assert opened == []


def test_flagged_site_with_no_login_to_give_is_refused(opened):
    result = navigate("https://www.banned.example/cart")
    assert result["success"] is False
    assert "default login retired" in result["error"] and "browserctl" not in result["error"]
    assert opened == []
    assert navigate("https://several.example/")["success"] is True  # the same refusal without the flag


@pytest.mark.parametrize("url", ["https://github.com/o/r", "https://www.google.com/", "https://unflagged.example/"])
def test_mapped_site_without_the_flag_opens(opened, root, url):
    assert navigate(url)["success"] is True
    assert opened == [url]
    assert calls(root) == [url]


def test_unmapped_site_opens(opened, root):
    assert navigate("https://example.com/")["success"] is True
    assert opened == ["https://example.com/"]
    assert calls(root) == ["https://example.com/"]


def test_lookup_never_sees_the_query_or_credentials(opened, root):
    navigate("https://user:pw@example.com/a?token=opaque#frag")
    assert calls(root) == ["https://example.com/a"]


@pytest.mark.parametrize("fault", ["no route decided", "missing", "crashes", "hangs"])
def test_unreadable_table_allows(opened, root, monkeypatch, fault):
    script = root / "scripts" / "browsers" / "browser_route.py"
    url = "https://www.ebay.com/itm/1"
    if fault == "no route decided":
        url = "https://broken.example/"
    elif fault == "missing":
        script.unlink()
    elif fault == "crashes":
        script.write_text("raise SystemError('x')", encoding="utf-8")
    else:
        script.write_text("import time; time.sleep(60)", encoding="utf-8")
        monkeypatch.setattr("tools.browser_identity_route._PICK_TIMEOUT_S", 0.2)
    assert navigate(url)["success"] is True
    assert opened == [url]


def test_unstartable_lookup_allows(opened, monkeypatch):
    monkeypatch.setattr(sys, "executable", "/nonexistent/python")
    assert navigate("https://www.ebay.com/")["success"] is True


def test_switch_off_allows(opened, root):
    (root / "config.yaml").write_text("browser:\n  refuse_identity_sites: false\n", encoding="utf-8")
    assert navigate("https://www.ebay.com/itm/1")["success"] is True
    assert opened == ["https://www.ebay.com/itm/1"]
    assert calls(root) == []


def test_attached_browser_is_not_refused(opened, root, monkeypatch):
    """An identity lease or /browser connect may be the identity browser itself."""
    monkeypatch.setattr(browser_tool_cdp, "_get_cdp_override_raw", lambda: "http://127.0.0.1:9333")
    monkeypatch.setattr(browser_tool, "_is_safe_url", lambda _url: True)  # attached: resolves DNS otherwise
    assert navigate("https://www.ebay.com/itm/1")["success"] is True
    assert calls(root) == []
