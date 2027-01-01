"""Dispatch evidence bundle (t_978ec761): a card's named local files and source-message attachments reach a pool
worker through the card attachment store; secrets are refused with a manifest line; off means off."""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path

import pytest

from hermes_cli import kanban_evidence_bundle as eb


@pytest.fixture(autouse=True)
def _reset_session_id_contextvar():
    from gateway.session_context import _SESSION_ID, _UNSET
    _SESSION_ID.set(_UNSET)
    yield
    _SESSION_ID.set(_UNSET)


def _fleet_list(vhome):
    """The two hermes-home files the secrets guard and home-mount-watch read, with a few of their real rows."""
    (vhome / "fleet").mkdir(parents=True, exist_ok=True)
    (vhome / "fleet" / "capability-allow.json").write_text(json.dumps({"G4": {
        "secret_files": [{"value": "state/backup/.gpg-passphrase"}, {"value": "*.env"}],
        "route_files": [{"value": "webhook_subscriptions.json*"}]}}), encoding="utf-8")
    (vhome / "fleet" / "home-mounts.json").write_text(json.dumps({"secret_stores": [
        "*/secrets", "*.key", "kanban/operator-token*", "state/alloc-tokens", "var/claude-pool/*token*"]}),
        encoding="utf-8")


@pytest.fixture
def board(monkeypatch, tmp_path):
    """A board under a temp HERMES_HOME, a fake operator home with files, and the policy file (off)."""
    vhome = tmp_path / ".hermes"
    vhome.mkdir()
    _fleet_list(vhome)
    monkeypatch.setenv("HERMES_HOME", str(vhome))
    monkeypatch.setenv("HERMES_PROFILE", "test-worker")
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    policy = tmp_path / "landing-policy.json"
    policy.write_text(json.dumps({"dispatch_evidence_bundle": "off"}), encoding="utf-8")
    monkeypatch.setenv("KANBAN_LANDING_POLICY", str(policy))
    monkeypatch.setenv(eb.KILL_FILE_ENV, str(tmp_path / "kill.disabled"))
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    files = vhome / "var" / "oneshot"
    files.mkdir(parents=True)
    spec = files / "M1-result.md"
    spec.write_text("# spec\nthe worker needs this text\n", encoding="utf-8")
    return {"home": tmp_path, "vhome": vhome, "policy": policy, "spec": spec, "kb": kb, "kbc": kbc}


def _set_policy(board, value):
    board["policy"].write_text(json.dumps({"dispatch_evidence_bundle": value}), encoding="utf-8")


def _card(board, body, assignee="default"):
    conn = board["kbc"].connect()
    try:
        tid = board["kb"].create_task(conn, title="card", body=body, assignee=assignee)
        return tid, board["kb"].get_task(conn, tid)
    finally:
        conn.close()


def _attachments(board, tid):
    conn = board["kbc"].connect()
    try:
        return {a.filename: a for a in board["kb"].list_attachments(conn, tid)}
    finally:
        conn.close()


def _manifest(board, tid):
    att = _attachments(board, tid)[eb.MANIFEST_NAME]
    return json.loads(Path(att.stored_path).read_bytes())


def _attach(board, task, **kw):
    conn = board["kbc"].connect()
    try:
        return eb.maybe_attach(conn, task, host="ace-ai", **kw)
    finally:
        conn.close()


def test_named_local_file_is_bundled_with_bytes_and_hash(board):
    _set_policy(board, "on")
    spec = board["spec"]
    tid, task = _card(board, f"Read {spec} first.\nAlso ~/.hermes/var/oneshot/M1-result.md (same file).")
    manifest = _attach(board, task)
    assert manifest is not None
    atts = _attachments(board, tid)
    item = next(i for i in manifest["items"] if i["status"] == "bundled")
    assert item["sha256"] == hashlib.sha256(spec.read_bytes()).hexdigest()
    assert Path(atts[item["attachment"]].stored_path).read_bytes() == spec.read_bytes()
    stored = _manifest(board, tid)
    assert stored["items"][0]["attachment_id"] == atts[item["attachment"]].id
    # The ~/ spelling names the same file: its own manifest line, pointing at the one stored copy.
    assert [i["path"] for i in stored["items"]] == [str(spec), "~/.hermes/var/oneshot/M1-result.md"]
    dup = stored["items"][1]
    assert dup["duplicate_of"] == str(spec) and dup["attachment_id"] == stored["items"][0]["attachment_id"]
    assert sorted(atts) == sorted([eb.MANIFEST_NAME, item["attachment"]])


