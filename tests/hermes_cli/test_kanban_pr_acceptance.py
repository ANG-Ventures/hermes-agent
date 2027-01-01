"""Two lifecycle invariants, using real SQLite and a local GitHub HTTP contract."""
import argparse
import json
import os
import re
import subprocess
import sys
import threading
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_connect import connect


@pytest.fixture
def github(tmp_path, monkeypatch):
    state = {"conclusion": "success", "head": "a" * 40, "reads": 0, "requests": []}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            state["requests"].append(self.path)
            sha = state["head"]
            # ``pr_states`` answers per PR number (t_160bc2cf); ``pr_state`` is every other PR.
            num = re.search(r"number:(\d+)|/pulls/(\d+)", self.headers.get("X-Query", "") + " " + self.path)
            pr_state = state.get("pr_states", {}).get(int(next(filter(None, num.groups()))) if num else None,
                                                     state.get("pr_state"))
            if self.path == "/graphql":
                query = self.headers.get("X-Query", "")
                if "branchProtectionRule" in query and state.get("app_token"):
                    # The fleet's GitHub App token lacks Administration:read: GitHub answers
                    # HTTP 200 with a FORBIDDEN field error (measured, t_b5b407c8).
                    value = {"data": {"repository": {"pullRequest": {"baseRef": {"branchProtectionRule": None}}}},
                             "errors": [{"type": "FORBIDDEN", "message": "Resource not accessible by integration"}]}
                else:
                    value = {"data": {"repository": {"pullRequest": {
                        "headRefOid": sha, "baseRefName": "main", "state": pr_state or "OPEN",
                        "baseRef": {"branchProtectionRule": {"requiredStatusChecks": [
                            {"context": "required", "app": {"databaseId": 1}}]}}}}}}
            elif self.path.endswith("/branches/main"):
                if state.get("protection_denied"):
                    self.send_response(403)
                    self.end_headers()
                    self.wfile.write(b'{"message": "Resource not accessible by integration"}')
                    return
                value = {"name": "main", "protected": state.get("protected", True),
                         "protection": state.get("protection") or {"required_status_checks": {
                             "checks": [{"context": "required", "app_id": state.get("app_id", 1)}],
                             "contexts": ["required"]}}}
                if state.get("omit_protection"):
                    del value["protection"]
                if state.get("omit_protected"):
                    del value["protected"]
            elif "/issues/" in self.path and self.path.split("?")[0].endswith("/comments"):
                value = [state.get("comments", [])]
            elif "/rules/branches/" in self.path:
                value = [[]]
            elif "/check-runs" in self.path:
                run = {"id": 42, "name": "required", "head_sha": sha,
                       "app": {"id": 1}, "status": "in_progress" if state["conclusion"] == "pending" else "completed", "conclusion": state["conclusion"],
                       "html_url": "https://github.com/acme/repo/actions/runs/42"}
                if state.get("stale"):
                    run["head_sha"] = "b" * 40
                runs = [] if state.get("missing") else [run]
                value = [{"total_count": 100 + len(runs), "check_runs": [
                    {**run, "id": 1000 + i, "name": "optional", "conclusion": "skipped"}
                    for i in range(100)]}, {"total_count": 100 + len(runs), "check_runs": runs}]
                if state.get("race"):
                    state["race"]()
                if state.get("head_change"):
                    state["head"] = "b" * 40
            elif "/statuses" in self.path:
                value = [[{**st, "sha": sha} for st in state.get("statuses", [])]]
            elif self.path.startswith("/apps/"):
                # GET /apps/{slug}: the bot login's app id (public endpoint).
                value = {"id": state.get("apps", {}).get(self.path[len("/apps/"):]), "slug": self.path[6:]}
            elif "/pulls/" in self.path:
                merged = pr_state == "MERGED"
                value = {"head": {"sha": sha}, "state": "closed" if merged else "open", "merged": merged,
                         "merged_by": {"login": state.get("merged_by", "operator")} if merged else None,
                         "base": {"ref": "main", "repo": {"full_name": state.get("canonical", "acme/repo")}}}
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(value).encode())

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    shim = tmp_path / "bin"
    shim.mkdir()
    gh = shim / "gh"
    # Behaves like gh at the boundary the gate sees: an HTTP error or a GraphQL ``errors``
    # payload exits 1 with gh's own stderr line.
    gh.write_text(f"#!{sys.executable}\nimport json,sys,urllib.request,urllib.error\n"
                  f"u='http://127.0.0.1:{server.server_port}/'+sys.argv[2]\n"
                  "q=next((a[6:] for a in sys.argv if a.startswith('query=')), '')\n"
                  "req=urllib.request.Request(u, headers={'X-Query': ' '.join(q.split())})\n"
                  "try:\n    body=urllib.request.urlopen(req).read().decode()\n"
                  "except urllib.error.HTTPError as e:\n"
                  "    msg=json.loads(e.read().decode()).get('message','')\n"
                  "    sys.stderr.write(f'gh: {msg} (HTTP {e.code})\\n'); sys.exit(1)\n"
                  "print(body)\n"
                  "errs=json.loads(body).get('errors') if body.startswith('{') else None\n"
                  "if errs:\n    sys.stderr.write('gh: '+errs[0]['message']+'\\n'); sys.exit(1)\n")
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", str(shim) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    kb.init_db()
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.platforms("posix")
def test_no_required_checks_resolves_to_recorded_local_only(github):
    from hermes_cli.kanban_pr_acceptance import collect_acceptance

    github["protection"] = {"required_status_checks": {}}
    github["protected"] = False
    receipt = collect_acceptance("acme/repo", "https://github.com/acme/repo/pull/7")
    assert receipt["ok"] is True
    assert receipt["classification"] == "local-only"
    assert receipt["detail"] == "no repository-required checks: local-only"
    assert receipt["required"] == []
    assert receipt["head_sha"] == "a" * 40
    assert not any("/check-runs" in p for p in github["requests"])


def test_protected_branch_with_unreadable_checks_fails_closed(github):
    # Prism 3dda6c19e7d5 repro: {"name": "main", "protected": true} with no `protection` body and empty rulesets
    # must NOT resolve to local-only.
    from hermes_cli.kanban_pr_acceptance import collect_acceptance

    github["omit_protection"] = True
    receipt = collect_acceptance("acme/repo", "https://github.com/acme/repo/pull/7")
    assert receipt["ok"] is False
    assert receipt["classification"] != "local-only"
    assert "read branch protection" in receipt["detail"]
    assert not any("/check-runs" in p for p in github["requests"])


def test_branch_without_protected_flag_or_protection_fails_closed(github):
    from hermes_cli.kanban_pr_acceptance import collect_acceptance

    github["omit_protection"] = True
    github["omit_protected"] = True
    receipt = collect_acceptance("acme/repo", "https://github.com/acme/repo/pull/7")
    assert receipt["ok"] is False
    assert receipt["classification"] != "local-only"


