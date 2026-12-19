"""The handback's proof as a `worker-proof` PR artifact pinned to the handback head (t_3e0a8bd2)."""

from __future__ import annotations

import json

import pytest

from hermes_cli import kanban_open_pr as op
from hermes_cli import kanban_pr_freshness as fr
from hermes_cli import kanban_pr_intent as pi
from hermes_cli import kanban_pr_proof as pp

TASK = "t_3e0a8bd2"
PR_URL = "https://github.com/o/r/pull/5"
HEAD = "a" * 40
NEW_HEAD = "b" * 40
SUMMARY = ("Test · verified: pytest tests/x.py -q -> 14 passed\n"
           "revert-fails: yes -- tests/x.py::test_y failed with the fix reverted\nlive-evidence: no")


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch, tmp_path):
    monkeypatch.setattr(op, "FLEET_OWNERS", op.FLEET_OWNERS | {"o"})
    monkeypatch.setenv("KANBAN_WORKER_PR_DRAFT", str(tmp_path / "absent.json"))
    for var in ("KANBAN_PR_PROOF", "KANBAN_HANDOFF_PR_PROOF"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(pp, "library_path", lambda: None)   # in-repo writer unless a test says otherwise
    getattr(pp, "_visibility_cache", {}).clear()


class FakeGh:
    """One open PR o/r#5. ``fresh`` is the freshness gate's dict seam, ``api`` the artifact writer's gh seam."""

    def __init__(self, head=HEAD, head_ref=f"daedalus-opus/{TASK}-x", behind=0, mstate="clean"):
        self.head, self.head_ref, self.behind, self.mstate = head, head_ref, behind, mstate
        self.live_head = head          # what GitHub reports when the writer re-reads (a push moves it)
        self.puts = []                 # (name, payload)
        self.log = []                  # ordered: ("put", sha) / ("update-branch", sha)
        self.put_error = None
        self.visibility = "private"    # None = the repo read fails
        self.repo_reads = 0

    def fresh(self, *args):
        if args[0] == "-X":
            self.log.append(("update-branch", self.head))
            return {"message": "ok"}
        path = args[-1]
        if path.endswith("/pulls/5"):
            return {"draft": False, "state": "open", "head": {"sha": self.head, "ref": self.head_ref},
                    "base": {"ref": "main"}, "mergeable_state": self.mstate}
        if "/compare/" in path:
            return {"behind_by": self.behind}
        if "check-runs" in path:
            return {"check_runs": []}
        return None

    def api(self, args, stdin=None):
        if args[0] == "-X":
            if self.put_error:
                raise pp.GitHubError(self.put_error)
            payload = json.loads(stdin)
            name = args[2].rsplit("/", 1)[1]
            self.puts.append((name, payload))
            self.log.append(("put", payload["commit_oid"]))
            return json.dumps({"number": len(self.puts), "commit_oid": payload["commit_oid"], "name": name})
        if args[-1] == "repos/o/r":
            self.repo_reads += 1
            if self.visibility is None:
                raise pp.GitHubError("gh api repos/o/r: rc=1: HTTP 404")
            return json.dumps({"full_name": "o/r", "visibility": self.visibility})
        return json.dumps({"state": "open", "head": {"sha": self.live_head}})


def _proof(g, **kw):
    kw.setdefault("summary", SUMMARY)
    return pp.applier(task_id=TASK, title="worker proof", run_id=7, gh=g.api, **kw)


def _check(g, proof, refs=PR_URL, armable=("o/r#5",)):
    return fr.check(op.extract_pr_refs(refs), task_id=TASK, allow_arm=True, gh=g.fresh, armable=set(armable),
                    proof=proof, event_land=False)


# ---- acceptance: once per handback, at the right head; gh failure fail-open; moved head attaches nothing ----------

def test_attaches_once_per_handback_at_the_handback_head():
    g = FakeGh()
    proof = _proof(g)
    rep = _check(g, proof)
    assert len(g.puts) == 1
    name, payload = g.puts[0]
    assert name == "worker-proof" and payload["commit_oid"] == HEAD and payload["type"] == "generic"
    assert "Test · verified: pytest tests/x.py -q -> 14 passed" in payload["body"]
    assert "revert-fails: yes" in payload["body"] and f"head `{HEAD}`" in payload["body"]
    assert rep["prs"]["o/r#5"]["proof"].startswith("attached worker-proof #1")
    # The gate's re-arm second pass in the same handback reuses the applier: no second artifact.
    rep2 = _check(g, proof)
    assert len(g.puts) == 1 and rep2["prs"]["o/r#5"]["proof"].startswith("skipped")


def test_new_handback_at_a_new_head_attaches_a_new_version():
    g = FakeGh()
    _check(g, _proof(g))
    g.head = g.live_head = NEW_HEAD
    _check(g, _proof(g))
    assert [p["commit_oid"] for _n, p in g.puts] == [HEAD, NEW_HEAD]
    assert {n for n, _p in g.puts} == {"worker-proof"}


@pytest.mark.parametrize("how", ["github_error", "raises"])
def test_gh_failure_is_logged_and_the_handback_continues(how, caplog):
    g = FakeGh()
    if how == "github_error":
        g.put_error = "gh api -X PUT repos/o/r/pulls/5/artifacts/worker-proof: rc=1: HTTP 503"
        gh = g.api
    else:
        def gh(args, stdin=None):
            raise OSError("gh not found")
    caplog.set_level("WARNING")
    rep = _check(g, _proof(g, ) if how == "github_error" else pp.applier(task_id=TASK, summary=SUMMARY, gh=gh))
    st = rep["prs"]["o/r#5"]["proof"]
    assert st.startswith(("error:", "refused: repo visibility unreadable")) and g.puts == []   # a dead gh fails closed at the visibility read
    assert rep["prs"]["o/r#5"]["waiting"] == "waiting:fast-tier"   # (c) still ran
    assert sum("pr proof: o/r#5" in r.getMessage() for r in caplog.records) == 1


def test_proof_callable_that_raises_never_blocks():
    g = FakeGh()

    def boom(repo, number, head):
        raise RuntimeError("bad")
    rep = _check(g, boom)
    assert rep["prs"]["o/r#5"]["proof"].startswith("error: bad")


def test_moved_head_attaches_nothing():
    g = FakeGh()
    g.live_head = NEW_HEAD          # a push landed between the gate's read and the write
    rep = _check(g, _proof(g))
    assert g.puts == []
    assert rep["prs"]["o/r#5"]["proof"].startswith("refused: head moved")


def test_written_before_update_branch_moves_the_head():
    g = FakeGh(behind=50, mstate="behind")
    rep = _check(g, _proof(g))
    assert g.log == [("put", HEAD), ("update-branch", HEAD)]
    assert rep["prs"]["o/r#5"]["update_branch"] == "requested"


def test_foreign_pr_gets_nothing():
    g = FakeGh(head_ref="daedalus/t_deadbeef-other")
    rep = _check(g, _proof(g), armable=())
    assert g.puts == [] and "proof" not in rep["prs"]["o/r#5"]


def test_branch_named_for_the_card_counts_as_own_even_if_only_mentioned():
    g = FakeGh()
    _check(g, _proof(g), armable=())
    assert len(g.puts) == 1


@pytest.mark.parametrize("var", ["KANBAN_PR_PROOF", "KANBAN_HANDOFF_PR_PROOF"])
def test_kill_switch(monkeypatch, var):
    monkeypatch.setenv(var, "0")
    g = FakeGh()
    assert _proof(g) is None
    _check(g, None)
    assert g.puts == []


def test_config_kill_switch(monkeypatch):
    import hermes_cli.config as cfg
    monkeypatch.setattr(cfg, "load_config", lambda: {"kanban": {"pr_proof": False}})
    assert pp.enabled() is False


def test_no_live_github_from_pytest_without_injected_gh():
    assert pp.applier(task_id=TASK, summary="x") is None


# ---- writer: the hermes-home library when present ------------------------------------------------------------------

def test_library_writer_is_used_when_present(monkeypatch, tmp_path):
    lib = tmp_path / "pr_artifact.py"
    lib.write_text(
        "import json\nfrom pathlib import Path\nCALLS=[]\n"
        "class Refused(Exception): pass\n"
        "def attach(repo, pr, head, path, name=None, dry_run=False, gh=None):\n"
        "    if json.loads(gh([f'repos/{repo}/pulls/{pr}']))['head']['sha'] != head:\n"
        "        raise Refused('head moved')\n"
        "    out = json.loads(gh(['-X', 'PUT', f'repos/{repo}/pulls/{pr}/artifacts/{name}', '--input', '-'],\n"
        "                       stdin=json.dumps({'type': 'generic', 'body': Path(path).read_text(), 'commit_oid': head})))\n"
        "    return {'number': out['number'], 'url': 'u/' + str(out['number'])}\n", encoding="utf-8")
    monkeypatch.setattr(pp, "library_path", lambda: lib)
    g = FakeGh()
    rep = _check(g, _proof(g))
    assert rep["prs"]["o/r#5"]["proof"].startswith("attached worker-proof #1") and "(library)" in rep["prs"]["o/r#5"]["proof"]
    g2 = FakeGh()
    g2.live_head = NEW_HEAD
    rep2 = _check(g2, _proof(g2))
    assert rep2["prs"]["o/r#5"]["proof"].startswith("refused: head moved") and g2.puts == []


def test_broken_library_falls_back(monkeypatch, tmp_path):
    lib = tmp_path / "pr_artifact.py"
    lib.write_text("raise SystemExit(2)\n", encoding="utf-8")
    monkeypatch.setattr(pp, "library_path", lambda: lib)
    g = FakeGh()
    rep = _check(g, _proof(g))
    assert "(fallback)" in rep["prs"]["o/r#5"]["proof"] and len(g.puts) == 1


# ---- render -------------------------------------------------------------------------------------------------------

def test_markdown_carries_commands_tails_links_and_survives_fences():
    meta = {"commands": ["pytest -q", "~~~ fence inside ~~~~"], "tests_run": 14,
            "screenshot": "https://docs.ace/shot.png", "test_output": "x" * (pp.SECTION_CAP + 10) + "\n14 passed"}
    md = pp.build_markdown(task_id=TASK, title="<script>t</script>", run_id=1, repo="o/r", number=5, head=HEAD,
                           summary="did it <b>", metadata=meta,
                           attachments=[{"id": 9, "filename": "worker-proof.png", "size": 10}])
    assert "<script>" not in md.split("## Handback summary")[0]
    assert "tests_run: 14" in md and "https://docs.ace/shot.png" in md and "card attachment 9" in md
    assert "14 passed" in md and "bytes cut, tail kept" in md
    assert "~~~~~text" in md     # fence longer than the 4-tilde run in the commands
    assert len(md.encode()) <= pp.BODY_CAP + 64


# ---- end to end through complete_task ---------------------------------------------------------------------------------

def test_complete_task_attaches_and_a_failure_never_blocks(tmp_path, monkeypatch):
    from pathlib import Path
    from hermes_cli import kanban_db as kb
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(op, "_default_query", lambda: (lambda repo, number: {"state": "OPEN"}))
    monkeypatch.setenv("KANBAN_PRE_PR_SCRIPT", str(tmp_path / "absent.py"))
    monkeypatch.setattr("hermes_cli.kanban_survivor.preserve", lambda *a, **k: None)
    monkeypatch.setattr(pi, "applier", lambda *a, **k: None)
    monkeypatch.setattr(fr, "event_land_enabled", lambda root=None: False)
    results = {}
    real = pp.applier   # captured once: each round binds its own FakeGh (Prism 27d0be022c48)
    for label, err in (("ok", None), ("fail", "rc=1: HTTP 503 Artifact storage is temporarily unavailable")):
        g = FakeGh()
        g.put_error = err
        monkeypatch.setattr(fr, "_default_gh", lambda g=g: g.fresh)
        monkeypatch.setattr(pp, "applier", lambda g=g, **kw: real(**dict(kw, gh=g.api)))
        kb.init_db()
        with kb.connect() as conn:
            tid = kb.create_task(conn, title=f"impl {label}", assignee="daedalus", body="do it")
            g.head_ref = f"daedalus/{tid}-x"
            kb.claim_task(conn, tid)
            g.attempts = 0
            orig_api = g.api

            def counting(args, stdin=None, g=g, orig_api=orig_api):
                if args[0] == "-X":
                    g.attempts += 1
                return orig_api(args, stdin)
            g.api = counting
            assert kb.complete_task(conn, tid, result=SUMMARY, metadata={"pr_url": PR_URL, "tests_run": 3})
            status = conn.execute("SELECT status FROM tasks WHERE id = ?", (tid,)).fetchone()[0]
        results[label] = (status, list(g.puts), g.attempts)
    assert results["ok"][1] and results["ok"][1][0][1]["commit_oid"] == HEAD
    body = results["ok"][1][0][1]["body"]
    assert "tests_run: 3" in body and "Test · verified: pytest tests/x.py" in body   # result-only handback
    assert results["fail"][1] == [] and results["fail"][2] == 1     # the PUT was tried and failed
    assert results["ok"][0] == results["fail"][0]     # same transition with or without the artifact


# ---- Prism round 1 ------------------------------------------------------------------------------------------------

def test_credentials_are_redacted_before_upload():
    g = FakeGh()
    secret = "postgres://ci:example-password-1234@db.internal/app"
    tok = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    _check(g, _proof(g, summary=f"Test · verified: ok\nGH_TOKEN={tok}",
                     metadata={"output": f"DATABASE_URL={secret}", "commands": [f"curl -H 'Authorization: token {tok}'"]}))
    body = g.puts[0][1]["body"]
    assert "example-password-1234" not in body and tok not in body


def test_result_is_published_only_when_there_is_no_summary():
    assert pp.handback_text("A", "B") == "A"          # b62c54581ca4: the summary is what the worker chose to show
    assert pp.handback_text(None, "only result") == "only result"   # 31032cc0bb2c
    assert pp.handback_text("  ", "only result") == "only result"
    assert pp.handback_text(None, None) == ""


def test_lowercase_assignment_redacted_even_with_our_card_url_in_the_document():
    """Prism ef05c6be8932 r2: a URL anywhere in the document turns off the dotted/lowercase assignment rules of a
    whole-document pass, so each worker field is redacted before assembly."""
    g = FakeGh()
    _check(g, _proof(g, summary="Test · verified: ok", metadata={"pr_url": PR_URL, "output": "db_password=example-password-1234"}))
    body = g.puts[0][1]["body"]
    assert "kanban.ace/t/" in body and "example-password-1234" not in body


def test_assignment_line_redacted_when_the_summary_also_carries_a_url():
    """Prism c14a2ff5e982: a URL on another line of the same text must not switch the assignment rule off."""
    g = FakeGh()
    _check(g, _proof(g, summary="db_password=example-password-1234\nlive-evidence: https://example.com/run/42",
                     metadata={"note": "api_secret=sekrit-value-9876\nsee https://example.com/x"}))
    body = g.puts[0][1]["body"]
    assert "example-password-1234" not in body and "sekrit-value-9876" not in body
    assert "https://example.com/run/42" in body


def test_live_head_mode_pins_to_the_head_github_reports():
    g = FakeGh()
    st = _proof(g)("o/r", 5, None)
    assert st.startswith("attached") and g.puts[0][1]["commit_oid"] == HEAD


def test_writes_as_the_card_identity_and_refuses_when_unresolved(monkeypatch):
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    seen = []

    def fake_gh(args, stdin, env):
        seen.append((args, env.get("GH_TOKEN")))
        if args[-1] == "repos/o/r":
            return json.dumps({"visibility": "private"})
        if "-X" not in args:
            return json.dumps({"state": "open", "head": {"sha": HEAD}})
        return json.dumps({"number": 1, "commit_oid": HEAD})
    monkeypatch.setattr(pp, "_gh", fake_gh)
    fn = pp.applier(task_id=TASK, summary="x", identity=lambda: (False, RuntimeError("no profile")))
    assert fn("o/r", 5, HEAD).startswith("refused: card gh identity unresolved") and seen == []
    fn = pp.applier(task_id=TASK, summary="x", identity=lambda: (True, {"GH_TOKEN": "card-token"}))
    assert fn("o/r", 5, HEAD).startswith("attached")
    assert seen and all(tok == "card-token" for _a, tok in seen)


# ---- operator send-back 2026-12-18: repo visibility ------------------------------------------------------------------

LEAKY_SUMMARY = SUMMARY + "\nran on ci-box 10.37.10.5 under /home/ace/secret-path"
LEAKY_META = {"output": "tail from /srv/ci/scratch/x: 14 passed", "commands": ["ssh studio cat ~/.hermes/config.yaml"],
              "screenshot": "https://docs.ace/shot.png", "tests_run": 14, "revert_fails": "yes"}


@pytest.mark.parametrize("vis", ["public", "internal"])
def test_non_private_repo_gets_verification_lines_only(vis):
    g = FakeGh()
    g.visibility = vis
    rep = _check(g, _proof(g, summary=LEAKY_SUMMARY, metadata=LEAKY_META,
                           attachments=[{"id": 9, "filename": "studio-shot.png", "size": 10}]))
    assert len(g.puts) == 1 and g.puts[0][1]["commit_oid"] == HEAD
    body = g.puts[0][1]["body"]
    assert "Test · verified: pytest tests/x.py -q -> 14 passed" in body and "revert-fails: yes" in body
    assert "tests_run: 14" in body
    for raw in ("## Handback summary", "## Handback metadata", "## Commands and output", "~~~", "```",
                "10.37.10.5", "/home/ace", "/srv/ci", "config.yaml", "docs.ace", "kanban.ace", "studio-shot.png",
                "worker proof"):   # the card title is not published either
        assert raw not in body, raw
    assert rep["prs"]["o/r#5"]["proof"].endswith(f"[verification lines only: {vis} repo]")


def test_unreadable_visibility_attaches_nothing(caplog):
    g = FakeGh()
    g.visibility = None
    caplog.set_level("WARNING")
    rep = _check(g, _proof(g))
    st = rep["prs"]["o/r#5"]["proof"]
    assert g.puts == [] and st.startswith("refused: repo visibility unreadable for o/r")
    assert rep["prs"]["o/r#5"]["waiting"] == "waiting:fast-tier"     # the handback still went through the gate


def test_visibility_without_a_known_value_attaches_nothing():
    g = FakeGh()
    g.visibility = "weird"
    assert _proof(g)("o/r", 5, HEAD).startswith("refused: repo visibility unreadable") and g.puts == []


def test_private_repo_keeps_the_full_proof_and_visibility_is_cached():
    g = FakeGh()
    _check(g, _proof(g, summary=LEAKY_SUMMARY, metadata=LEAKY_META))
    body = g.puts[0][1]["body"]
    for full in ("## Handback summary", "## Handback metadata", "## Commands and output", "kanban.ace/t/",
                 "docs.ace/shot.png", "10.37.10.5"):
        assert full in body, full
    g.head = g.live_head = NEW_HEAD
    _check(g, _proof(g))
    assert len(g.puts) == 2 and g.repo_reads == 1      # one visibility read per repo