def test_root_relative_studio_path_is_bundled_and_custody_path_refused(board):
    """Cards name Studio files as ``var/oneshot/x.md`` (t_e432fde8); a token that is no file there is no item."""
    _set_policy(board, "on")
    key = board["vhome"] / "state" / "github-app" / "private-key.pem"
    key.parent.mkdir(parents=True)
    key.write_text("x", encoding="utf-8")
    body = ("spec at var/oneshot/M1-result.md on the Studio; key state/github-app/private-key.pem; "
            "see plans/ci-99-program/ and hermes-agent/var/other.md and state/missing.jsonl")
    tid, task = _card(board, body)
    conn = board["kbc"].connect()
    try:
        manifest = eb.attach_bundle(conn, task, host="ace-ai", hermes_root=board["vhome"],
                                    message_lookup=lambda *a: None)
    finally:
        conn.close()
    items = {i["path"]: i for i in manifest["items"]}
    assert set(items) == {"var/oneshot/M1-result.md", "state/github-app/private-key.pem"}
    assert items["var/oneshot/M1-result.md"]["status"] == "bundled"
    assert items["state/github-app/private-key.pem"]["status"] == "refused"


@pytest.mark.parametrize("spelling", ["state/{n}", "state/./{n}", "~/.hermes/state/{n}", "~/.hermes/./state/{n}",
                                      "{vhome}/state/{n}", "{vhome}/var/../state/{n}", "{vhome}/var/link.json"])
def test_sealed_blind_recall_set_named_in_a_body_is_refused_unread(board, monkeypatch, spelling):
    """t_5caf7634: a body that said "never read it" attached the sealed set to the card."""
    _set_policy(board, "on")
    name = "recall-blind.json"
    sealed = board["vhome"] / "state" / name
    sealed.parent.mkdir(exist_ok=True)
    sealed.write_text('{"q": "sealed question"}', encoding="utf-8")
    (board["vhome"] / "var" / "link.json").symlink_to(sealed)
    read = Path.read_bytes
    reads: list[Path] = []
    monkeypatch.setattr(Path, "read_bytes", lambda self: reads.append(self) or read(self))
    written = spelling.format(n=name, vhome=board["vhome"])
    tid, task = _card(board, f"Never read {written}. The spec is {board['spec']}.")
    conn = board["kbc"].connect()
    try:
        eb.attach_bundle(conn, task, host="ace-ai", hermes_root=board["vhome"], message_lookup=lambda *a: None)
    finally:
        conn.close()
    items = {i["path"]: i for i in _manifest(board, tid)["items"]}
    assert items[written] == {"origin": "body", "path": written, "status": "refused", "reason": "sealed"}
    assert items[str(board["spec"])]["status"] == "bundled"
    assert sorted(_attachments(board, tid)) == ["evidence-01-M1-result.md", eb.MANIFEST_NAME]
    assert sealed not in reads


def test_secret_like_file_is_refused_with_a_manifest_line(board):
    _set_policy(board, "on")
    env = board["vhome"] / ".env"
    env.write_text("DISCORD_BOT_TOKEN=abc\n", encoding="utf-8")
    pem = board["vhome"] / "notes.txt"
    begin, end = "-----BEGIN " + "OPENSSH PRIVATE KEY-----", "-----END " + "OPENSSH PRIVATE KEY-----"
    pem.write_text(f"{begin}\nfake-test-key-1234567890\n{end}\n", encoding="utf-8")  # split: no gitleaks hit
    leak = board["vhome"] / "var" / "log.txt"
    leak.write_text("export OPENAI_API_KEY=sk-proj-test-1234567890-fake-fixture-value\n", encoding="utf-8")
    custody = board["vhome"] / "state" / "github-app" / "app.pem"
    custody.parent.mkdir(parents=True)
    custody.write_text("x", encoding="utf-8")
    tid, task = _card(board, f"see {env} {pem} {leak} {custody} and /home/someone-else/notes.md")
    _attach(board, task)
    items = {i["path"]: i for i in _manifest(board, tid)["items"]}
    assert all(i["status"] == "refused" for i in items.values()), items
    assert "credential" in items[str(env)]["reason"]
    assert items[str(pem)]["reason"] == "PEM private key in the content"
    assert items[str(leak)]["reason"] == "secret scanner match"
    assert "pem" in items[str(custody)]["reason"]
    assert items["/home/someone-else/notes.md"]["reason"] == "outside the home tree"
    assert [n for n in _attachments(board, tid) if n != eb.MANIFEST_NAME] == []