@pytest.mark.platforms("linux")
def test_pr_completion_requires_current_required_evidence(github):
    with connect() as conn:
        for conclusion in ("failure", "pending", "cancelled", "timed_out", "action_required", "neutral", "skipped", None, "success"):
            github.update(conclusion=conclusion, head="a" * 40)
            tid = kb.create_task(conn, title="Publish", completion_contract="acme/repo")
            ok = kb.complete_task(conn, tid, result="done", metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
            assert ok is (conclusion == "success")
            task = kb.get_task(conn, tid)
            assert (task.status == "done") is ok
            receipts = [json.loads(r[0]) for r in conn.execute(
                "SELECT payload FROM task_events WHERE task_id=? AND kind='pr_acceptance'", (tid,))]
            assert receipts and receipts[-1]["head_sha"] == "a" * 40
            if not ok:
                assert task.status in {"running", "ready", "blocked", "review"}
                assert "retry" in receipts[-1]["recovery"]
                assert receipts[-1]["checks"][0]["id"] == 42
        for fault in ("missing", "stale", "head_change"):
            github.update(conclusion="success", head="a" * 40)
            github[fault] = True
            tid = kb.create_task(conn, title=fault, completion_contract="acme/repo")
            assert not kb.complete_task(conn, tid, result="done", metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
            assert kb.get_task(conn, tid).status != "done"
            github.pop(fault)
        # Omission and a sibling repository cannot downgrade the stored declaration.
        tid = kb.create_task(conn, title="publish", completion_contract="acme/repo")
        assert not kb.complete_task(conn, tid, summary="local green")
        assert not kb.complete_task(conn, tid, result="done", metadata={"published_pr": "https://github.com/other/repo/pull/7"})
        before = len(github["requests"])
        local = kb.create_task(conn, title="local", completion_contract="local-only")
        assert kb.complete_task(conn, local, summary="https://github.com/acme/repo/pull/7 is background context")
        assert len(github["requests"]) == before


@pytest.mark.platforms("linux")
def test_acceptance_receipts_and_terminal_write_share_run_ownership(github):
    with connect() as conn:
        for conclusion in ("success", "failure"):
            tid = kb.create_task(conn, title="race", completion_contract="acme/repo")
            owner = kb.claim_task(conn, tid)
            run_id = owner.current_run_id
            def reclaim():
                with connect() as rival:
                    assert kb.block_task(rival, tid, reason="Reassigned during acceptance", kind="needs_input")
                    assert kb.unblock_task(rival, tid)
                    github["replacement"] = kb.claim_task(rival, tid).current_run_id
            github.update(conclusion=conclusion, race=reclaim)
            assert not kb.complete_task(conn, tid, result="done", expected_run_id=run_id,
                metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
            assert kb.get_task(conn, tid).current_run_id == github["replacement"]
            assert github["replacement"] != run_id
            assert kb.get_task(conn, tid).status != "done"
            assert conn.execute("SELECT count(*) FROM task_events WHERE task_id=? AND kind='pr_acceptance'", (tid,)).fetchone()[0] == 0
            github.pop("race")


# --- #122689: acceptance must read the repo as the ASSIGNEE profile's gh login ---

@pytest.mark.platforms("posix")
def test_acceptance_runs_gh_as_the_assignee_profile(tmp_path, monkeypatch):
    """The gh child env carries the assignee's own GH credentials (its .env),
    never the ambient/launch residue, and an invisible repo is classified
    `auth` naming the repository — not a retryable `infra` failure."""
    from pathlib import Path

    launch_home = tmp_path / "home"
    launch_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(launch_home))
    assignee_home = launch_home / "profiles" / "b"
    assignee_home.mkdir(parents=True)
    (assignee_home / ".env").write_text("GH_TOKEN=b-token\nBWS_ACCESS_TOKEN=b-vault\n"
                                        "OP_SERVICE_ACCOUNT_TOKEN=b-op\n", encoding="utf-8")
    # Ambient residue that must NOT decide the login.
    monkeypatch.setenv("GH_TOKEN", "launch-token")
    monkeypatch.setenv("GH_CONFIG_DIR", "/nonexistent/launch/gh")

    env_dump = tmp_path / "gh_env.json"
    shim = tmp_path / "bin"
    shim.mkdir()
    gh = shim / "gh"
    gh.write_text(f"#!{sys.executable}\nimport json, os\n"
                  f"json.dump(dict(os.environ), open({str(env_dump)!r}, 'w'))\n"
                  "print(json.dumps({'data': {'repository': None}}))\n")
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", str(shim) + os.pathsep + os.environ["PATH"])
    kb.init_db()
    with connect() as conn:
        tid = kb.create_task(conn, title="as-b", completion_contract="acme/repo", assignee="b")
        assert not kb.complete_task(conn, tid, result="done",
                                    metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
        assert kb.get_task(conn, tid).status != "done"
        receipts = [json.loads(r[0]) for r in conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind='pr_acceptance'", (tid,))]
        assert receipts[-1]["classification"] == "auth"
        assert "acme/repo" in receipts[-1]["detail"]
    captured = json.loads(env_dump.read_text())
    assert captured["GH_TOKEN"] == "b-token"
    # gh never needs the profile's vault bootstrap token, even though its .env holds one.
    assert "BWS_ACCESS_TOKEN" not in captured and "OP_SERVICE_ACCOUNT_TOKEN" not in captured
    assert captured.get("GH_CONFIG_DIR") != "/nonexistent/launch/gh"
    assert "credentials" in (kb.get_task(conn, tid).last_failure_error or "")


@pytest.mark.platforms("posix")
def test_assignee_without_own_gh_login_never_falls_through_to_ambient_login(tmp_path, monkeypatch):
    """An assignee profile with no GH_TOKEN/GH_CONFIG_DIR of its own must not inherit the
    launch user's ~/.config/gh (HOME/XDG_CONFIG_HOME stay the launch process's): gh is pinned
    to a profile-owned config dir, its 'not logged in' exit is classified `auth` naming the profile."""
    launch_home = tmp_path / "home"
    launch_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(launch_home))
    assignee_home = launch_home / "profiles" / "b"
    assignee_home.mkdir(parents=True)
    (assignee_home / ".env").write_text("", encoding="utf-8")
    monkeypatch.setenv("GH_TOKEN", "launch-token")
    monkeypatch.setenv("GH_CONFIG_DIR", "/nonexistent/launch/gh")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "launch-xdg"))

    env_dump = tmp_path / "gh_env.json"
    shim = tmp_path / "bin"
    shim.mkdir()
    gh = shim / "gh"
    # Real gh: GH_CONFIG_DIR wins; a config dir without hosts.yml means "not logged in" (exit 4).
    gh.write_text(f"#!{sys.executable}\nimport json, os, pathlib, sys\n"
                  f"pathlib.Path({str(env_dump)!r}).write_text(json.dumps(dict(os.environ)), encoding='utf-8')\n"
                  "if 'GH_CONFIG_DIR' in os.environ and not os.path.exists(os.environ['GH_CONFIG_DIR']):\n"
                  "    sys.exit(4)\n"
                  "print(json.dumps({'data': {'repository': None}}))\n")
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", str(shim) + os.pathsep + os.environ["PATH"])
    kb.init_db()
    with connect() as conn:
        tid = kb.create_task(conn, title="as-b", completion_contract="acme/repo", assignee="b")
        assert not kb.complete_task(conn, tid, result="done",
                                    metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
        receipt = json.loads(conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind='pr_acceptance'", (tid,)).fetchone()[0])
    assert receipt["classification"] == "auth"
    assert "'b'" in receipt["detail"] and "no login" in receipt["detail"]
    captured = json.loads(env_dump.read_text(encoding="utf-8-sig"))
    assert captured["GH_CONFIG_DIR"] == str(assignee_home / "gh")
    assert "GH_TOKEN" not in captured and "GITHUB_TOKEN" not in captured


@pytest.mark.platforms("posix")
def test_gh_env_carries_only_gh_credentials_not_the_whole_profile_scope(tmp_path, monkeypatch):
    """#134669: gh needs only its own login, so the child env must not overlay the assignee
    profile's entire secret scope — provider keys and adapter secrets stay out — while the
    #122689 identity guarantees still hold (the assignee's own GH_TOKEN wins over ambient)."""
    from hermes_cli.kanban_pr_acceptance import _gh_env

    launch_home = tmp_path / "home"
    launch_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(launch_home))
    assignee_home = launch_home / "profiles" / "b"
    assignee_home.mkdir(parents=True)
    (assignee_home / ".env").write_text(
        "GH_TOKEN=b-token\nWEIXIN_ADAPTER_SECRET=wx-secret-xyz\nPROVIDER_API_KEY=sk-zzz-999\n",
        encoding="utf-8")
    # Ambient residue that must not decide the login.
    monkeypatch.setenv("GH_TOKEN", "launch-token")

    env = _gh_env(str(assignee_home)) or {}
    assert env["GH_TOKEN"] == "b-token"  # assignee identity preserved over ambient
    assert "WEIXIN_ADAPTER_SECRET" not in env  # non-gh profile secret stays out
    assert "PROVIDER_API_KEY" not in env  # the assignee's provider key stays out too
    # Ambient GH_CONFIG_DIR is dropped and no fail-closed pin fires (a GH_TOKEN exists),
    # so gh's config dir is simply absent from the child env.
    assert "GH_CONFIG_DIR" not in env


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("token_key", ["GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"])
def test_enterprise_only_profile_still_gets_the_fail_closed_pin(tmp_path, monkeypatch, token_key):
    """Every acceptance call targets github.com, where gh ignores the enterprise token vars and
    GH_HOST. A profile holding only an enterprise login therefore has no github.com login: it
    must get the pin, not fall through to the launcher's ~/.config/gh/hosts.yml (#134669)."""
    from hermes_cli.kanban_pr_acceptance import _gh_env

    launch_home = tmp_path / "home"
    launch_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(launch_home))
    assignee_home = launch_home / "profiles" / "b"
    assignee_home.mkdir(parents=True)
    (assignee_home / ".env").write_text(f"GH_HOST=ghe.corp\n{token_key}=ghe-token\n", encoding="utf-8")
    monkeypatch.setenv("GH_TOKEN", "launch-token")

    env = _gh_env(str(assignee_home)) or {}
    assert env.get("GH_TOKEN") != "launch-token"
    assert token_key not in env and "GH_HOST" not in env
    assert env["GH_CONFIG_DIR"] == str(assignee_home / "gh")


@pytest.mark.platforms("posix")
def test_gh_env_drops_ambient_enterprise_login_on_loginless_profile(tmp_path, monkeypatch):
    """#134669 follow-up: the enterprise login keys are on no strip list, so an ambient
    GHE token (the launcher's) surviving into a routed profile with no gh login of its
    own would satisfy the fail-closed check and run gh as the launcher — the #122689
    identity leak for GitHub Enterprise. The trio must be dropped, and the pin must fire."""
    from hermes_cli.kanban_pr_acceptance import _gh_env

    launch_home = tmp_path / "home"
    launch_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(launch_home))
    assignee_home = launch_home / "profiles" / "b"
    assignee_home.mkdir(parents=True)
    (assignee_home / ".env").write_text("OPENAI_API_KEY=sk-aaa\n", encoding="utf-8")
    # Ambient enterprise login the launcher happens to carry.
    monkeypatch.setenv("GH_HOST", "ghe.corp")
    monkeypatch.setenv("GH_ENTERPRISE_TOKEN", "launch-ghe")
    monkeypatch.setenv("GITHUB_ENTERPRISE_TOKEN", "launch-ghe-2")

    env = _gh_env(str(assignee_home)) or {}
    assert "GH_HOST" not in env and "GH_ENTERPRISE_TOKEN" not in env
    assert "GITHUB_ENTERPRISE_TOKEN" not in env
    # No login of its own survived, so the fail-closed pin fires instead of a fall-through.
    assert env["GH_CONFIG_DIR"] == str(assignee_home / "gh")


@pytest.mark.platforms("posix")
def test_gh_env_keeps_the_assignee_profiles_own_proxy(tmp_path, monkeypatch):
    """A routed child loses the launcher's .env, so a proxy in the assignee's own .env must still
    reach gh or it cannot reach github.com; a proxy is not a login, so the pin still fires."""
    from hermes_cli.kanban_pr_acceptance import _gh_env

    launch_home = tmp_path / "home"
    launch_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(launch_home))
    assignee_home = launch_home / "profiles" / "b"
    assignee_home.mkdir(parents=True)
    (assignee_home / ".env").write_text("HTTPS_PROXY=http://corp-proxy:3128\nNO_PROXY=localhost\n",
                                        encoding="utf-8")

    env = _gh_env(str(assignee_home)) or {}
    assert env["HTTPS_PROXY"] == "http://corp-proxy:3128" and env["NO_PROXY"] == "localhost"
    assert env["GH_CONFIG_DIR"] == str(assignee_home / "gh")


@pytest.mark.platforms("posix")
def test_gh_env_empty_transport_var_in_assignee_env_clears_the_inherited_one(tmp_path, monkeypatch):
    """``NO_PROXY=`` in the assignee's .env clears a shell-wide ``NO_PROXY=*`` (else gh would bypass
    the assignee's proxy); an empty login key still is no login, so the pin fires."""
    from hermes_cli.kanban_pr_acceptance import _gh_env

    launch_home = tmp_path / "home"
    launch_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(launch_home))
    monkeypatch.setenv("NO_PROXY", "*")
    assignee_home = launch_home / "profiles" / "b"
    assignee_home.mkdir(parents=True)
    (assignee_home / ".env").write_text("GH_TOKEN=\nHTTPS_PROXY=http://corp-proxy:3128\nNO_PROXY=\n",
                                        encoding="utf-8")

    env = _gh_env(str(assignee_home)) or {}
    assert env["HTTPS_PROXY"] == "http://corp-proxy:3128" and env["NO_PROXY"] == ""
    assert "GH_TOKEN" not in env and env["GH_CONFIG_DIR"] == str(assignee_home / "gh")


