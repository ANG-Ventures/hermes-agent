"""A patch may edit some files the read rules refuse (a project .env). Its reply must say only whether it was applied."""

import json
import os
import shutil

import pytest

from terminal_backends.local import LocalEnvironment
from tools.builtin.files import tool as file_tools
from tools.builtin.files import v4a
from tools.builtin.files.models import WriteResult
from tools.builtin.files.operations import ShellFileOperations
from tools.builtin.files.search import Searcher
from tools.builtin.files.tool import patch_tool, read_file_tool

pytestmark = pytest.mark.platforms("linux", "macos")
LANES = pytest.mark.parametrize("lane", ["native", "shell"])
ENV = "A=1\nDB=SECRETdb\nC=3\nC=3\n"


@pytest.fixture
def work(tmp_path, monkeypatch, request):
    lane = request.node.callspec.params.get("lane", "native") if hasattr(request.node, "callspec") else "native"
    monkeypatch.setenv("TERMINAL_ENV", "local")
    monkeypatch.setenv("TERMINAL_CWD", str(tmp_path))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    monkeypatch.setenv("HERMES_NATIVE_FILE_READ", "1" if lane == "native" else "0")
    (tmp_path / ".env").write_text(ENV, encoding="utf-8")
    return tmp_path


def _v4a(*body: str, task: str = "t-refused") -> dict:
    return json.loads(patch_tool(patch="\n".join(["*** Begin Patch", *body, "*** End Patch"]), task_id=task))


def _update(path, *hunks: str) -> str:
    return "\n".join([f"*** Update File: {path}", *(f"@@\n{hunk}" for hunk in hunks)])


def _replace(path, old: str, new: str, task: str = "t-refused") -> dict:
    return json.loads(patch_tool(path=str(path), old_string=old, new_string=new, task_id=task))


@LANES
@pytest.mark.parametrize("start", ["file", "link", "repeated table"])
def test_a_parser_message_does_not_quote_a_refused_file(work, lane, start):
    """TOML names the key it cannot declare twice, and the key was text of the .env."""
    source, target = work / ".env", work / "x.toml"
    hunks = ["-A=1\n+a={}", "-DB=\n+[a.", "-\n-C=3\n+]\n+C=3"]
    source.write_text("A=1\nDB=SECRETdb\nC=3", encoding="utf-8")
    if start == "repeated table":
        source.write_text("A=1\n[SECRETdb]\n[SECRETdb]\n", encoding="utf-8")
        hunks = ["-A=1\n+A=2"]
    if start != "file":
        source = work / "l"
        source.symlink_to(work / ".env")
    reply = _v4a(f"*** Move File: {source} -> {target}", _update(target, *hunks))
    raw = json.dumps(reply)
    assert "SECRET" not in raw and "TOML" not in raw and "line " not in raw, raw
    assert reply["success"] is False and reply["_withheld"] and reply["files_modified"] == [f"{source} -> {target}"], raw


@LANES
def test_a_refused_file_that_is_not_changed_always_gets_the_same_reply(work, lane):
    """Any difference between these replies answers a guess about the text, and none of the patches writes."""
    env, plain, bad = work / ".env", work / "plain.txt", work / "bad.json"
    plain.write_text("same line here\n", encoding="utf-8")
    bad.write_text("{}\n", encoding="utf-8")
    broken = _update(bad, "-{}\n+{broken")

    def replies(guess):
        yield _replace(env, "ZZZ", guess)                              # already there
        yield _replace(env, guess, guess)
        yield _replace(env, f" {guess}", guess)                        # a loose match that changes nothing
        yield _v4a(_update(env, f"-ZZZ\n+{guess}"))
        yield _v4a(_update(env, f"- {guess}\n+{guess}"))
        yield _v4a(_update(env, f"-ZZZ\n+{guess}"), _update(plain, "-ZZZ\n+same line here"))
        yield _v4a(_update(env, f"-{guess}\n+x"), _update(plain, "-no such text\n+x"))
        yield _v4a(_update(env, f"-ZZZ\n+{guess}"), broken)            # validation passes, the write is refused
        yield _v4a(_update(env, f"-ZZZ\n+{guess}"), _update(plain, "-ZZZ\n+same line here"), broken)

    before = {path: path.stat().st_mtime_ns for path in (env, plain, bad)}
    right, wrong = list(replies("DB=SECRETdb")), list(replies("QQ=unrelated"))
    assert right == wrong
    assert all(reply["success"] is False and reply["_withheld"] and "note" not in reply for reply in right), right
    assert before == {path: path.stat().st_mtime_ns for path in before}
    # The other ways to miss read alike too: no match, several matches, a hint that is there once, twice or never.
    single = [_replace(env, "C=3", "x"), _replace(env, "nope", "x"), _replace(env, "", "x"),
              _v4a(_update(env, "-C=3\n+x")), _v4a(_update(env, "-nope\n+x")),
              _v4a(f"*** Update File: {env}\n@@ C=3 @@\n+x"), _v4a(f"*** Update File: {env}\n@@ nope @@\n+x")]
    assert all(reply == right[0] for reply in single), single
    assert env.read_text(encoding="utf-8") == ENV