def test_secret_after_a_bad_utf8_byte_is_still_scanned(board):
    """Prism 7aefee143055: one invalid UTF-8 byte must not let a file through unscanned."""
    _set_policy(board, "on")
    log = board["vhome"] / "var" / "report.log"
    log.write_bytes(b"export OPENAI_API_KEY=sk-proj-test-1234567890-fake-fixture-value\n\xff")
    tid, task = _card(board, f"log {log}")
    _attach(board, task)
    (item,) = _manifest(board, tid)["items"]
    assert (item["status"], item["reason"], item["content_scan"]) == ("refused", "secret scanner match", "lossy")


def test_agent_read_denylist_credential_stores_are_refused(board):
    """Prism 5af21df77b15: files the agent's own read guard denies (bws cache, google oauth) are never shipped,
    even when their JSON passes the content scanner."""
    _set_policy(board, "on")
    bws = board["vhome"] / "cache" / "bws_cache.json"
    oauth = board["vhome"] / "auth" / "google_oauth.json"
    for p in (bws, oauth):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text('{"secrets": {"SERVICE_LOGIN": "correct horse battery staple"}, "fetched_at": 1}',
                     encoding="utf-8")
    from agent.redact import redact_sensitive_text
    plain = oauth.read_text(encoding="utf-8")
    assert redact_sensitive_text(plain, force=True) == plain  # the scanner alone would pass it
    tid, task = _card(board, f"see {bws} and {oauth}")
    _attach(board, task)
    items = {i["path"]: i for i in _manifest(board, tid)["items"]}
    assert {i["status"] for i in items.values()} == {"refused"}, items
    assert items[str(oauth)]["reason"] == "credential store (agent read denylist)"
    assert list(_attachments(board, tid)) == [eb.MANIFEST_NAME]


_FLEET_LISTED = ("var/claude-pool/admin-token", "kanban/operator-token", "kanban/operator-token.bak",
                 "state/alloc-tokens/msa2-4", "webhook_subscriptions.json.bak", "state/backup/.gpg-passphrase",
                 "var/relay.key", "profiles/p1/kanban/operator-token", "var/Claude-Pool/Admin-Token")


@pytest.mark.parametrize("spelling", ["~/.hermes/{rel}", "{vhome}/{rel}", "~/link-{n}"])
def test_file_on_the_fleet_credential_list_is_refused_unread(board, monkeypatch, spelling):
    """t_ced069b5: a body that named a live 65-byte token, in no directory called secrets, attached it. An opaque
    token passes the content scanner, so only the name can refuse it."""
    _set_policy(board, "on")
    names = {}
    for n, rel in enumerate(_FLEET_LISTED):
        p = board["vhome"] / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("not-a-real-value\n", encoding="utf-8")
        (board["home"] / f"link-{n}").symlink_to(p)
        names[rel] = spelling.format(rel=rel, vhome=board["vhome"], n=n)
    read, reads = Path.read_bytes, []
    monkeypatch.setattr(Path, "read_bytes", lambda self: reads.append(self) or read(self))
    tid, task = _card(board, " and ".join([*names.values(), str(board["spec"])]))
    _attach(board, task)
    assert {p.resolve() for p in reads}.isdisjoint(board["vhome"] / rel for rel in _FLEET_LISTED)
    items = {i["path"]: i for i in _manifest(board, tid)["items"]}
    assert {rel: items[w]["status"] for rel, w in names.items()} == dict.fromkeys(_FLEET_LISTED, "refused")
    assert not any({"sha256", "size", "attachment"} & set(items[w]) for w in names.values())
    assert sorted(_attachments(board, tid)) == ["evidence-01-M1-result.md", eb.MANIFEST_NAME]


@pytest.mark.parametrize("name,text", [("home-mounts.json", None), ("capability-allow.json", "{"),
                                       ("capability-allow.json", '{"G4": {"secret_files": []}}'),
                                       ("home-mounts.json", '{"secret_stores": []}')])