def test_assigned_card_with_unresolvable_profile_is_auth_not_ambient(tmp_path, monkeypatch):
    """A card assigned to a profile that no longer exists must not run gh as the completing
    process's ambient login: classification `auth` naming the profile, gh never invoked."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))  # any gh spawn would fail as infra
    kb.init_db()
    with connect() as conn:
        tid = kb.create_task(conn, title="as-ghost", completion_contract="acme/repo", assignee="ghost")
        assert not kb.complete_task(conn, tid, result="done",
                                    metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
        receipt = json.loads(conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind='pr_acceptance'", (tid,)).fetchone()[0])
    assert receipt["classification"] == "auth"
    assert "'ghost'" in receipt["detail"] and "cannot be resolved" in receipt["detail"]


# --- human-lane sentinel: the review lane (``human:apollo``) has no profile by design ---

@pytest.mark.platforms("posix")
@pytest.mark.parametrize("assignee", ["human:apollo", "human"])
def test_human_review_lane_reads_with_the_ambient_login(tmp_path, monkeypatch, assignee):
    """A review-lane card (assignee ``human:<name>`` / ``human``) is completed by the operator:
    gh runs with the ambient env (no profile overlay), the receipt records the human-lane login,
    and a successful read is never classified `auth` for want of a profile."""
    launch_home = tmp_path / "home"
    launch_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(launch_home))
    monkeypatch.setenv("GH_TOKEN", "operator-token")
    env_dump = tmp_path / "gh_env.json"
    shim = tmp_path / "bin"
    shim.mkdir()
    gh = shim / "gh"
    gh.write_text(f"#!{sys.executable}\nimport json, os\n"
                  f"json.dump(dict(os.environ), open({str(env_dump)!r}, 'w'))\n"
                  "print(json.dumps({'data': {'repository': None}}))\n")
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", str(shim) + os.pathsep + os.environ["PATH"])
    kb.init_db()
    with connect() as conn:
        tid = kb.create_task(conn, title="review-lane", completion_contract="acme/repo",
                             assignee="implementer")
        assert kb.claim_task(conn, tid) is not None
        # Keep a real implementation run when handing the card to the human lane.
        conn.execute("UPDATE tasks SET assignee=? WHERE id=?", (assignee, tid))
        conn.commit()
        kb.complete_task(conn, tid, result="done",
                         metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
        receipt = json.loads(conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind='pr_acceptance'", (tid,)).fetchone()[0])
    # gh WAS invoked (the gate did not stop at profile resolution) with the operator's env.
    captured = json.loads(env_dump.read_text())
    assert captured["GH_TOKEN"] == "operator-token"
    assert receipt["login"] == "ambient (human lane)"
    assert "cannot be resolved" not in (receipt.get("detail") or "")
    # The (null-repository) refusal is attributed to the ambient login, not a profile.
    assert "the ambient gh login" in receipt["detail"]


def test_assignee_profile_home_lane_contract(tmp_path, monkeypatch):
    """human lane -> ambient (None); a real profile -> its home; an unknown profile -> auth."""
    from hermes_cli import kanban_pr_acceptance as acc

    launch_home = tmp_path / "home"
    (launch_home / "profiles" / "daedalus").mkdir(parents=True)
    (launch_home / "profiles" / "daedalus" / ".env").write_text("", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(launch_home))
    assert acc._assignee_profile_home("human:apollo") is None
    assert acc._assignee_profile_home("human") is None
    assert acc._assignee_profile_home(None) is None
    home = acc._assignee_profile_home("daedalus")
    assert home and os.path.realpath(home) == os.path.realpath(launch_home / "profiles" / "daedalus")
    with pytest.raises(acc._GateAuthError):
        acc._assignee_profile_home("ghost-profile")
    with pytest.raises(acc._GateAuthError):
        acc._assignee_profile_home("humane")  # prefix lookalike is a profile name, not the sentinel


# --- t_73168f17: the review-hold holder (``kanban.review_hold_assignee``) is a sentinel, not a profile ---

def _hold_home(tmp_path, monkeypatch, hold):
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text(f"kanban:\n  review_hold_assignee: {hold}\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    return home


def test_review_hold_sentinel_stays_unresolvable_for_the_shared_resolver(tmp_path, monkeypatch):
    """The hold lane lives in collect_acceptance only: the resolver the pre-PR verifier shares still
    refuses the holder (as on main), so that verifier never runs under the ambient login (Prism 9eb414531cc0)."""
    from hermes_cli import kanban_pr_acceptance as acc
    _hold_home(tmp_path, monkeypatch, "_review-hold")
    assert kb.is_review_hold_assignee("_review-hold")
    with pytest.raises(acc._GateAuthError):
        acc._assignee_profile_home("_review-hold")
    resolved, exc = kb._assignee_gh_env("_review-hold")
    assert resolved is False and isinstance(exc, acc._GateAuthError)
    with pytest.raises(acc._GateAuthError):
        acc._assignee_profile_home("ghost-profile")


def _held_card(conn, hold, pr="https://github.com/acme/repo/pull/7"):
    """A card parked in the review hold: a real implementation run, then status review on the holder."""
    tid = kb.create_task(conn, title="held", completion_contract=pr, assignee="implementer")
    assert kb.claim_task(conn, tid) is not None
    conn.execute("UPDATE tasks SET status='review', assignee=? WHERE id=?", (hold, tid))
    conn.commit()
    return tid


def _last_receipt(conn, tid):
    return json.loads(conn.execute("SELECT payload FROM task_events WHERE task_id=? AND kind='pr_acceptance' "
                                   "ORDER BY id DESC LIMIT 1", (tid,)).fetchone()[0])


def _complete_held(github, tmp_path, monkeypatch, hold, assignee, pr_state):
    _hold_home(tmp_path, monkeypatch, hold)
    github.update(conclusion="success", pr_state=pr_state)
    with connect() as conn:
        tid = _held_card(conn, assignee)
        ok = kb.complete_task(conn, tid, summary="Checks passed")
        return ok, kb.get_task(conn, tid).status, _last_receipt(conn, tid)


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("hold", ["_review-hold", "parked"])
def test_review_hold_card_completes_once_its_pr_merged(github, tmp_path, monkeypatch, hold):
    """Held + MERGED + green: done, read as the ambient login; the configured name is the single source."""
    ok, status, receipt = _complete_held(github, tmp_path, monkeypatch, hold, hold, "MERGED")
    assert ok is True and status == "done"
    assert receipt["ok"] is True and receipt["login"] == "ambient (review hold)"


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("hold", ["_review-hold", "parked"])
def test_review_hold_card_with_open_green_pr_is_refused(github, tmp_path, monkeypatch, hold):
    """Held + OPEN with green required checks: refused, stays in review, not an identity failure (Prism 85ad459012cd)."""
    ok, status, receipt = _complete_held(github, tmp_path, monkeypatch, hold, hold, "OPEN")
    assert ok is False and status == "review"
    assert receipt["ok"] is False and receipt["classification"] != "auth"
    assert "review hold" in receipt["detail"] and "not merged" in receipt["detail"]
    assert "auth" not in receipt["detail"] and receipt.get("stage") != "resolve login"
    assert receipt["login"] == "ambient (review hold)"
    assert not any("/check-runs" in p for p in github["requests"])  # refused before any check is read


@pytest.mark.platforms("linux")
def test_default_hold_name_is_an_ordinary_profile_when_another_name_is_configured(github, tmp_path, monkeypatch):
    ok, status, receipt = _complete_held(github, tmp_path, monkeypatch, "parked", "_review-hold", "MERGED")
    assert ok is False and status == "review"
    assert receipt["classification"] == "auth" and "cannot be resolved" in receipt["detail"]
    assert "login" not in receipt


@pytest.mark.platforms("linux")
def test_human_lane_still_completes_on_an_open_green_pr(github, tmp_path, monkeypatch):
    """Pin: the human lane keeps accepting OPEN or MERGED."""
    ok, status, receipt = _complete_held(github, tmp_path, monkeypatch, "_review-hold", "human:apollo", "OPEN")
    assert ok is True and status == "done"
    assert receipt["login"] == "ambient (human lane)"


@pytest.mark.platforms("posix")
def test_review_hold_receipt_names_the_ambient_login(tmp_path, monkeypatch):
    """A held card's acceptance read runs gh with the ambient env and says so in the receipt."""
    from hermes_cli import kanban_pr_acceptance as acc
    _hold_home(tmp_path, monkeypatch, "_review-hold")
    monkeypatch.setenv("GH_TOKEN", "operator-token")
    env_dump = tmp_path / "gh_env.json"
    shim = tmp_path / "bin"
    shim.mkdir()
    gh = shim / "gh"
    gh.write_text(f"#!{sys.executable}\nimport json, os\n"
                  f"json.dump(dict(os.environ), open({str(env_dump)!r}, 'w'))\n"
                  "print(json.dumps({'data': {'repository': None}}))\n")
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", str(shim) + os.pathsep + os.environ["PATH"])
    receipt = acc.collect_acceptance("acme/repo", "https://github.com/acme/repo/pull/7", assignee="_review-hold")
    assert json.loads(env_dump.read_text())["GH_TOKEN"] == "operator-token"  # gh ran: no stop at profile lookup
    assert receipt["login"] == "ambient (review hold)"
    assert "cannot be resolved" not in (receipt.get("detail") or "")
    assert "the ambient gh login" in receipt["detail"]


# --- t_2315d06a: a pinned context delivered as a commit STATUS by the pinned app's bot ---
# The fleet lander posts `fleet/attribution` via the statuses API (never a check-run) while
# the ruleset pins it to the lander's integration id; GitHub accepts that status.