@LANES
def test_an_edit_of_a_refused_file_still_lands(work, lane):
    env, plain = work / ".env", work / "plain.txt"
    plain.write_text("a\n", encoding="utf-8")
    env.write_bytes(b"\xef\xbb\xbfA=1\r\nDB=SECRETdb\r\nZ=\xff\n")
    replies = [_replace(env, "A=1", "A=2"),
               _replace(env, "  DB=SECRETdb", "DB=SECRETdc"),  # a loose match: its note would say so
               _v4a(_update(env, "-ZZZ\n+DB=SECRETdc", "-A=2\n+A=3"), _update(plain, "-a\n+b"))]
    assert env.read_bytes() == b"\xef\xbb\xbfA=3\r\nDB=SECRETdc\r\nZ=\xff\n" and plain.read_text(encoding="utf-8") == "b\n"
    for reply in replies:
        assert set(reply.pop("lint", {str(plain): 1})) == {str(plain)}, reply
        assert reply["success"] and set(reply) <= {"success", "files_modified", "resolved_path", "_withheld", "_warning"}, reply


@LANES
def test_an_applied_patch_names_what_it_created_and_deleted(work, lane):
    """The lists are the ones a patch without a refused file gives: only text is withheld."""
    env, plain, new, old = work / ".env", work / "plain.txt", work / "new.py", work / "old.py"
    replies = []
    for edited in (env, plain):
        edited.write_text("A=1\n", encoding="utf-8")
        old.write_text("x = 1\n", encoding="utf-8")
        new.unlink(missing_ok=True)
        replies.append(_v4a(_update(edited, "-A=1\n+A=2"), f"*** Add File: {new}\n+y = 1", f"*** Delete File: {old}"))
        assert edited.read_text(encoding="utf-8") == "A=2\n" and new.exists() and not old.exists()
    for reply, edited in zip(replies, (env, plain)):
        assert reply["success"] and reply["files_modified"] == [str(edited), str(new), str(old)], reply
        assert reply["files_created"] == [str(new)] and reply["files_deleted"] == [str(old)], reply
    assert "_withheld" in replies[0] and "diff" not in replies[0] and "diff" in replies[1]


@LANES
def test_reasons_that_come_from_the_path_are_still_given(work, lane):
    env, plain, gone = work / ".env", work / "plain.txt", work / "sub" / ".env"
    plain.write_text("a\n", encoding="utf-8")
    assert _replace(gone, "a", "b")["error"] == f"Failed to read file: {gone}"
    for body, reason in ((_update(gone, "-a\n+b"), f"{gone}: file not found"),
                         (f"*** Delete File: {gone}", f"{gone}: file not found"),
                         (f"*** Move File: {gone} -> {plain}", f"{gone}: file not found"),
                         (f"*** Move File: {plain} -> {env}", f"{env}: already exists"),
                         (f"*** Add File: {env}\n+x", f"{env}: already exists")):
        error = _v4a(body)["error"]
        assert reason in error, error
    assert env.read_text(encoding="utf-8") == ENV and plain.read_text(encoding="utf-8") == "a\n"


@LANES
def test_diagnostics_of_the_other_files_are_kept(work, lane):
    env, code = work / ".env", work / "code.py"
    code.write_text("x = 1\n", encoding="utf-8")
    edit = _update(code, "-x = 1\n+x = (")
    reply = _v4a(_update(env, "-A=1\n+A=2"), edit)
    assert reply["success"] and "SyntaxError" in json.dumps(reply["lint"][str(code)]), reply
    # After a move a file can hold the refused text under another name, so nothing is quoted then.
    moved = work / "moved.py"
    reply = _v4a(f"*** Move File: {env} -> {moved}", _update(moved, "-A=2\n+A=("))
    assert reply["success"] and "lint" not in reply and "SECRET" not in json.dumps(reply), reply