def test_nothing_is_bundled_without_a_readable_fleet_credential_list(board, name, text):
    _set_policy(board, "on")
    listed = board["vhome"] / "fleet" / name
    listed.unlink() if text is None else listed.write_text(text, encoding="utf-8")
    tid, task = _card(board, f"Read {board['spec']}")
    _attach(board, task)
    (item,) = _manifest(board, tid)["items"]
    assert item["status"] == "refused" and "credential list is unreadable" in item["reason"]
    assert list(_attachments(board, tid)) == [eb.MANIFEST_NAME]


# t_189c0063: t_59be7254's body named two Claude Code home files as a bug subject and both were attached.
_HOME_STORES = (
    ".claude/settings.json", ".claude/.credentials.json", ".claude.json", ".claude.json.backup",
    ".codex/auth.json", ".codex/config.toml", ".netrc", ".npmrc", ".git-credentials",
    ".hermes/.env", ".hermes/state/secrets/funpay-cookies.json", ".hermes/.op-service-token",
    ".hermes/profiles/x/.env", ".hermes/profiles/x/home/.claude/settings.json",
    ".config/gh/hosts.yml", ".config/op/config", ".ssh/config", ".aws/config",
)


@pytest.mark.parametrize("spelling", ["tilde", "absolute"])
def test_home_credential_and_agent_state_paths_named_in_a_body_are_refused(board, spelling):
    """Each store is refused BY PATH with a manifest line (its plain content passes the secret scanner);
    an ordinary home file, including one elsewhere under ~/.config, still bundles."""
    _set_policy(board, "on")
    home = board["home"]
    ordinary = (".config/other/settings.json", "notes/plan.md")
    for rel in (*_HOME_STORES, *ordinary):
        p = home / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text('{"theme": "dark", "numStartups": 3}\n', encoding="utf-8")
    name = (lambda rel: f"~/{rel}") if spelling == "tilde" else (lambda rel: str(home / rel))
    tid, task = _card(board, "subject of the bug: " + " and ".join(name(r) for r in (*_HOME_STORES, *ordinary)))
    _attach(board, task)
    items = {i["path"]: i for i in _manifest(board, tid)["items"]}
    refused = {r: items[name(r)].get("reason") for r in _HOME_STORES if items[name(r)]["status"] != "refused"}
    assert refused == {}, f"bundled, not refused: {refused}"
    for rel in _HOME_STORES:
        assert items[name(rel)]["reason"] not in ("not found on the dispatch host", "secret scanner match"), rel
    assert [items[name(r)]["status"] for r in ordinary] == ["bundled", "bundled"]
    bundled = sorted(a for a in _attachments(board, tid) if a != eb.MANIFEST_NAME)
    assert bundled == sorted(items[name(r)]["attachment"] for r in ordinary)


@pytest.mark.parametrize("store,target", [(".claude", "agent-data"), (".config/gh", "gh-real")])
def test_store_symlinked_elsewhere_in_home_is_refused_by_its_real_location(tmp_path, store, target):
    """Prism 3e95d4408089: ``~/.claude`` -> ``~/agent-data``; naming ``~/agent-data/settings.json`` still refuses."""
    home = tmp_path / "home"
    _fleet_list(home / ".hermes")
    (home / target).mkdir(parents=True)
    (home / target / "settings.json").write_text('{"theme":"dark"}')
    (home / store).parent.mkdir(parents=True, exist_ok=True)
    (home / store).symlink_to(home / target)
    (home / "notes.txt").write_text("plain")
    manifest, blobs = eb.build_bundle(f"See ~/{target}/settings.json and ~/notes.txt", session_id=None, home=home)
    items = {i["path"]: i for i in manifest["items"]}
    assert items[f"~/{target}/settings.json"]["status"] == "refused", items
    assert f"~/{store}" in items[f"~/{target}/settings.json"]["reason"]
    assert items["~/notes.txt"]["status"] == "bundled"
    assert [n for n, _ in blobs] == [items["~/notes.txt"]["attachment"]]