def _lander_status(login, type_="Bot", state="success", id_=7):
    return {"id": id_, "context": "required", "state": state,
            "target_url": None, "creator": {"login": login, "type": type_, "id": 333956532}}


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("statuses, apps, expected", [
    # pinned (app 1) + status from app 1's own bot -> satisfied (red on main: 'missing')
    ([_lander_status("lander[bot]")], {"lander": 1}, "success"),
    # pinned + a failing status from the pinned bot is still a failure, not missing
    ([_lander_status("lander[bot]", state="failure")], {"lander": 1}, "failure"),
    # pinned + HUMAN-posted status (the spoof the pin exists for) -> missing
    ([_lander_status("mallory", type_="User")], {}, "missing"),
    # pinned + a different app's bot -> missing
    ([_lander_status("other[bot]")], {"other": 99}, "missing"),
    # a Bot-typed login whose slug does not resolve -> missing
    ([_lander_status("ghost[bot]")], {}, "missing"),
])
def test_pinned_context_status_only_from_the_pinned_apps_bot(github, statuses, apps, expected):
    from hermes_cli import kanban_pr_acceptance as acc
    github.update(conclusion="success", head="a" * 40, missing=True, statuses=statuses, apps=apps)
    receipt = acc.collect_acceptance("acme/repo", "https://github.com/acme/repo/pull/7")
    assert receipt["classification"] == expected, receipt
    assert receipt["ok"] is (expected == "success")
    if expected != "missing":
        assert receipt["checks"][0]["satisfied_by"] == f"status({statuses[0]['creator']['login']})"


@pytest.mark.platforms("posix")
def test_unpinned_context_still_accepts_any_status(github, monkeypatch):
    from hermes_cli import kanban_pr_acceptance as acc
    real = acc._api

    def unpinned(endpoint, **kw):
        value = real(endpoint, **kw)
        if endpoint.endswith("/branches/main"):
            value["protection"]["required_status_checks"]["checks"][0]["app_id"] = None
        return value
    monkeypatch.setattr(acc, "_api", unpinned)
    github.update(conclusion="success", head="a" * 40, missing=True,
                  statuses=[_lander_status("someone", type_="User")])
    receipt = acc.collect_acceptance("acme/repo", "https://github.com/acme/repo/pull/7")
    assert receipt["classification"] == "success", receipt
    # no app lookup is needed for an unpinned context
    assert not any(r.startswith("/apps/") for r in github["requests"])


# --- t_b5b407c8: required checks via REST, stage-named refusals, audited break-glass waiver ---
# Measured on t_f9dc8aad: the fleet App token is refused GraphQL ``branchProtectionRule``
# (HTTP 200 + FORBIDDEN), gh exits 1 without "HTTP 403", and the gate filed it as ``infra``.

_HEAD = "a" * 40


def _breakglass(tmp_path, *, head=_HEAD, rcs=None, tree=None, body_extra="", author="operator",
                path=None, contexts=("required",), ledger_repo="acme/repo", ledger_receipt=None,
                comment_path=None, ledger_extra=None):
    """A fleet-merge break-glass attribution comment, an off-box receipt under the hermes root,
    and fleet-merge's ``merge`` ledger row binding OWNER/REPO#7@head to that receipt."""
    receipt = path or (tmp_path / "home" / "var" / "ci-box" / "offbox-repo-7.receipt")
    receipt.parent.mkdir(parents=True, exist_ok=True)
    rc = {"ruff_rc": "0", "pytest_rc": "0", "semgrep_rc": "0", "gitleaks_rc": "0", **(rcs or {})}
    receipt.write_text(f"head={head}\ntree={tree or 'repo-7-' + head[:12]}\n"
                       + "".join(f"{k}={v}\n" for k, v in rc.items()), encoding="utf-8")
    ledger = tmp_path / "home" / "state" / "merge-ledger.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    if ledger_repo:
        with ledger.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"repo": ledger_repo, "pr": 7, "head": head, "action": "merge",
                                 "attempt_id": "att1", "receipt_path": str(ledger_receipt or receipt),
                                 **(ledger_extra or {})}) + "\n")
    absent = ",".join(f"{c} (required, ABSENT on head)" for c in contexts)
    body = (f"\U0001f916 merged-by: apollo \u00b7 lane: operator \u00b7 gate: ADVISORY \u00b7 why: x"
            f" \u00b7 offbox-security-receipt: {comment_path or receipt} \u00b7 red-ci allowed [{absent}]: green receipt{body_extra}")
    return [{"id": 99, "user": {"login": author}, "body": body, "html_url": "https://github.com/acme/repo/pull/7#c99"}]


@pytest.mark.platforms("posix")
def test_app_token_without_admin_read_still_reads_required_checks(github):
    """RED on main (``infra``): required checks come from REST branch protection, which the
    App token can read; the GraphQL protection field it cannot read is no longer queried."""
    from hermes_cli import kanban_pr_acceptance as acc
    github.update(conclusion="success", head=_HEAD, app_token=True)
    receipt = acc.collect_acceptance("acme/repo", "https://github.com/acme/repo/pull/7")
    assert receipt["classification"] == "success", receipt
    assert receipt["required"] == [{"context": "required", "app_id": 1}]


@pytest.mark.platforms("posix")
def test_permission_refusal_is_auth_naming_the_stage_not_infra(github):
    from hermes_cli import kanban_pr_acceptance as acc
    github.update(conclusion="success", head=_HEAD, protection_denied=True)
    receipt = acc.collect_acceptance("acme/repo", "https://github.com/acme/repo/pull/7")
    assert receipt["classification"] == "auth", receipt
    assert receipt["stage"] == "read branch protection"
    assert "read branch protection" in receipt["detail"] and "gh:" not in receipt["detail"]


@pytest.mark.platforms("posix")
def test_infra_failure_names_stage_and_error_type(github, monkeypatch):
    from hermes_cli import kanban_pr_acceptance as acc
    real = acc._api

    def broken(endpoint, **kw):
        if "/check-runs" in endpoint:
            raise subprocess.TimeoutExpired("gh", 30)
        return real(endpoint, **kw)
    monkeypatch.setattr(acc, "_api", broken)
    github.update(conclusion="success", head=_HEAD)
    receipt = acc.collect_acceptance("acme/repo", "https://github.com/acme/repo/pull/7")
    assert receipt["classification"] == "infra"
    assert receipt["stage"] == "read check runs and statuses"
    assert receipt["error_type"] == "TimeoutExpired"