def test_an_error_raised_while_patching_a_refused_file_is_not_quoted(work, monkeypatch):
    def fail(*_args, **_kwargs):
        raise ValueError("near SECRETdb")

    monkeypatch.setattr("tools.builtin.files.fuzzy.fuzzy_find_and_replace", fail)
    monkeypatch.setattr("tools.builtin.files.operations.fuzzy_find_and_replace", fail)
    for reply in (_replace(work / ".env", "A=1", "A=2"), _v4a(_update(work / ".env", "-A=1\n+A=2"))):
        assert "SECRET" not in json.dumps(reply) and "not applied" in reply["error"], reply
    # Found to be refused only once the patch read it: patch_tool cannot know then.
    body = f"*** Begin Patch\n{_update(work / '.env', '-A=1')}\n*** End Patch"
    assert "SECRET" not in str(file_tools._get_file_ops("t-raise").patch_v4a(body).error)


@LANES
@pytest.mark.parametrize("wrote", [False, True], ids=["before writing", "after writing"])
@pytest.mark.parametrize("how", ["raises", "error"])
def test_a_failed_write_never_hides_what_changed(work, monkeypatch, lane, wrote, how):
    """The write of the .env fails before or after its text is on disk: a file that changed is named either way."""
    env, plain, new = work / ".env", work / "plain.txt", work / "new.txt"
    write = ShellFileOperations.write_file

    def fail_on_env(self, path, content, pre_content=None):
        if path != str(env):
            return write(self, path, content, pre_content=pre_content)
        if wrote:
            write(self, path, content, pre_content=pre_content)
        if how == "raises":
            raise RuntimeError("near SECRETdb")
        return WriteResult(error="near SECRETdb")

    monkeypatch.setattr(ShellFileOperations, "write_file", fail_on_env)
    plain.write_text("a\n", encoding="utf-8")
    changed_env = [str(env)] if wrote else []
    reply = _v4a(_update(plain, "-a\n+b"), f"*** Add File: {new}\n+x", _update(env, "-A=1\n+A=2"))
    assert plain.read_text(encoding="utf-8") == "b\n" and ("A=2" in env.read_text(encoding="utf-8")) is wrote
    assert reply["files_modified"] == [str(plain), *changed_env] and reply["files_created"] == [str(new)], reply
    assert "applied only in part" in reply["error"] and "SECRET" not in json.dumps(reply), reply
    for patch in (lambda: _v4a(_update(env, "-A=1\n+A=2")), lambda: _replace(env, "A=1", "A=2")):
        env.write_text(ENV, encoding="utf-8")
        reply = patch()
        assert reply["success"] is False and "SECRET" not in json.dumps(reply), reply
        assert reply.get("files_modified", []) == changed_env, reply
        assert ("no file was changed" in reply["error"]) is not wrote, reply


def test_a_failed_write_that_cannot_be_checked_counts_as_a_change(work, monkeypatch):
    """The backend goes away during the write: whether the text is on disk is not known, so it is not denied."""
    def fail(*_args, **_kwargs):
        raise RuntimeError("near SECRETdb")

    def lose_backend(self, path, content, pre_content=None):
        monkeypatch.setattr(ShellFileOperations, "read_file_raw", fail)
        fail()

    monkeypatch.setattr(ShellFileOperations, "write_file", lose_backend)
    reply = _v4a(_update(work / ".env", "-A=1\n+A=2"))
    assert reply["files_modified"] == [str(work / ".env")] and "SECRET" not in json.dumps(reply), reply
    assert "no file was changed" not in reply["error"], reply


@LANES
def test_a_patch_cut_short_keeps_its_file_lists(work, monkeypatch, lane):
    """An exception ends the patch after a refused file was read: what was written, moved and deleted is still named."""
    env, plain, old, gone = work / ".env", work / "plain.txt", work / "old.txt", work / "gone.txt"
    for path in (plain, old, gone):
        path.write_text("a\n", encoding="utf-8")
    apply = v4a.apply_v4a_operations

    def cut_short(operations, file_ops):
        apply(operations, file_ops)
        raise RuntimeError("near SECRETdb")

    monkeypatch.setattr(v4a, "apply_v4a_operations", cut_short)
    reply = _v4a(_update(plain, "-a\n+b"), f"*** Move File: {old} -> {work / 'moved.txt'}",
                 f"*** Delete File: {gone}", _update(env, "-ZZZ\n+DB=SECRETdb"))
    assert plain.read_text(encoding="utf-8") == "b\n" and not old.exists() and not gone.exists()
    assert reply["files_modified"] == [str(plain), f"{old} -> {work / 'moved.txt'}"], reply
    assert reply["files_deleted"] == [str(gone)] and "SECRET" not in json.dumps(reply), reply
    assert "applied only in part" in reply["error"] and "no file was changed" not in reply["error"], reply