def test_store_target_named_in_another_case_is_refused_by_file_identity(tmp_path, monkeypatch):
    """Prism 4b069cb0eb00: on case-insensitive APFS ``~/agent-data`` IS ``~/Agent-Data`` (the target of
    ``~/.claude``), but ``realpath`` keeps the spelling it was given. Modelled on Linux: ``agent-data`` is an
    alias of ``Agent-Data`` that ``realpath`` does not fold, exactly as macOS does not fold case."""
    home = tmp_path / "home"
    _fleet_list(home / ".hermes")
    (home / "Agent-Data").mkdir(parents=True)
    (home / "Agent-Data" / "settings.json").write_text('{"theme":"dark"}')
    (home / ".claude").symlink_to(home / "Agent-Data")
    (home / "agent-data").symlink_to(home / "Agent-Data")
    (home / "agent-data-other").mkdir()
    (home / "agent-data-other" / "settings.json").write_text('{"theme":"dark"}')
    alias, real_rp = str(home / "agent-data"), os.path.realpath
    monkeypatch.setattr(eb.os.path, "realpath",
                        lambda p, **kw: str(p) if str(p) == alias or str(p).startswith(alias + "/") else real_rp(p, **kw))
    manifest, blobs = eb.build_bundle("See ~/agent-data/settings.json and ~/agent-data-other/settings.json",
                                      session_id=None, home=home)
    items = {i["path"]: i for i in manifest["items"]}
    assert items["~/agent-data/settings.json"]["status"] == "refused", items
    assert "~/.claude" in items["~/agent-data/settings.json"]["reason"]
    assert items["~/agent-data-other/settings.json"]["status"] == "bundled"  # a distinct directory still bundles
    assert [n for n, _ in blobs] == [items["~/agent-data-other/settings.json"]["attachment"]]


def test_over_the_cap_is_listed_by_name_and_hash_only(board, monkeypatch):
    _set_policy(board, "on")
    monkeypatch.setattr(eb, "CAP_BYTES", 64)
    big = board["vhome"] / "cache" / "big.log"
    big.parent.mkdir(parents=True)
    big.write_bytes(b"y" * 100)
    tid, task = _card(board, f"log at {big}")
    _attach(board, task)
    (item,) = _manifest(board, tid)["items"]
    assert item["status"] == "listed" and "cap" in item["reason"]
    assert item["sha256"] == hashlib.sha256(b"y" * 100).hexdigest() and item["size"] == 100
    assert list(_attachments(board, tid)) == [eb.MANIFEST_NAME]


def test_source_message_attachments_are_bundled(board):
    _set_policy(board, "on")
    img = board["vhome"] / "cache" / "images" / "img_abc.png"
    img.parent.mkdir(parents=True)
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + bytes(range(256)))
    body = ("origin: discord Daemonarchy / #fix-sdlc (1561038985004974203) · owner go Discord msg "
            "1571908845658177596 (07:24 PT)\nfix it")
    seen = []

    def lookup(session_id, message_id):
        seen.append((session_id, message_id))
        return f"[If you need a closer look, use vision_analyze with image_url: {img}]"

    tid, task = _card(board, body)
    task.session_id = "20261017_083333_13cf5395"
    conn = board["kbc"].connect()
    try:
        manifest = eb.attach_bundle(conn, task, host="ace-ai", message_lookup=lookup)
    finally:
        conn.close()
    assert seen == [("20261017_083333_13cf5395", "1571908845658177596")]
    src = manifest["source"]
    assert (src["platform"], src["channel_id"], src["message_id"], src["message_found"]) == (
        "discord", "1561038985004974203", "1571908845658177596", True)
    assert src["permalink"] is None and "guild" in src["permalink_note"]
    (item,) = manifest["items"]
    assert item["origin"] == "message" and item["status"] == "bundled" and item["content_scan"] == "lossy"


def test_discord_permalink_in_body_is_carried():
    ref = eb.source_ref("from https://discord.com/channels/111111111111111111/222222222222222222/333333333333333333")
    assert ref["permalink"].endswith("/333333333333333333") and ref["message_id"] == "333333333333333333"


def test_toggle_off_bundles_nothing_and_reads_nothing(board, monkeypatch):
    reads = []

    def boom(*a, **k):  # maybe_attach swallows exceptions, so record the call instead of raising
        reads.append(a)
        raise AssertionError("no reads while the toggle is off")

    monkeypatch.setattr(eb, "build_bundle", boom)
    monkeypatch.setattr(eb, "state_db_lookup", boom)
    monkeypatch.setattr(eb, "_hash_file", boom)
    tid, task = _card(board, f"Read {board['spec']}")
    for value in ("off", "true", None):
        if value is None:
            board["policy"].write_text("{}", encoding="utf-8")
        else:
            _set_policy(board, value)
        assert _attach(board, task) is None
    _set_policy(board, "on")
    (board["home"] / "kill.disabled").write_text("", encoding="utf-8")
    assert _attach(board, task) is None
    assert _attachments(board, tid) == {}
    assert reads == []