@pytest.mark.platforms("posix")
def test_transferred_repo_same_pr_is_accepted_and_recorded_without_retargeting(github):
    """The old owner's URL resolves (GitHub redirect) to the canonical repository; the
    receipt records it and the bound contract is left as written."""
    github.update(conclusion="success", head=_HEAD, canonical="newowner/repo")
    with connect() as conn:
        tid = kb.create_task(conn, title="moved", completion_contract="acme/repo")
        assert kb.complete_task(conn, tid, result="done", metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
        receipt = json.loads(conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind='pr_acceptance'", (tid,)).fetchone()[0])
        assert receipt["canonical_repo"] == "newowner/repo"
        assert kb.get_task(conn, tid).completion_contract == "https://github.com/acme/repo/pull/7"
        # A different PR is still refused against the bound contract.
        other = kb.create_task(conn, title="other", completion_contract="https://github.com/acme/repo/pull/7")
        assert not kb.complete_task(conn, other, result="done", metadata={"published_pr": "https://github.com/newowner/repo/pull/7"})


@pytest.mark.platforms("posix")
def test_merged_breakglass_with_green_receipt_waives_only_absent_checks(github, tmp_path):
    from hermes_cli import kanban_pr_acceptance as acc
    github.update(conclusion="success", head=_HEAD, missing=True, pr_state="MERGED",
                  comments=_breakglass(tmp_path))
    receipt = acc.collect_acceptance("acme/repo", "https://github.com/acme/repo/pull/7")
    assert receipt["classification"] == "success", receipt
    assert receipt["checks"][0]["classification"] == "waived"
    waiver = receipt["waiver"]
    assert waiver["kind"] == "break-glass-offbox" and waiver["merged_by"] == "operator"
    assert waiver["contexts"] == ["required"] and len(waiver["receipt_sha256"]) == 64


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("case", ["open_pr", "wrong_head", "red_rung", "wrong_tree", "not_merger",
                                  "outside_root", "context_not_listed", "failed_check", "no_comment",
                                  "no_ledger_row", "ledger_other_owner", "ledger_other_receipt",
                                  "listed_only_in_reason"])
def test_breakglass_waiver_negatives_stay_closed(github, tmp_path, case):
    from hermes_cli import kanban_pr_acceptance as acc
    kw = {}
    state = {"conclusion": "success", "head": _HEAD, "missing": True, "pr_state": "MERGED"}
    if case == "open_pr":
        state["pr_state"] = "OPEN"
    elif case == "wrong_head":
        kw["head"] = "b" * 40
    elif case == "red_rung":
        kw["rcs"] = {"pytest_rc": "1"}
    elif case == "wrong_tree":
        kw["tree"] = "other-7-" + _HEAD[:12]
    elif case == "not_merger":
        kw["author"] = "mallory"
    elif case == "outside_root":
        kw["path"] = tmp_path / "elsewhere" / "offbox.receipt"
    elif case == "context_not_listed":
        kw["contexts"] = ("sast",)
    elif case == "failed_check":
        state.update(missing=False, conclusion="failure")
    elif case == "no_ledger_row":
        kw["ledger_repo"] = None
    elif case == "ledger_other_owner":
        # Same basename/PR/head under another owner (a fork shares the head): the receipt's
        # ``tree`` cannot tell them apart, the ledger row's full OWNER/REPO does.
        kw["ledger_repo"] = "other/repo"
    elif case == "ledger_other_receipt":
        other = tmp_path / "home" / "var" / "ci-box" / "offbox-other.receipt"
        other.parent.mkdir(parents=True, exist_ok=True)
        other.write_text("x")
        kw["ledger_receipt"] = other
    elif case == "listed_only_in_reason":
        # The free-text reason after "]: " is not the list, whatever it says.
        kw.update(contexts=("sast",), body_extra=" ,required (required, ABSENT on head)")
    github.update(state, comments=[] if case == "no_comment" else _breakglass(tmp_path, **kw))
    receipt = acc.collect_acceptance("acme/repo", "https://github.com/acme/repo/pull/7")
    assert receipt["ok"] is False and "waiver" not in receipt, receipt
    assert receipt["classification"] == ("failure" if case == "failed_check" else "missing")


_BASE = "e11a385679f8eb4debe5a697256ebe5a8c4a44cc"
_ACCEPT_RED = {"accept_red_receipt": f"35 tests fail identically on main base {_BASE} (inherited)"}


@pytest.mark.platforms("posix")
def test_breakglass_accept_red_receipt_waives_red_pytest_rung(github, tmp_path):
    """fleet-merge --accept-red-receipt landed a pytest_rc=1 receipt (PR #2000 shape): the ledger
    row for the same repo/PR/head/receipt carries the override naming the 40-hex base sha.
    RED on main: any rc!=0 refuses the receipt, so the card stays ``missing``."""
    from hermes_cli import kanban_pr_acceptance as acc
    github.update(conclusion="success", head=_HEAD, missing=True, pr_state="MERGED",
                  comments=_breakglass(tmp_path, rcs={"pytest_rc": "1"}, ledger_extra=_ACCEPT_RED))
    receipt = acc.collect_acceptance("acme/repo", "https://github.com/acme/repo/pull/7")
    assert receipt["classification"] == "success", receipt
    waiver = receipt["waiver"]
    assert waiver["kind"] == "break-glass-offbox-accepted-red"
    assert waiver["accepted_red_base"] == _BASE and waiver["receipt_pytest_rc"] == "1"


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("case", ["no_override", "override_without_sha", "ruff_red", "semgrep_red",
                                  "gitleaks_red", "override_on_other_receipt_row"])
def test_breakglass_accept_red_negatives_stay_closed(github, tmp_path, case):
    """Only pytest_rc is overridable, only by the matching ledger row's 40-hex-sha override."""
    from hermes_cli import kanban_pr_acceptance as acc
    rcs, extra, kw = {"pytest_rc": "1"}, dict(_ACCEPT_RED), {}
    if case == "no_override":
        extra = {}
    elif case == "override_without_sha":
        extra = {"accept_red_receipt": "inherited from main, same failures on the base tip"}
    elif case in ("ruff_red", "semgrep_red", "gitleaks_red"):
        rcs = {case.replace("_red", "_rc"): "1"}
    elif case == "override_on_other_receipt_row":
        other = tmp_path / "home" / "var" / "ci-box" / "offbox-other.receipt"
        other.parent.mkdir(parents=True, exist_ok=True)
        other.write_text("x")
        kw["ledger_receipt"] = other
    github.update(conclusion="success", head=_HEAD, missing=True, pr_state="MERGED",
                  comments=_breakglass(tmp_path, rcs=rcs, ledger_extra=extra, **kw))
    receipt = acc.collect_acceptance("acme/repo", "https://github.com/acme/repo/pull/7")
    assert receipt["ok"] is False and "waiver" not in receipt, receipt
    assert receipt["classification"] == "missing"


@pytest.mark.platforms("posix")
def test_tampered_receipt_after_comment_is_not_trusted(github, tmp_path):
    from hermes_cli import kanban_pr_acceptance as acc
    comments = _breakglass(tmp_path)
    receipt_path = tmp_path / "home" / "var" / "ci-box" / "offbox-repo-7.receipt"
    receipt_path.write_text(receipt_path.read_text().replace("pytest_rc=0", "pytest_rc=1"))
    github.update(conclusion="success", head=_HEAD, missing=True, pr_state="MERGED", comments=comments)
    assert acc.collect_acceptance("acme/repo", "https://github.com/acme/repo/pull/7")["ok"] is False


@pytest.mark.platforms("posix")
def test_cli_names_the_acceptance_refusal_not_a_concurrency_guess(github, tmp_path):
    """The real ``hermes kanban complete`` subprocess prints the gate's classification/stage.
    RED on main: "refused while status is 'ready' (state changed concurrently?)"."""
    github.update(conclusion="success", head=_HEAD, protection_denied=True)
    with connect() as conn:
        tid = kb.create_task(conn, title="cli", completion_contract="https://github.com/acme/repo/pull/7")
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).parents[2]))
    for name in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID", "HERMES_KANBAN_OWNER_PID"):
        env.pop(name, None)
    proc = subprocess.run([sys.executable, "-m", "hermes_cli.main", "kanban", "complete", tid,
                           "--summary", "done", "--metadata",
                           json.dumps({"published_pr": "https://github.com/acme/repo/pull/7"})],
                          env=env, cwd=Path(__file__).parents[2], capture_output=True, text=True, timeout=120)
    assert proc.returncode != 0
    assert "PR acceptance refused (auth at stage 'read branch protection')" in proc.stderr, proc.stderr
    assert "changed concurrently" not in proc.stderr


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("parked", [False, True], ids=["todo", "scheduled"])
@pytest.mark.parametrize("conclusion", ["success", "failure"])
def test_operator_closes_a_human_card_whose_worker_blocked_after_the_merge(github, capsys, parked, conclusion):
    """t_7ccfade5: the worker's run ended ``blocked`` (capability), the card went to ``human:apollo`` and its contract
    names a merged PR. RED on main from both statuses: "refused while status is 'todo' (state changed concurrently?)"."""
    from hermes_cli import kanban as kcli
    github.update(conclusion=conclusion, pr_state="MERGED")
    with connect() as conn:
        tid = kb.create_task(conn, title="merged", assignee="daedalus",
                             completion_contract="https://github.com/acme/repo/pull/7")
        run_id = kb.claim_task(conn, tid).current_run_id
        assert kb.block_task(conn, tid, reason="cannot read statuses", kind="capability", expected_run_id=run_id)
        assert kb.unblock_task(conn, tid)
        assert kb.assign_task(conn, tid, "human:apollo")
        if parked:
            assert kb.schedule_task(conn, tid, wake_at=4102444800)
        assert kb.get_task(conn, tid).status == ("scheduled" if parked else "todo")
    parser = kcli.build_parser(argparse.ArgumentParser().add_subparsers(dest="_top"))
    rc = kcli.kanban_command(parser.parse_args(["complete", tid, "--summary", "merged"]))
    said = capsys.readouterr().err
    with connect() as conn:
        status = kb.get_task(conn, tid).status
    if conclusion == "success":
        assert (rc, status) == (0, "done"), said
    else:  # the acceptance gate still holds the close, and says so
        assert rc == 1 and status == ("scheduled" if parked else "todo")
        assert "PR acceptance refused (failure)" in said


@pytest.mark.platforms("posix")
def test_tilde_receipt_path_in_comment_is_expanded_then_contained(github, tmp_path, monkeypatch):
    """fleet-merge comments may name ``~/...``; it must expand before strict resolution, and
    a ``~`` path outside ``<root>/var/ci-box`` stays refused."""
    from hermes_cli import kanban_pr_acceptance as acc
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    github.update(conclusion="success", head=_HEAD, missing=True, pr_state="MERGED",
                  comments=_breakglass(tmp_path, comment_path="~/var/ci-box/offbox-repo-7.receipt"))
    receipt = acc.collect_acceptance("acme/repo", "https://github.com/acme/repo/pull/7")
    assert receipt["classification"] == "success", receipt
    assert receipt["waiver"]["receipt"] == str((tmp_path / "home" / "var" / "ci-box" / "offbox-repo-7.receipt").resolve())
    monkeypatch.setenv("HOME", str(tmp_path / "elsewhere"))
    escaped = tmp_path / "elsewhere" / "var" / "ci-box" / "offbox-repo-7.receipt"
    github.update(comments=_breakglass(tmp_path, path=escaped, comment_path="~/var/ci-box/offbox-repo-7.receipt"))
    assert acc.collect_acceptance("acme/repo", "https://github.com/acme/repo/pull/7")["ok"] is False


@pytest.mark.platforms("posix")
def test_comma_bearing_context_name_does_not_waive_its_suffix(github, tmp_path):
    """Listing ``lint,required`` must not read as a listing of ``required``."""
    from hermes_cli import kanban_pr_acceptance as acc
    github.update(conclusion="success", head=_HEAD, missing=True, pr_state="MERGED",
                  protection={"required_status_checks": {
                      "checks": [{"context": "required", "app_id": 1}, {"context": "lint,required", "app_id": 1}],
                      "contexts": ["required", "lint,required"]}},
                  comments=_breakglass(tmp_path, contexts=("lint,required",)))
    receipt = acc.collect_acceptance("acme/repo", "https://github.com/acme/repo/pull/7")
    assert receipt["ok"] is False and "waiver" not in receipt, receipt
    # Listing both, each as a whole element, is a real listing.
    github.update(comments=_breakglass(tmp_path, contexts=("lint,required", "required")))
    assert acc.collect_acceptance("acme/repo", "https://github.com/acme/repo/pull/7")["ok"] is True


@pytest.mark.platforms("posix")
def test_paren_comma_context_name_does_not_waive_its_suffix(github, tmp_path):
    """Listing only ``lint),sast`` must not read as a listing of a required, absent ``sast``."""
    from hermes_cli import kanban_pr_acceptance as acc
    github.update(conclusion="success", head=_HEAD, missing=True, pr_state="MERGED",
                  protection={"required_status_checks": {
                      "checks": [{"context": "sast", "app_id": 1}, {"context": "lint),sast", "app_id": 1}],
                      "contexts": ["sast", "lint),sast"]}},
                  comments=_breakglass(tmp_path, contexts=("lint),sast",)))
    receipt = acc.collect_acceptance("acme/repo", "https://github.com/acme/repo/pull/7")
    assert receipt["ok"] is False and "waiver" not in receipt, receipt
    github.update(comments=_breakglass(tmp_path, contexts=("lint),sast", "sast")))
    assert acc.collect_acceptance("acme/repo", "https://github.com/acme/repo/pull/7")["ok"] is True


@pytest.mark.platforms("posix")
def test_bracket_bearing_context_is_parsed_as_one_element(github, tmp_path):
    from hermes_cli import kanban_pr_acceptance as acc
    name = "ci [linux] gate"
    github.update(conclusion="success", head=_HEAD, missing=True, pr_state="MERGED",
                  protection={"required_status_checks": {
                      "checks": [{"context": name, "app_id": 1}], "contexts": [name]}},
                  comments=_breakglass(tmp_path, contexts=(name,)))
    receipt = acc.collect_acceptance("acme/repo", "https://github.com/acme/repo/pull/7")
    assert receipt["classification"] == "success" and receipt["waiver"]["contexts"] == [name], receipt


@pytest.mark.platforms("posix")
def test_context_without_app_binding_fails_closed_and_impostor_cannot_satisfy_pinned_app(github):
    """REST ``contexts`` with no ``checks`` entry has an unknown app binding: never read as
    unpinned. A same-named check from another app never satisfies a pinned context."""
    from hermes_cli import kanban_pr_acceptance as acc
    github.update(conclusion="success", head=_HEAD,
                  protection={"required_status_checks": {"checks": [], "contexts": ["required"]}})
    receipt = acc.collect_acceptance("acme/repo", "https://github.com/acme/repo/pull/7")
    assert receipt["ok"] is False and receipt["classification"] == "infra", receipt
    assert receipt["stage"] == "read branch protection"
    # Pinned to app 2; the only "required" check run comes from app 1 (the fixture's producer).
    github.update(protection={"required_status_checks": {
        "checks": [{"context": "required", "app_id": 2}], "contexts": ["required"]}})
    receipt = acc.collect_acceptance("acme/repo", "https://github.com/acme/repo/pull/7")
    assert receipt["ok"] is False and receipt["classification"] == "missing", receipt