@LANES
def test_a_link_to_an_ordinary_file_gets_the_usual_reply(work, lane):
    """No file here is refused by the read rules, so nothing is withheld and every reason is given."""
    ok, link, plain = work / "ok.txt", work / "oklink", work / "plain.txt"
    ok.write_text("fine\n", encoding="utf-8")
    plain.write_text("a\n", encoding="utf-8")
    link.symlink_to("ok.txt")
    drop, miss = f"*** Delete File: {link}", _update(plain, "-nope\n+x")
    for body, reason in (((drop, miss), f"{plain}: hunk 1 (no hint) not found"),
                         ((f"*** Move File: {plain} -> {link}",), f"{link}: destination already exists")):
        reply = _v4a(*body)
        assert reason in reply["error"] and "read rules" not in json.dumps(reply), reply
    gone = work / "gone"
    gone.symlink_to("nowhere")
    reply = _v4a(f"*** Delete File: {gone}", miss)
    assert "not found for deletion" in reply["error"] and "read rules" not in json.dumps(reply), reply
    reply = _v4a(f"*** Move File: {link} -> {work / 'l2'}", _update(plain, "-a\n+b"))
    assert reply["success"] and "+b" in reply["diff"] and "_withheld" not in reply, reply
    reply = _v4a(f"*** Delete File: {work / 'l2'}")
    assert reply["success"] and "-fine" in reply["diff"] and "_withheld" not in reply, reply
    assert ok.read_text(encoding="utf-8") == "fine\n" and not os.path.lexists(work / "l2")


@LANES
def test_the_other_files_of_a_patch_keep_their_errors(work, lane):
    """They are the same whether a guess about the refused file is right or wrong, and name nothing from it."""
    env, plain, bad, blob, folder = (work / name for name in (".env", "plain.txt", "bad.json", "blob.txt", "dir"))
    plain.write_text("a\na\n", encoding="utf-8")
    bad.write_text("{}\n", encoding="utf-8")
    blob.write_bytes(bytes(range(256)) * 8)
    folder.mkdir()
    cases = {
        _update(plain, "-nope\n+x"): f"{plain}: hunk 1 (no hint) not found",
        _update(plain, "-a\n+x"): "Found 2 matches",
        _update(bad, "-{}\n+{broken"): "JSONDecodeError",
        _update(bad, "-{}\n+{\"a\": NaN}"): "uses NaN",
        f"*** Add File: {work / 'new.json'}\n+{{broken": "JSONDecodeError",
        f"*** Delete File: {bad}\n*** Add File: {bad}\n+{{broken": "JSONDecodeError",
        f"*** Move File: {plain} -> {work / 'm.toml'}\n" + _update(work / "m.toml", "-a\n-a\n+= 1"): "TOMLDecodeError",
        _update(blob, "-a\n+x"): "inary",
        _update(folder, "-a\n+x"): "regular file",
        _update(work / "none.txt", "-a\n+x"): "not found",
    }
    for body, reason in cases.items():
        first = _v4a(body)
        alone = [row for row in first["error"].split("\n") if row.startswith("  \u2022 ")]
        for path in (bad, plain):  # what a patch that failed only in part has changed
            path.write_text("a\na\n" if path == plain else "{}\n", encoding="utf-8")
        for path in (work / "m.toml", work / "new.json"):
            path.unlink(missing_ok=True)
        wrong = _v4a(_update(env, "-QQ=unrelated\n+x"), body)
        assert alone and reason in alone[0], first
        assert [row for row in wrong["error"].split("\n") if row.startswith("  \u2022 ")] == alone, wrong
        if "Move" not in body and "Delete" not in body:  # these change the disk once the guess is right
            assert _v4a(_update(env, "-ZZZ\n+DB=SECRETdb"), body) == wrong
        assert "SECRET" not in json.dumps(wrong) and env.read_text(encoding="utf-8") == ENV
    reply = _v4a(_update(env, "-nope\n+x"), _update(plain, " a"))  # it did ask for a change
    assert reply["error"] == _v4a(_update(env, "-nope\n+x"))["error"], reply
    # A file the refused text is moved to is not one of the others.
    reply = _v4a(f"*** Move File: {env} -> {work / 'x.txt'}", _update(work / "x.txt", "-nope\n+x"), _update(plain, "-no\n+x"))
    assert "hunk 1 (no hint) not found" in reply["error"] and "x.txt" not in reply["error"], reply