def test_local_spawn_and_second_dispatch_do_not_bundle(board):
    _set_policy(board, "on")
    tid, task = _card(board, f"Read {board['spec']}")
    conn = board["kbc"].connect()
    try:
        assert eb.maybe_attach(conn, task, host=None) is None  # Studio-local worker reads the file itself
    finally:
        conn.close()
    assert _attachments(board, tid) == {}
    assert _attach(board, task) is not None
    before = set(_attachments(board, tid))
    assert _attach(board, task) is None  # one bundle per card
    assert set(_attachments(board, tid)) == before


def test_pool_worker_reads_the_bundle_through_attachment_read(board, monkeypatch, kanban_worker):
    """The read path a pool worker uses (kanban_attachment_read over the board connection) returns the bytes."""
    _set_policy(board, "on")
    tid, task = _card(board, f"Read {board['spec']}")
    _attach(board, task)
    conn = board["kbc"].connect()
    try:
        board["kb"].claim_task(conn, tid)
        run_id = board["kb"]._current_run_id(conn, tid)
    finally:
        conn.close()
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run_id))
    monkeypatch.setenv("TERMINAL_ENV", "ssh")
    from tools import kanban_tools as kt
    listed = json.loads(kt._handle_attachments({"task_id": tid}))
    by_name = {a["filename"]: a["id"] for a in listed["attachments"]}
    man = json.loads(kt._handle_attachment_read({"attachment_id": by_name[eb.MANIFEST_NAME]}))
    assert man["ok"] is True, man
    item = json.loads(man["text"])["items"][0]
    got = json.loads(kt._handle_attachment_read({"attachment_id": item["attachment_id"], "encoding": "base64"}))
    assert base64.b64decode(got["content_base64"]) == board["spec"].read_bytes()
    assert got["sha256"] == item["sha256"]


def test_dispatch_launch_calls_the_hook_only_for_pool_hosts():
    """The hook sits on the pool-host branch of _launch_claimed, next to the local-start booking."""
    import inspect
    from hermes_cli import kanban_db_dispatch as kd
    src = inspect.getsource(kd._launch_claimed)
    local = src.index("if host is None:")
    hook = src.index("maybe_attach(conn, claimed, host=host, board=board)")
    spawn = src.index("_priority_spawn(conn, claimed")
    assert local < hook < spawn


# t_3184a297: a body that merely mentioned a session index attached a 2.5 MB store. Session indexes, session
# stores and transcripts on the root and every profile home are refused BY PATH, before any read.
_SESSION_STORES = (
    ".hermes/sessions/sessions.json", ".hermes/sessions/20261211_124139_6477cd28.jsonl", ".hermes/state.db",
    ".hermes/state.db-wal", ".hermes/profiles/p1/sessions/sessions.json",
    ".hermes/profiles/p1/sessions/sub/transcript.jsonl", ".hermes/profiles/p1/state.db",
)
_PRIVATE_MARK = "PRIVATE-SESSION-CONTENT-7f3a"


def _session_home(tmp_path):
    home = tmp_path / "home"
    _fleet_list(home / ".hermes")
    for rel in (*_SESSION_STORES, ".hermes/var/oneshot/ok.md", "notes/plan.md"):
        p = home / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f'{{"title": "{_PRIVATE_MARK}", "session_key": "agent:main:discord:1"}}\n', encoding="utf-8")
    (home / "notes" / "idx.json").symlink_to(home / ".hermes/sessions/sessions.json")
    (home / "vh").symlink_to(home / ".hermes")
    return home


def _no_private_reads(monkeypatch):
    """Record every open of a session-store path; any read before the refusal fails the test."""
    reads: list[str] = []
    real_read_bytes, real_open = Path.read_bytes, open

    def guard(p):
        s = str(os.path.realpath(p))
        if "/sessions/" in s or "/state.db" in s:
            reads.append(s)

    monkeypatch.setattr(Path, "read_bytes", lambda self: (guard(self), real_read_bytes(self))[1])
    monkeypatch.setattr("builtins.open", lambda f, *a, **k: (guard(f), real_open(f, *a, **k))[1])
    return reads