# --- t_653fa01f: operator-lane fleet-merge posts fleet/attribution as the operator's USER ---
# Measured on t_7c67781d (home#8485 @0db5a318): status creator Kyzcreig (User), app pin 5078363,
# merged_by ang-fleet-lander[bot], comment "🤖 merged-by: apollo · lane: review · ..." by Kyzcreig.

_ATTR = "fleet/attribution"


def _operator_lane(tmp_path, *, desc="by apollo lane review gate ADVISORY", state="success",
                   creator="Kyzcreig", author="Kyzcreig", comment_lane="review", comment_agent="apollo",
                   approvers=("apollo", "apollo/operator"), retracted=False, logins=("Kyzcreig",)):
    cfg = tmp_path / "home" / "config" / "operator-approvers.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    if approvers is not None:
        body_cfg = {"approvers": list(approvers)}
        if logins is not None:
            body_cfg["operator_logins"] = list(logins)
        cfg.write_text(json.dumps(body_cfg), encoding="utf-8")
    statuses = [{"id": 10, "context": _ATTR, "state": state, "description": desc, "target_url": None,
                 "creator": {"login": creator, "type": "User", "id": 9063726}}]
    if retracted:
        statuses.append({**statuses[0], "id": 11, "state": "failure", "description": "refused: re-run"})
    body = (f"\U0001f916 merged-by: {comment_agent} · lane: {comment_lane} · gate: ADVISORY"
            " · why: x · decide: break-glass override")
    return {"conclusion": "success", "head": _HEAD, "missing": True, "pr_state": "MERGED",
            "merged_by": "ang-fleet-lander[bot]", "statuses": statuses, "apps": {},
            "protection": {"required_status_checks": {
                "checks": [{"context": _ATTR, "app_id": 5078363}], "contexts": [_ATTR]}},
            "comments": [{"id": 77, "user": {"login": author}, "body": body,
                          "html_url": "https://github.com/acme/repo/pull/7#c77"}]}


@pytest.mark.platforms("posix")
def test_operator_lane_attribution_on_merged_pr_is_accepted(github, tmp_path):
    """RED on main ('missing'): the admin-merged t_7c67781d shape completes."""
    from hermes_cli import kanban_pr_acceptance as acc
    github.update(_operator_lane(tmp_path))
    receipt = acc.collect_acceptance("acme/repo", "https://github.com/acme/repo/pull/7")
    assert receipt["ok"] is True and receipt["classification"] == "success", receipt
    check = receipt["checks"][0]
    assert check["satisfied_by"] == "operator-lane status(Kyzcreig)"
    assert check["operator_lane"]["agent"] == "apollo" and check["operator_lane"]["comment_id"] == 77
    assert "waiver" not in receipt


@pytest.mark.platforms("posix")
def test_operator_lane_card_completes_through_complete_task(github, tmp_path):
    github.update(_operator_lane(tmp_path))
    with connect() as conn:
        tid = kb.create_task(conn, title="admin merged", completion_contract="acme/repo")
        assert kb.complete_task(conn, tid, result="done",
                                metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
        assert kb.get_task(conn, tid).status == "done"


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("case", ["open_pr", "not_approver", "no_approvers_file", "bad_lane", "not_fleet_merge_desc",
                                  "failed_status", "retracted", "comment_by_other", "spoofed_login", "no_operator_logins", "comment_other_agent",
                                  "comment_other_lane", "no_comment"])
def test_operator_lane_negatives_stay_missing(github, tmp_path, case):
    from hermes_cli import kanban_pr_acceptance as acc
    kw = {}
    if case == "not_approver":
        kw["approvers"] = ("aegis/breakglass-ops",)
    elif case == "no_approvers_file":
        kw["approvers"] = None
    elif case == "bad_lane":
        kw.update(desc="by apollo lane worker gate ADVISORY", comment_lane="worker")
    elif case == "not_fleet_merge_desc":
        kw["desc"] = "looks good to me"
    elif case == "failed_status":
        kw["state"] = "failure"
    elif case == "retracted":
        kw["retracted"] = True
    elif case == "comment_by_other":
        kw["author"] = "mallory"
    elif case == "spoofed_login":        # de7aacbaa810: a write-access user posts BOTH artifacts under its own login
        kw.update(creator="mallory", author="mallory")
    elif case == "no_operator_logins":
        kw["logins"] = None
    elif case == "comment_other_agent":
        kw["comment_agent"] = "aegis/breakglass-ops"
    elif case == "comment_other_lane":
        kw["comment_lane"] = "operator"
    state = _operator_lane(tmp_path, **kw)
    if case == "open_pr":
        state["pr_state"] = "OPEN"
    if case == "no_comment":
        state["comments"] = []
    github.update(state)
    receipt = acc.collect_acceptance("acme/repo", "https://github.com/acme/repo/pull/7")
    assert receipt["ok"] is False, receipt
    assert receipt["classification"] == "missing", receipt


# --- t_d6b1d123: a PR merged outside fleet-merge (admin override) gets its attribution from
# fleet-merge --record-only, which by design never posts the status. Measured on home#10037
# @65c464bf: merged_by ang-fleet-interactive[bot], record-only ledger row gate_kind retroactive,
# operator_coverage APPROVE at the head on the land-request row, same bot posted the comment.

def _retroactive(tmp_path, *, gate_kind="retroactive", action="record-only", by="apollo", lane="operator",
                 approve=True, approve_head=_HEAD, approve_by="apollo/operator", ledger_head=_HEAD,
                 ledger_repo="acme/repo", author="ang-fleet-interactive[bot]", comment_by="apollo",
                 comment_lane="operator", statuses=None, extra_check=False, later_verdict=None):
    cfg = tmp_path / "home" / "config" / "operator-approvers.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(json.dumps({"approvers": ["apollo", "apollo/operator"], "operator_logins": ["Kyzcreig"]}),
                   encoding="utf-8")
    ledger = tmp_path / "home" / "state" / "merge-ledger.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    rows = [{"repo": ledger_repo, "pr": 7, "head": ledger_head, "by": by, "lane": lane, "gate": "RETROACTIVE",
             "gate_kind": gate_kind, "action": action, "status_state": "not-posted", "attempt_id": "retro1"}]
    if approve:
        rows.append({"event": "land-request", "repo": ledger_repo, "pr": 7, "review_head_sha": approve_head,
                     "status": "STALE", "operator_coverage": {"verdict": "APPROVE", "head_sha": approve_head,
                                                              "by": approve_by}})
    if later_verdict:    # a newer operator verdict at the same head, appended after the APPROVE
        rows.append({"event": "land-request", "repo": ledger_repo, "pr": 7, "review_head_sha": approve_head,
                     "operator_coverage": {"verdict": later_verdict, "head_sha": approve_head, "by": approve_by}})
    ledger.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    checks = [{"context": _ATTR, "app_id": 5078363}] + ([{"context": "ci", "app_id": 1}] if extra_check else [])
    body = f"\U0001f916 merged-by: {comment_by} \u00b7 lane: {comment_lane} \u00b7 gate: RETROACTIVE \u00b7 why: x"
    return {"conclusion": "success", "head": _HEAD, "missing": True, "pr_state": "MERGED",
            "merged_by": "ang-fleet-interactive[bot]", "statuses": statuses or [], "apps": {},
            "protection": {"required_status_checks": {"checks": checks, "contexts": [c["context"] for c in checks]}},
            "comments": [{"id": 88, "user": {"login": author}, "body": body,
                          "html_url": "https://github.com/acme/repo/pull/7#c88"}]}


@pytest.mark.platforms("posix")
def test_retroactive_record_only_attribution_on_merged_reviewed_head_is_accepted(github, tmp_path):
    """RED on main ('missing'): the home#10037 shape (t_d6b1d123) closes on its retroactive record."""
    from hermes_cli import kanban_pr_acceptance as acc
    github.update(_retroactive(tmp_path))
    receipt = acc.collect_acceptance("acme/repo", "https://github.com/acme/repo/pull/7")
    assert receipt["ok"] is True and receipt["classification"] == "success", receipt
    check = receipt["checks"][0]
    assert check["classification"] == "waived"
    retro = check["retroactive_attribution"]
    assert retro["kind"] == "retroactive-record-only" and retro["comment_id"] == 88
    assert retro["ledger_attempt_id"] == "retro1" and retro["approve_by"] == "apollo/operator"