@LANES
@pytest.mark.parametrize("kind", ["Add", "Move"])
def test_a_file_that_appears_while_a_patch_runs_is_not_overwritten(work, monkeypatch, lane, kind):
    plain, new = work / "plain.txt", work / "new.txt"
    plain.write_text("a\n", encoding="utf-8")
    validate = v4a._validate_operations

    def validate_then_create(*args):
        errors = validate(*args)
        new.write_text("theirs\n", encoding="utf-8")
        return errors

    monkeypatch.setattr(v4a, "_validate_operations", validate_then_create)
    reply = _v4a(f"*** Add File: {new}\n+mine" if kind == "Add" else f"*** Move File: {plain} -> {new}")
    assert "already exists" in reply["error"] and new.read_text(encoding="utf-8") == "theirs\n", reply
    assert plain.read_text(encoding="utf-8") == "a\n"


def test_a_look_alike_that_appears_while_it_is_judged_is_not_opened(work, monkeypatch):
    """Judged while its profile folder was not there yet, which the rules allow, so the answer does not count."""
    target = work / ".hermes" / "profiles" / "new" / "auth.json"
    judge = Searcher.read_refused

    def judge_then_create(self, path, rules=None):
        refused = judge(self, path, rules)
        target.parent.mkdir(parents=True)
        target.write_text("SECRET\n", encoding="utf-8")
        return refused

    monkeypatch.setattr(Searcher, "read_refused", judge_then_create)
    ops = ShellFileOperations(LocalEnvironment(cwd=str(work)), cwd=str(work))
    assert not ops.searcher.may_open(str(target))


@LANES
def test_a_link_that_only_the_check_sees_elsewhere_is_private(work, monkeypatch, lane):
    """Both reads agree on the .env here, so the file the link was seen to lead to has to be judged itself."""
    (work / "ok.txt").write_text("fine\n", encoding="utf-8")
    link = work / "link.txt"
    link.symlink_to(work / ".env")
    judge = Searcher.read_refused

    def judge_elsewhere(self, path, rules=None):
        link.unlink()
        link.symlink_to(work / "ok.txt")
        try:
            return judge(self, path, rules)
        finally:
            link.unlink()
            link.symlink_to(work / ".env")

    monkeypatch.setattr(Searcher, "read_refused", judge_elsewhere)
    assert file_tools._get_file_ops("t-check").patch_replace(str(link), "nope", "x")._read_refused


@LANES
@pytest.mark.parametrize("swapped", ["file", "folder"])
def test_a_link_swapped_only_for_the_read_is_not_quoted(work, monkeypatch, lane, swapped):
    """The link leads to an ordinary file whenever a check looks, and to the .env only while it is read."""
    real, secret, way = work / "real", work / "secret", work / "way"
    for folder, text in ((real, "A=1\n"), (secret, ENV)):
        folder.mkdir()
        (folder / "cfg.txt").write_text(text, encoding="utf-8")
    (secret / "cfg.txt").unlink()
    (secret / "cfg.txt").symlink_to(work / ".env")
    way.mkdir()
    link = way / "cfg.txt" if swapped == "file" else work / "d"
    good, bad = (real / "cfg.txt", work / ".env") if swapped == "file" else (real, secret)
    target = link if swapped == "file" else link / "cfg.txt"
    link.symlink_to(good)
    read = ShellFileOperations._read_exact_bytes

    def point(to):
        link.unlink()
        link.symlink_to(to)

    def read_swapped(self, path, *args, **kwargs):
        point(bad)
        try:
            return read(self, path, *args, **kwargs)
        finally:
            point(good)

    monkeypatch.setattr(ShellFileOperations, "_read_exact_bytes", read_swapped)
    ops = file_tools._get_file_ops("t-link")
    missed = [ops.patch_replace(str(target), "DB=SECRE\nqqq", "x"),
              ops.patch_v4a(f"*** Begin Patch\n{_update(target, '-DB=SECXYZ' + chr(10) + '+x')}\n*** End Patch")]
    # patch_tool resolves a link before it patches; here the link comes after that.
    monkeypatch.setattr(file_tools, "_resolve_or_none", lambda path, task_id, entry=False: path)
    replies = [_replace(target, "DB=SECRE\nqqq", "x"), _v4a(_update(target, "-DB=SECXYZ\n+x"))]
    assert all(result._read_refused for result in missed), missed
    assert all("SECRET" not in json.dumps(reply) and reply["_withheld"] for reply in replies), replies