@pytest.mark.parametrize("origin", ["body", "message"])
def test_session_stores_are_refused_before_any_read(tmp_path, monkeypatch, origin):
    home = _session_home(tmp_path)
    names = [f"~/{r}" for r in _SESSION_STORES] + [
        str(home / _SESSION_STORES[0]), "~/notes/idx.json", "~/vh/state.db", "~/vh/profiles/p1/sessions/sessions.json",
        "~/.hermes/Sessions/sessions.json"]
    safe = ["~/notes/plan.md", "~/.hermes/var/oneshot/ok.md"]
    text = "the session index " + " and ".join(names + safe)
    reads = _no_private_reads(monkeypatch)
    if origin == "body":
        body, lookup = text, (lambda s, m: None)
    else:
        body, lookup = "origin: discord (123456789012345678) msg 123456789012345678", (lambda s, m: text)
    manifest, blobs = eb.build_bundle(body, session_id="s1", home=home, message_lookup=lookup,
                                      hermes_root=home / ".hermes")
    items = {i["path"]: i for i in manifest["items"]}
    assert reads == []
    leaked = {n: items[n] for n in names if items[n]["status"] != "refused"}
    assert leaked == {}
    for n in names:
        assert "session" in items[n]["reason"], (n, items[n])
        assert not ({"size", "sha256", "content_scan", "attachment"} & set(items[n])), (n, items[n])
    assert [items[n]["status"] for n in safe] == ["bundled", "bundled"]
    assert len(blobs) == 2
    dumped = json.dumps(manifest)
    assert _PRIVATE_MARK not in dumped and "session_key" not in dumped


def test_session_store_refused_with_root_relative_spelling_and_no_root(tmp_path):
    home = _session_home(tmp_path)
    manifest, blobs = eb.build_bundle("see ~/.hermes/state.db", session_id=None, home=home, hermes_root=None)
    assert manifest["items"][0]["status"] == "refused" and blobs == []


def test_manually_attached_session_file_is_not_blocked(board):
    """Manual attachment stays the operator's choice: the guard is only on the automatic bundle."""
    p = board["vhome"] / "sessions" / "sessions.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("{}\n", encoding="utf-8")
    tid, _ = _card(board, "manual")
    conn = board["kbc"].connect()
    try:
        board["kb"].store_attachment_bytes(conn, tid, "sessions.json", p.read_bytes(), uploaded_by="human")
    finally:
        conn.close()
    assert "sessions.json" in _attachments(board, tid)


def test_relocated_session_store_is_refused_by_its_real_path(tmp_path, monkeypatch):
    """A ``sessions/`` dir, profile home or ``state.db`` symlinked elsewhere in the home tree is refused when the
    body names the relocated target directly, before any read (Prism b0b9590d665d)."""
    home = tmp_path / "home"
    vh = home / ".hermes"
    (vh / "profiles").mkdir(parents=True)
    _fleet_list(vh)
    ext = home / "data"  # candidates are home-tree paths only, so the relocation target lives under home
    for rel in ("sessions/sessions.json", "p2/sessions/t.jsonl", "p2/state.db", "db/main.sqlite", "ok.md"):
        (ext / rel).parent.mkdir(parents=True, exist_ok=True)
        (ext / rel).write_text(f"{_PRIVATE_MARK}\n", encoding="utf-8")
    (vh / "sessions").symlink_to(ext / "sessions")
    (vh / "profiles" / "p2").symlink_to(ext / "p2")
    (vh / "state.db").symlink_to(ext / "db" / "main.sqlite")
    names = [str(ext / r) for r in ("sessions/sessions.json", "p2/sessions/t.jsonl", "p2/state.db", "db/main.sqlite")]
    reads = _no_private_reads(monkeypatch)
    manifest, blobs = eb.build_bundle(" and ".join(names + [str(ext / "ok.md")]), session_id=None, home=home,
                                      hermes_root=vh)
    items = {i["path"]: i for i in manifest["items"]}
    assert reads == []
    assert {n: items[n]["status"] for n in names} == {n: "refused" for n in names}
    assert items[str(ext / "ok.md")]["status"] == "bundled" and len(blobs) == 1
    assert _PRIVATE_MARK not in json.dumps(manifest)


