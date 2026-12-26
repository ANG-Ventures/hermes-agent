"""``scripts/linear_rebuild_check.py`` against the offline fake: the daily proof that a Linear board can be rebuilt."""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
from pathlib import Path

import pytest

from hermes_cli import env_loader, kanban_db as kb, kanban_linear_quota as lq, kanban_linear_transport as lt
from tests.hermes_cli.test_kanban_linear_drift import Board
from tests.hermes_cli.test_kanban_linear_w5 import cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")
SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "linear_rebuild_check.py"


@pytest.fixture
def run(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(env_loader, "load_hermes_dotenv", list)
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    spec = importlib.util.spec_from_file_location("linear_rebuild_check", SCRIPT)
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)

    def go(*argv: str, sleep=lambda _: None):
        lt._MEMO.clear()
        capsys.readouterr()
        before = dict(os.environ)
        rc = script.main(["--tries", "2", *argv], sleep=sleep)
        assert dict(os.environ) == before and not list(scratch.iterdir())   # nothing of the rebuild is left
        said = capsys.readouterr()
        return rc, said.out + said.err
    return go


def _files() -> dict:
    root = kb.kanban_home()
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def _comment_deleted(board: Board) -> None:
    del board.fake.comments[board.comment(board.card)]


@pytest.mark.parametrize("extra, checkpoint, says", [
    ("", True, "completeness=matched-to-checkpoint"),
    ("        checkpoint_as_of: true\n", True, "completeness=partial-as-of-checkpoint"),
    ("", False, "completeness=unknown")])
def test_a_healthy_board_passes_and_nothing_is_written(
        tmp_path, monkeypatch, run, extra, checkpoint, says):
    board = Board(tmp_path, monkeypatch, extra=extra, checkpoint=checkpoint)
    files, n = _files(), len(board.fake.http)
    rc, said = run()
    assert rc == 0 and said.startswith("PASS default: staged=4 comments=4 active_links=1") and says in said, said
    assert _files() == files and set(board.fake.http[n:]) == {"Viewer", "RecoveryIssues"}


def test_a_deleted_comment_fails_it_with_the_reason_until_the_sync_has_sent_it_again(
        tmp_path, monkeypatch, run):
    board = Board(tmp_path, monkeypatch)
    _comment_deleted(board)
    rc, said = run()
    assert rc == 1 and said == (f"FAIL default: exit 3: kanban: recovery refused; completeness=unknown: issue "
                                f"{board.issue(board.card)['id']}: missing or multiply bound comment (try 2 of 2)\n")
    rc, said = run(sleep=lambda _: board.sync())   # the scheduled sync runs between two tries
    assert rc == 0 and "(try 2 of 2)" in said, said


def test_a_board_with_an_unsent_change_waits_for_the_sync(tmp_path, monkeypatch, run):
    board = Board(tmp_path, monkeypatch)
    cli("comment", board.card, "not sent yet")
    rc, said = run()
    assert rc == 1 and "checkpoint is pending" in said, said
    assert run(sleep=lambda _: board.sync())[0] == 0


def test_a_lost_checkpoint_is_less_than_promised(tmp_path, monkeypatch, run):
    Board(tmp_path, monkeypatch)
    next(kb.kanban_home().glob("*linear-checkpoint.json")).unlink()
    rc, said = run()
    assert rc == 1 and "completeness=unknown, promised matched-to-checkpoint" in said, said


def test_a_pause_for_the_quota_is_shared_with_linear_sync_both_ways(tmp_path, monkeypatch, run):
    real, board = lt.build, Board(tmp_path, monkeypatch)
    source = lt.CachedToken("client-synthetic", "secret-synthetic", lambda: ("token-synthetic", 1e9))
    monkeypatch.setattr(lt, "build", lambda e, **_: real(e, post=lambda *a: door[-1](*a), token_source=source))
    door, quota, n = [board.fake.post], lq.Quota(source), len(board.fake.http)
    quota.refused({"retry-after": "120"})   # by another process
    rc, said = run()
    assert rc == 1 and "linear_quota_paced: until " in said and len(board.fake.http) == n, said
    quota.file.path().unlink()
    limited = json.dumps({"errors": [{"extensions": {"code": "RATELIMITED"}}]}).encode()
    door.append(lambda *_: (429, {"retry-after": "120"}, limited))
    assert run()[0] == 1 and quota.wait_until() > lq.now()   # what the next linear-sync reads
    door.pop()
    quota.file.path().unlink()
    assert run()[0] == 0 and quota.left()


def test_what_cannot_be_checked_is_refused_and_no_linear_board_is_no_failure(tmp_path, monkeypatch, run):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_KANBAN_HOME", raising=False)
    config = tmp_path / "config.yaml"
    config.write_text("kanban: {}\n", encoding="utf-8")
    assert run() == (0, "no board is routed to linear\n")
    assert run("--board", "elsewhere")[0] == 2
    config.write_text("kanban: [unclosed\n", encoding="utf-8")
    rc, said = run()
    assert rc == 2 and "config cannot be read" in said, said