@pytest.mark.platforms("posix")
def test_retroactive_card_completes_through_complete_task(github, tmp_path):
    github.update(_retroactive(tmp_path))
    with connect() as conn:
        tid = kb.create_task(conn, title="admin merged, recorded", completion_contract="acme/repo")
        assert kb.complete_task(conn, tid, result="done",
                                metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
        assert kb.get_task(conn, tid).status == "done"


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("case", ["open_pr", "no_record", "not_retroactive", "record_other_head", "record_not_approver",
                                  "record_bad_lane", "record_other_repo", "no_approve", "approve_other_head",
                                  "approve_not_approver", "comment_by_other", "comment_other_agent", "no_comment",
                                  "attribution_failed", "other_check_missing", "user_attribution_failure",
                                  "user_attribution_error", "approve_superseded", "ledger_repo_case"])
def test_retroactive_negatives_stay_refused(github, tmp_path, case):
    from hermes_cli import kanban_pr_acceptance as acc
    kw = {}
    if case == "no_record":
        kw["action"] = "merge"
    elif case == "not_retroactive":
        kw["gate_kind"] = "override"
    elif case == "record_other_head":
        kw["ledger_head"] = "c" * 40
    elif case == "record_not_approver":
        kw["by"] = "mallory"
        kw["comment_by"] = "mallory"
    elif case == "record_bad_lane":
        kw.update(lane="worker", comment_lane="worker")
    elif case == "record_other_repo":
        kw["ledger_repo"] = "acme/other"
    elif case == "no_approve":
        kw["approve"] = False
    elif case == "approve_other_head":
        kw["approve_head"] = "c" * 40
    elif case == "approve_not_approver":
        kw["approve_by"] = "mallory"
    elif case == "comment_by_other":
        kw["author"] = "mallory"
    elif case == "comment_other_agent":
        kw["comment_by"] = "aegis/breakglass-ops"
    elif case == "attribution_failed":    # a real failed attribution is never overridden by a record
        kw["statuses"] = [{"id": 5, "context": _ATTR, "state": "failure", "target_url": None,
                           "description": "refused", "creator": {"login": "ang-fleet-lander[bot]", "type": "Bot"}}]
    elif case == "other_check_missing":    # only attribution is satisfied, never CI
        kw["extra_check"] = True
    elif case in ("user_attribution_failure", "user_attribution_error"):    # Prism dbe6b95e2c87
        kw["statuses"] = [{"id": 6, "context": _ATTR, "state": case.rsplit("_", 1)[1], "target_url": None,
                           "description": "operator refused", "creator": {"login": "Kyzcreig", "type": "User"}}]
    elif case == "approve_superseded":    # Prism 61279c7e7bcd: a later REQUEST_CHANGES revokes the APPROVE
        kw["later_verdict"] = "REQUEST_CHANGES"
    elif case == "ledger_repo_case":    # the ledger repo must equal GitHub's canonical name byte-for-byte
        kw["ledger_repo"] = "ACME/Repo"
    state = _retroactive(tmp_path, **kw)
    if case == "open_pr":
        state["pr_state"] = "OPEN"
    if case == "no_comment":
        state["comments"] = []
    if case == "attribution_failed":
        state["apps"] = {"ang-fleet-lander": 5078363}
    github.update(state)
    receipt = acc.collect_acceptance("acme/repo", "https://github.com/acme/repo/pull/7")
    assert receipt["ok"] is False, receipt
    assert receipt["classification"] == ("failure" if case == "attribution_failed" else "missing"), receipt


@pytest.mark.platforms("posix")
def test_retroactive_latest_head_verdict_decides(github, tmp_path):
    """A REQUEST_CHANGES followed by an APPROVE at the same head: the newest (APPROVE) decides."""
    from hermes_cli import kanban_pr_acceptance as acc
    state = _retroactive(tmp_path, later_verdict="APPROVE")
    ledger = tmp_path / "home" / "state" / "merge-ledger.jsonl"
    rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
    rows[1]["operator_coverage"]["verdict"] = "REQUEST_CHANGES"
    ledger.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    github.update(state)
    receipt = acc.collect_acceptance("acme/repo", "https://github.com/acme/repo/pull/7")
    assert receipt["ok"] is True and receipt["checks"][0]["classification"] == "waived", receipt


# --- t_160bc2cf: a bare-repo contract binds only to the card's routed own PR, on every lane ---

_OWN, _SIBLING = "https://github.com/acme/repo/pull/7", "https://github.com/acme/repo/pull/8"


def _routed_bare_card(conn, assignee, routed=("acme/repo#7",), own=None):
    """Contract ``acme/repo``; the open-PR route recorded ``routed`` (own PRs: ``own``, default ``routed``)."""
    tid = kb.create_task(conn, title="routed", completion_contract="acme/repo", assignee="implementer")
    run = kb.claim_task(conn, tid)
    assert run is not None
    if routed:
        conn.execute("UPDATE task_runs SET metadata=? WHERE task_id=?",
                     (json.dumps({"auto_routed_open_prs": list(routed), "own_prs": list(own or routed)}), tid))
    conn.execute("UPDATE tasks SET status='review', assignee=? WHERE id=?", (assignee, tid))
    conn.commit()
    return tid


def _contract(conn, tid):
    return conn.execute("SELECT completion_contract FROM tasks WHERE id=?", (tid,)).fetchone()[0]


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("assignee", ["_review-hold", "human:apollo"])
def test_bare_contract_refuses_a_sibling_pr_while_routed_on_its_own(github, tmp_path, monkeypatch, assignee):
    """Own PR 7 OPEN, sibling PR 8 MERGED + green, no survivor claim: refused, contract not rewritten."""
    from hermes_cli.kanban_open_pr import RoutedPrOpenError
    _hold_home(tmp_path, monkeypatch, "_review-hold")
    github.update(conclusion="success", pr_states={7: "OPEN", 8: "MERGED"})
    with connect() as conn:
        tid = _routed_bare_card(conn, assignee)
        with pytest.raises(RoutedPrOpenError) as exc:
            kb.complete_task(conn, tid, summary="Checks passed", metadata={"published_pr": _SIBLING})
        assert str(exc.value).count("\n") == 0
        assert "routed to review on PR acme/repo#7" in str(exc.value) and "--abandon-routed-pr" in str(exc.value)
        assert _contract(conn, tid) == "acme/repo"
        assert kb.get_task(conn, tid).status == "review"
        assert conn.execute("SELECT count(*) FROM task_events WHERE task_id=? AND kind='pr_acceptance'",
                            (tid,)).fetchone()[0] == 0


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("assignee", ["_review-hold", "human:apollo"])
def test_bare_contract_binds_its_own_routed_pr_once_merged(github, tmp_path, monkeypatch, assignee):
    _hold_home(tmp_path, monkeypatch, "_review-hold")
    github.update(conclusion="success", pr_states={7: "MERGED", 8: "MERGED"})
    with connect() as conn:
        tid = _routed_bare_card(conn, assignee)
        assert kb.complete_task(conn, tid, summary="Checks passed", metadata={"published_pr": _OWN}) is True
        assert kb.get_task(conn, tid).status == "done"
        assert _contract(conn, tid) == _OWN


@pytest.mark.platforms("linux")
def test_bare_contract_without_a_routed_pr_binds_the_named_pr(github, tmp_path, monkeypatch):
    """D-2: no routed own PR recorded binds as before (first named PR, once)."""
    _hold_home(tmp_path, monkeypatch, "_review-hold")
    github.update(conclusion="success", pr_states={7: "OPEN", 8: "MERGED"})
    with connect() as conn:
        tid = _routed_bare_card(conn, "_review-hold", routed=())
        assert kb.complete_task(conn, tid, summary="Checks passed", metadata={"published_pr": _SIBLING}) is True
        assert kb.get_task(conn, tid).status == "done"
        assert _contract(conn, tid) == _SIBLING


@pytest.mark.platforms("linux")
def test_abandon_routed_pr_lets_a_sibling_bind_with_its_audit(github, tmp_path, monkeypatch):
    """D-3: --abandon-routed-pr is the way past, and writes the routed_pr_abandoned record in the done txn."""
    _hold_home(tmp_path, monkeypatch, "_review-hold")
    github.update(conclusion="success", pr_states={7: "OPEN", 8: "MERGED"})
    with connect() as conn:
        tid = _routed_bare_card(conn, "_review-hold")
        assert kb.complete_task(conn, tid, summary="Checks passed", metadata={"published_pr": _SIBLING},
                                abandon_routed_pr="#7 superseded by #8") is True
        assert kb.get_task(conn, tid).status == "done"
        assert _contract(conn, tid) == _SIBLING
        rows = conn.execute("SELECT payload FROM task_events WHERE task_id=? AND kind='routed_pr_abandoned'",
                            (tid,)).fetchall()
        assert [json.loads(r[0]) for r in rows] == [{"prs": ["acme/repo#7"], "reason": "#7 superseded by #8"}]


@pytest.mark.platforms("linux")
def test_a_merged_own_pr_that_did_not_route_cannot_bind(github, tmp_path, monkeypatch):
    """Prism e0840d9af320: own_prs [8 merged, 7 open], route on 7 only: naming 8 is refused."""
    from hermes_cli.kanban_open_pr import RoutedPrOpenError
    _hold_home(tmp_path, monkeypatch, "_review-hold")
    github.update(conclusion="success", pr_states={7: "OPEN", 8: "MERGED"})
    with connect() as conn:
        tid = _routed_bare_card(conn, "_review-hold", own=("acme/repo#8", "acme/repo#7"))
        with pytest.raises(RoutedPrOpenError):
            kb.complete_task(conn, tid, summary="Checks passed", metadata={"published_pr": _SIBLING})
        assert _contract(conn, tid) == "acme/repo"
        assert kb.get_task(conn, tid).status == "review"


@pytest.mark.platforms("linux")
def test_a_routed_pr_spelled_in_another_case_still_guards_the_bind(github, tmp_path, monkeypatch):
    """Prism 33b839b4cd5a: route list `Acme/Repo#7`, own_prs `acme/repo#7`: the same PR, so naming #8 is refused."""
    from hermes_cli.kanban_open_pr import RoutedPrOpenError
    _hold_home(tmp_path, monkeypatch, "_review-hold")
    github.update(conclusion="success", pr_states={7: "OPEN", 8: "MERGED"})
    with connect() as conn:
        tid = _routed_bare_card(conn, "_review-hold", routed=("Acme/Repo#7",), own=("acme/repo#7",))
        with pytest.raises(RoutedPrOpenError):
            kb.complete_task(conn, tid, summary="Checks passed", metadata={"published_pr": _SIBLING})
        assert _contract(conn, tid) == "acme/repo"
        assert kb.get_task(conn, tid).status == "review"


@pytest.mark.platforms("linux")
def test_a_refused_abandon_leaves_the_bare_contract_and_no_audit(github, tmp_path, monkeypatch):
    """Prism a317e7f1c844: abandon naming open #8 is refused and binds nothing; once #8 merges a retry
    without the reason is still refused, and with it the bind and the audit land together."""
    from hermes_cli.kanban_open_pr import RoutedPrOpenError
    _hold_home(tmp_path, monkeypatch, "_review-hold")
    github.update(conclusion="success", pr_states={7: "OPEN", 8: "OPEN"})
    audit = "SELECT payload FROM task_events WHERE task_id=? AND kind='routed_pr_abandoned'"
    with connect() as conn:
        tid = _routed_bare_card(conn, "_review-hold")
        assert kb.complete_task(conn, tid, summary="Checks passed", metadata={"published_pr": _SIBLING},
                                abandon_routed_pr="use #8") is False
        assert _contract(conn, tid) == "acme/repo"
        assert conn.execute(audit, (tid,)).fetchall() == []
        github.update(pr_states={7: "OPEN", 8: "MERGED"})
        with pytest.raises(RoutedPrOpenError):
            kb.complete_task(conn, tid, summary="Checks passed", metadata={"published_pr": _SIBLING})
        assert _contract(conn, tid) == "acme/repo" and kb.get_task(conn, tid).status == "review"
        assert kb.complete_task(conn, tid, summary="Checks passed", metadata={"published_pr": _SIBLING},
                                abandon_routed_pr="use #8") is True
        assert _contract(conn, tid) == _SIBLING and kb.get_task(conn, tid).status == "done"
        assert [json.loads(r[0]) for r in conn.execute(audit, (tid,)).fetchall()] == [
            {"prs": ["acme/repo#7"], "reason": "use #8"}]


# --- t_db947ef8: the bind follow-ups left open when PR 624 landed ---

_NINE = "https://github.com/acme/repo/pull/9"


def _pr_states_oracle(monkeypatch, states):
    """The PR-state oracle kanban_open_pr reads (None inside pytest): answers ``states`` per PR number."""
    from hermes_cli import kanban_open_pr as _open_pr
    monkeypatch.setattr(_open_pr, "_default_query", lambda: lambda repo, number: {"state": states[number]})


@pytest.mark.platforms("linux")
def test_a_refused_completion_on_a_routed_card_leaves_the_contract_bare(github, tmp_path, monkeypatch):
    """Item 1 probe row: own [8 merged, 9 closed unmerged], routed on 9. Naming 9 is refused and the contract stays
    bare (it used to bind to 9 and pin the card); naming 8 alone is refused and offers only the abandon option
    (D-2); naming 8 with a reason goes done with its record."""
    from hermes_cli.kanban_open_pr import RoutedPrOpenError
    _hold_home(tmp_path, monkeypatch, "_review-hold")
    github.update(conclusion="success", pr_states={8: "MERGED", 9: "CLOSED"})
    _pr_states_oracle(monkeypatch, {8: "MERGED", 9: "CLOSED"})
    audit = "SELECT payload FROM task_events WHERE task_id=? AND kind='routed_pr_abandoned'"
    with connect() as conn:
        tid = _routed_bare_card(conn, "_review-hold", routed=("acme/repo#9",), own=("acme/repo#8", "acme/repo#9"))
        assert kb.complete_task(conn, tid, summary="Checks passed", metadata={"published_pr": _NINE}) is False
        assert _contract(conn, tid) == "acme/repo" and kb.get_task(conn, tid).status == "review"
        with pytest.raises(RoutedPrOpenError) as exc:
            kb.complete_task(conn, tid, summary="Checks passed", metadata={"published_pr": _SIBLING})
        assert "--abandon-routed-pr" in str(exc.value) and "name that PR" not in str(exc.value)
        assert _contract(conn, tid) == "acme/repo"
        assert kb.complete_task(conn, tid, summary="Checks passed", metadata={"published_pr": _SIBLING},
                                abandon_routed_pr="#9 was a proof PR") is True
        assert _contract(conn, tid) == _SIBLING and kb.get_task(conn, tid).status == "done"
        assert [json.loads(r[0]) for r in conn.execute(audit, (tid,)).fetchall()] == [
            {"prs": ["acme/repo#9"], "reason": "#9 was a proof PR"}]


@pytest.mark.platforms("linux")
def test_the_refusal_still_offers_the_routed_pr_while_one_is_not_closed(github, tmp_path, monkeypatch):
    """D-2 boundary: routed 7 OPEN, so naming it is still a way out and the line keeps suggesting it."""
    from hermes_cli.kanban_open_pr import RoutedPrOpenError
    _hold_home(tmp_path, monkeypatch, "_review-hold")
    github.update(conclusion="success", pr_states={7: "OPEN", 8: "MERGED"})
    _pr_states_oracle(monkeypatch, {7: "OPEN", 8: "MERGED"})
    with connect() as conn:
        tid = _routed_bare_card(conn, "_review-hold")
        with pytest.raises(RoutedPrOpenError) as exc:
            kb.complete_task(conn, tid, summary="Checks passed", metadata={"published_pr": _SIBLING})
        assert "name that PR in published_pr" in str(exc.value) and "--abandon-routed-pr" in str(exc.value)


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("route_value", [True, 3, "acme/repo#7", {"acme/repo#7": 1}, ["acme/repo#7", 7]])
def test_a_malformed_route_value_counts_as_no_routed_pr(github, tmp_path, monkeypatch, route_value):
    """Prism 33b839b4cd5a (P2): a run whose auto_routed_open_prs is not a list of strings must not raise on
    completion of the card; that run records no routed PR (D-3)."""
    with connect() as conn:
        tid = kb.create_task(conn, title="malformed", assignee="implementer")
        assert kb.claim_task(conn, tid) is not None
        conn.execute("UPDATE task_runs SET metadata=? WHERE task_id=?",
                     (json.dumps({"auto_routed_open_prs": route_value, "own_prs": []}), tid))
        conn.commit()
        assert kb._routed_own_prs(conn, tid) == [] and kb._routed_own_prs(conn, tid, routed_only=True) == []
        assert kb.complete_task(conn, tid, summary="done: nothing to publish") is True
        assert kb.get_task(conn, tid).status == "done"


@pytest.mark.platforms("linux")
def test_the_abandon_record_names_every_routed_pr_the_completion_skipped(github, tmp_path, monkeypatch):
    """Prism e0840d9af320 (P2): routed on 7 and 9; the closed-unmerged guard already recorded 7 (closed, with its
    record); 9 open; completed on 8 with a reason. The record names 7 AND 9 (D-4)."""
    from hermes_cli import kanban_open_pr as _open_pr
    _hold_home(tmp_path, monkeypatch, "_review-hold")
    github.update(conclusion="success", pr_states={7: "CLOSED", 8: "MERGED", 9: "OPEN"})
    real = _open_pr.enforce_not_closed_unmerged

    def guard(task_id, *texts, abandoned_out=None, **kw):
        # The earlier guard's own result for this card: 7 closed unmerged, exempted by its terminal record.
        abandoned_out.extend(_open_pr.extract_pr_refs("acme/repo#7"))
        return real(task_id, *texts, abandoned_out=None, **kw) or []
    monkeypatch.setattr(_open_pr, "enforce_not_closed_unmerged", guard)
    audit = "SELECT payload FROM task_events WHERE task_id=? AND kind='routed_pr_abandoned'"
    with connect() as conn:
        tid = _routed_bare_card(conn, "_review-hold", routed=("acme/repo#7", "acme/repo#9"))
        assert kb.complete_task(conn, tid, summary="Checks passed", metadata={"published_pr": _SIBLING},
                                abandon_routed_pr="replaced by #8") is True
        assert kb.get_task(conn, tid).status == "done"
        rows = [json.loads(r[0]) for r in conn.execute(audit, (tid,)).fetchall()]
        assert len(rows) == 1 and rows[0]["reason"] == "replaced by #8"
        assert sorted(rows[0]["prs"]) == ["acme/repo#7", "acme/repo#9"]


@pytest.mark.platforms("linux")
def test_the_abandoned_sibling_path_reads_a_verified_superseder(github, tmp_path, monkeypatch):
    """Prism a317e7f1c844 (P2): the named sibling 8 is closed unmerged with its content verified on main. The
    abandoned-sibling path gives the same receipt as the normal bind: superseded, not a refused read (D-5)."""
    from hermes_cli.kanban_pr_acceptance_store import prepare_acceptance
    _hold_home(tmp_path, monkeypatch, "_review-hold")
    github.update(conclusion="success", pr_states={7: "OPEN", 8: "CLOSED"})
    cover = [{"pr": "acme/repo#8", "sha": "c" * 40}]
    closed = lambda _repo, n: {"state": {7: "OPEN", 8: "CLOSED"}[n]}  # noqa: E731
    with connect() as conn:
        tid = _routed_bare_card(conn, "_review-hold")
        acceptance = prepare_acceptance(conn, tid, None, {"published_pr": _SIBLING}, superseded=cover,
                                        routed=["acme/repo#7"], abandoned=True, query_fn=closed)
        assert acceptance[1]["ok"] is True and acceptance[1]["classification"] == "superseded", acceptance
        assert acceptance[1]["superseded_by"] == "c" * 40 and acceptance[2] == _SIBLING
        assert _contract(conn, tid) == "acme/repo"
        unrouted = _routed_bare_card(conn, "_review-hold", routed=())
        normal = prepare_acceptance(conn, unrouted, None, {"published_pr": _SIBLING}, superseded=cover,
                                    query_fn=closed)
        assert normal[1]["classification"] == "superseded"


@pytest.mark.platforms("linux")
def test_a_verified_superseder_does_not_accept_an_open_or_unread_pr(github, tmp_path, monkeypatch):
    """Prism a4a5000f339f (P1): the content gate checks the diff, not the PR's state. Routed on OPEN 7, the
    abandoned sibling 8 is OPEN (or its state unreadable) with a content cover: normal acceptance runs, which
    refuses an unmerged PR, so the card is not marked done on an open sibling."""
    from hermes_cli.kanban_pr_acceptance_store import prepare_acceptance
    _hold_home(tmp_path, monkeypatch, "_review-hold")
    github.update(conclusion="success", pr_states={7: "OPEN", 8: "OPEN"})
    cover = [{"pr": "acme/repo#8", "sha": "c" * 40}]
    for oracle in (lambda _repo, _n: {"state": "OPEN"}, lambda _repo, _n: None, None):
        with connect() as conn:
            tid = _routed_bare_card(conn, "_review-hold")
            acceptance = prepare_acceptance(conn, tid, None, {"published_pr": _SIBLING}, superseded=cover,
                                            routed=["acme/repo#7"], abandoned=True, query_fn=oracle)
            assert acceptance[1]["classification"] != "superseded", acceptance
            assert acceptance[1]["ok"] is False and acceptance[2] == _SIBLING
            assert _contract(conn, tid) == "acme/repo"


@pytest.mark.platforms("linux")
def test_an_unrouted_card_still_binds_the_first_named_pr_once(github, tmp_path, monkeypatch):
    """Guard (D-1 unchanged case): no routed own PR. Naming 7 (open) is refused and binds 7; naming 8 (merged)
    afterwards is refused: a retry cannot swap in a green sibling."""
    _hold_home(tmp_path, monkeypatch, "_review-hold")
    github.update(conclusion="success", pr_states={7: "OPEN", 8: "MERGED"})
    with connect() as conn:
        tid = _routed_bare_card(conn, "_review-hold", routed=())
        assert kb.complete_task(conn, tid, summary="Checks passed", metadata={"published_pr": _OWN}) is False
        assert _contract(conn, tid) == _OWN
        assert kb.complete_task(conn, tid, summary="Checks passed", metadata={"published_pr": _SIBLING}) is False
        assert _contract(conn, tid) == _OWN and kb.get_task(conn, tid).status == "review"