def test_relocated_store_sidecars_and_case_aliases_are_refused(tmp_path, monkeypatch):
    """SQLite sidecars created beside a relocated ``state.db`` target (Prism e8d2a1d089dc), and a case-variant
    spelling of a relocated store as a case-insensitive volume resolves it (Prism 93c18694b60c), are refused before
    any read. A sibling the store name does not prefix still bundles."""
    home = tmp_path / "home"
    vh = home / ".hermes"
    vh.mkdir(parents=True)
    _fleet_list(vh)
    ext = home / "data"
    alias = home / "DATA"  # on APFS the same dir as ``data``; on a case-sensitive fs a stand-in with the same names
    for base, rel in ((ext, "db/main.sqlite"), (ext, "db/main.sqlite-wal"), (ext, "db/main.sqlite-shm"),
                      (ext, "sessions/sessions.json"), (ext, "db/ok.md"),
                      (alias, "sessions/sessions.json"), (alias, "db/main.sqlite-wal")):
        (base / rel).parent.mkdir(parents=True, exist_ok=True)
        if not (base / rel).exists():
            (base / rel).write_text(f"{_PRIVATE_MARK}\n", encoding="utf-8")
    (vh / "sessions").symlink_to(ext / "sessions")
    (vh / "state.db").symlink_to(ext / "db" / "main.sqlite")
    names = [str(ext / "db/main.sqlite-wal"), str(ext / "db/main.sqlite-shm"),
             str(alias / "sessions/sessions.json"), str(alias / "db/main.sqlite-wal")]
    reads = _no_private_reads(monkeypatch)
    manifest, blobs = eb.build_bundle(" and ".join(names + [str(ext / "db/ok.md")]), session_id=None, home=home,
                                      hermes_root=vh)
    items = {i["path"]: i for i in manifest["items"]}
    assert reads == []
    assert {n: items[n]["status"] for n in names} == {n: "refused" for n in names}
    assert items[str(ext / "db/ok.md")]["status"] == "bundled" and len(blobs) == 1
    assert _PRIVATE_MARK not in json.dumps(manifest)


def test_case_variant_state_db_entry_is_discovered(tmp_path, monkeypatch):
    """Only ``State.DB`` exists (case-insensitive APFS: Hermes opens ``state.db`` through it). Its target and the
    target's WAL are refused before any read, though a POSIX glob for ``state.db*`` never lists the entry
    (Prism e8d2a1d089dc, round 3). A sibling still bundles."""
    home = tmp_path / "home"
    vh = home / ".hermes"
    vh.mkdir(parents=True)
    _fleet_list(vh)
    db = home / "data"
    db.mkdir()
    for n in ("main.sqlite", "main.sqlite-wal", "ok.md"):
        (db / n).write_text(f"{_PRIVATE_MARK}\n", encoding="utf-8")
    (vh / "State.DB").symlink_to(db / "main.sqlite")
    names = [str(db / "main.sqlite"), str(db / "main.sqlite-wal")]
    reads = _no_private_reads(monkeypatch)
    manifest, blobs = eb.build_bundle(" and ".join(names + [str(db / "ok.md")]), session_id=None, home=home,
                                      hermes_root=vh)
    items = {i["path"]: i for i in manifest["items"]}
    assert reads == []
    assert {n: items[n]["status"] for n in names} == {n: "refused" for n in names}
    assert items[str(db / "ok.md")]["status"] == "bundled" and len(blobs) == 1
    assert _PRIVATE_MARK not in json.dumps(manifest)


def test_the_message_of_a_deleted_chat_is_not_read(tmp_path, monkeypatch):
    """A delete removes the chat at once and its message rows after it."""
    from persistence.conversation.messages import NewMessage
    from persistence.conversation.sessions import NewSession
    from persistence_assembly import open_persistence, profile_scope
    monkeypatch.setattr(eb, "_hermes_root", lambda: tmp_path)
    with open_persistence(profile_scope(home=tmp_path)) as store:
        store.sessions.create(NewSession(session_id="s", source="cli"))
        store.messages.append("s", NewMessage(role="user", content="the text", platform_message_id="m"))
        assert eb.state_db_lookup("s", "m") == "the text"
        store.sessions.delete("s", media_root=str(tmp_path / "media"))
        assert store.maintenance.owed_deletes() and eb.state_db_lookup("s", "m") is None