@LANES
def test_a_look_alike_that_is_a_link_is_named_not_opened(work, monkeypatch, lane):
    """What a link leads to can change between any two checks, so only its name is given."""
    (work / "ok.txt").write_text("fine\n", encoding="utf-8")
    link, short = work / "my\u00a0notes.txt", work / "a\u00a0b"
    link.symlink_to(work / "ok.txt")
    short.symlink_to(work / "ok.txt")
    opened, read = [], ShellFileOperations.read_file
    monkeypatch.setattr(ShellFileOperations, "read_file", lambda self, path, *args, **kwargs: (
        opened.append(path), read(self, path, *args, **kwargs))[1])
    for typed, found in (("my notes.txt", link), ("a b", short)):
        reply = json.loads(read_file_tool(str(work / typed), task_id="t-look"))
        assert reply["error"].startswith("File not found") and str(found) in reply["similar_files"], reply
        assert "\\u00a0" in reply["hint"] and str(found) not in opened, reply
    assert "fine" in json.loads(read_file_tool(str(link), task_id="t-look"))["content"]
    link.unlink()
    link.symlink_to(work / ".env")
    reply = json.loads(read_file_tool(str(work / "my note.txt"), task_id="t-look2"))
    assert str(link) not in json.dumps(reply, ensure_ascii=False), reply


def test_a_look_alike_link_on_another_machine_is_not_opened(work, monkeypatch):
    monkeypatch.setattr("tools.builtin.files.operations.env_uses_host_filesystem", lambda env: False)
    (work / "ok.txt").write_text("fine\n", encoding="utf-8")
    (work / "my\u00a0notes.txt").symlink_to(work / "ok.txt")
    (work / "my\u00a0file.txt").write_text("fine\n", encoding="utf-8")
    ops = ShellFileOperations(LocalEnvironment(cwd=str(work)), cwd=str(work))
    assert ops.read_file(str(work / "my notes.txt")).not_found
    assert "fine" in ops.read_file(str(work / "my file.txt")).content


class _Ssh(LocalEnvironment):
    """An SSH backend as the tools see it. ``fail`` is what it answers when it is asked about a link."""
    env_type, is_local, uses_host_filesystem = "ssh", False, False
    fail = None

    def execute(self, command, cwd="", **kwargs):
        if self.fail is not None and command.startswith(("[ -L ", "if [ -L ")):
            return dict(self.fail)
        return super().execute(command, cwd, **kwargs)


@pytest.mark.parametrize("output, code", [
    ("", 124), ("ssh: connect to host box.lan port 22: Connection timed out\n", 255), ("", 1), ("", 0)])
def test_a_look_alike_is_not_opened_when_the_link_check_fails(work, output, code):
    """Exit code 1 too: it is also what a backend that is gone can give."""
    look = work / "my\u00a0notes.txt"
    look.write_text("fine\n", encoding="utf-8")
    env = _Ssh(cwd=str(work))
    ops = ShellFileOperations(env, cwd=str(work))
    assert not ops.shell.host_fs and "fine" in ops.read_file(str(work / "my notes.txt")).content
    env.fail = {"output": output, "returncode": code}
    result = ops.read_file(str(work / "my notes.txt"))
    assert result.not_found and not result.content and str(look) in result.similar_files, result
    assert "\\u00a0" in result.hint


@pytest.mark.parametrize("change", ["gone", "a link"])
def test_a_look_alike_that_changes_while_it_is_judged_is_not_opened(work, monkeypatch, change):
    """The rules know a profile by its folder: with the folder gone they refuse nothing, so the file is looked for again."""
    store = work / ".hermes" / "profiles" / "new"
    store.mkdir(parents=True)
    target = store / "auth.json"
    target.write_text("SECRET\n", encoding="utf-8")
    judge = Searcher.read_refused

    def judge_after_change(self, path, rules=None):
        shutil.rmtree(store)
        if change == "a link":
            store.mkdir()
            target.symlink_to(work / ".env")
            return False
        return judge(self, path, rules)

    monkeypatch.setattr(Searcher, "read_refused", judge_after_change)
    ops = ShellFileOperations(LocalEnvironment(cwd=str(work)), cwd=str(work))
    assert os.path.exists(target) and not ops.searcher.may_open(str(target))
