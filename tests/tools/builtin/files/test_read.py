"""Behavior contracts and Hypothesis properties for read_file, pagination, encoding, dedup, and guards."""

import json
import os
import shutil
import unicodedata
from pathlib import Path
from unittest.mock import patch

import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from agent import file_safety
from agent.file_safety import get_read_block_error, is_blocked_device_path
from terminal_backends.local import LocalEnvironment
from tools.builtin.files import tool as file_tools, tracking as file_tools_read_tracking
from tools.builtin.files.operations import ShellFileOperations, describe_binary_file, identify_binary_bytes
from tools.builtin.files.models import count_conflict_blocks, normalize_read_pagination
from tools.builtin.files.search import Searcher
from tools.builtin.files.tool import patch_tool, read_file_tool, write_file_tool
from tools.builtin.files.tracking import notify_other_tool_call
from tools.skill_provenance import BACKGROUND_REVIEW, reset_current_write_origin, set_current_write_origin


def _j(raw: str) -> dict:
    return json.loads(raw)


@pytest.mark.parametrize("search", [False, True])
def test_compaction_restarts_only_the_target_tasks_repeat_guard(tmp_path, monkeypatch, search):
    _bind_local(monkeypatch, tmp_path)
    path = tmp_path / "moving.txt"

    def retrieve(task):
        if search:
            return _j(file_tools.search_tool("flag", path=str(path), task_id=task))
        return _j(read_file_tool(str(path), limit=1, task_id=task))

    for size in range(1, 4):
        path.write_text("flag" * size if search else "flag-new\n" + "x" * size, encoding="utf-8")
        for task in ("compact", "control"):
            assert ("flag" * size if search else "flag-new") in json.dumps(retrieve(task))
    file_tools_read_tracking.reset_file_dedup("compact")
    path.write_text("flag-new" if search else "flag-new\nxxxx", encoding="utf-8")
    fresh = retrieve("compact")
    assert "flag-new" in json.dumps(fresh) and "_warning" not in fresh
    assert "BLOCKED" in retrieve("control")["error"]


def _bind_local(monkeypatch, tmp_path):
    monkeypatch.setenv("TERMINAL_ENV", "local")
    monkeypatch.setenv("TERMINAL_CWD", str(tmp_path))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))


@pytest.mark.parametrize("width, tail", [(58, "next"), (59, "next"), (59, "")])
def test_read_budget_distinguishes_clipping_from_paging(monkeypatch, tmp_path, width, tail):
    _bind_local(monkeypatch, tmp_path)
    home = tmp_path / ".hermes"
    home.mkdir(exist_ok=True)
    (home / "config.yaml").write_text("file_read_max_chars: 60\n", encoding="utf-8")
    path = tmp_path / "boundary.txt"
    path.write_text("x" * width + "\n" + tail, encoding="utf-8")
    result = _j(read_file_tool(str(path), task_id=tmp_path.name))
    assert result["content"] == "1|" + "x" * 58
    assert bool(result.get("truncated_lines")) == (width > 58)
    assert result.get("next_offset") == (2 if tail else None)
    assert ("Use offset=" in result["hint"]) == bool(tail)


def test_cell_can_follow_line_pages_without_skipping_or_looping(monkeypatch, tmp_path):
    _bind_local(monkeypatch, tmp_path)
    path = tmp_path / "array.json"
    path.write_text(json.dumps(list(range(7)), indent=2), encoding="utf-8")
    assert "next_offset" not in _j(read_file_tool(str(path), limit=3))
    chunks = []
    pos = 1
    with file_tools_read_tracking.programmatic_file_read():
        while pos:
            page = _j(read_file_tool(str(path), offset=pos, limit=3))
            chunks.append(page["text"])
            pos = page.get("next_offset")
            assert not pos or pos == 1 + 3 * len(chunks) <= 9
    assert json.loads("\n".join(chunks)) == list(range(7))


def test_extracted_notebook_pages_keep_blank_rows_and_flag_clipped_lines(monkeypatch, tmp_path):
    """Paging an extracted .ipynb must rebuild it exactly: a blank last row of a page
    (or a blank-only page) was dropped while next_offset moved past it (#170199)."""
    from tools.builtin.files.extract import extract_document_bytes
    from tools.results import get_max_line_length
    _bind_local(monkeypatch, tmp_path)
    nb = tmp_path / "nb.ipynb"
    nb.write_text(json.dumps({"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [
        {"cell_type": "markdown", "metadata": {}, "source": ["alpha\n", "\n", "beta\n", "gamma\n", "\n", "last"]}]}))
    expected = extract_document_bytes(nb.read_bytes(), str(nb)).splitlines()
    assert _j(read_file_tool(str(nb), offset=6, limit=1))["content"] == "6|"
    chunks, pos = [], 1
    with file_tools_read_tracking.programmatic_file_read():
        while pos:
            page = _j(read_file_tool(str(nb), offset=pos, limit=2))
            chunks.append(page["text"])
            pos = page.get("next_offset")
    assert "\n".join(chunks).split("\n") == expected

    long_nb = tmp_path / "long.ipynb"
    long_nb.write_text(json.dumps({"nbformat": 4, "cells": [
        {"cell_type": "markdown", "source": ["x" * (get_max_line_length() + 10)]}]}))
    assert _j(read_file_tool(str(long_nb)))["truncated_lines"] is True


@settings(max_examples=12)
@given(
    lines=st.lists(st.text(alphabet="abcdefghij012345 ", min_size=0, max_size=24), min_size=1, max_size=25),
    page_size=st.integers(min_value=1, max_value=8),
    trailing_nl=st.booleans(),
    native=st.booleans(),
)
def test_pagination_reconstructs_file_across_transports(tmp_path_factory, lines, page_size, trailing_nl, native):
    body = "\n".join(lines) + ("\n" if trailing_nl else "")
    expected_lines = body.splitlines()
    assume(bool(expected_lines))
    root = tmp_path_factory.mktemp("pg")
    target = root / "sample.txt"
    target.write_text(body, encoding="utf-8")

    ops = ShellFileOperations(LocalEnvironment(cwd=str(root)), cwd=str(root))
    with patch.object(ops.shell, "native_read_enabled", return_value=native):
        reconstructed: list[str] = []
        offset = 1
        while True:
            r = ops.read_file(str(target), offset=offset, limit=page_size)
            assert r.error is None
            assert r.total_lines == len(expected_lines)
            page_lines = [ln.split("|", 1)[1] for ln in r.content.split("\n")] if r.content else []
            reconstructed.extend(page_lines)
            if not r.truncated:
                break
            offset += page_size
            assert offset <= len(expected_lines) + 1
    assert reconstructed == expected_lines


def test_native_deep_page_skips_whole_chunks_and_matches_shell(tmp_path):
    """A page deep in a big file must not walk every earlier line one ``find`` at a
    time, and skipping whole chunks must keep the page, counts and snapshot equal to
    the ``sed | cut`` transport around chunk edges and lines spanning chunks."""
    from tools.builtin.files import operations as ops_mod

    finds = [0]
    full_counts = []

    class _Counted(bytes):
        def count(self, sub, *args):
            if not args:
                full_counts.append(len(self))
            return super().count(sub, *args)

        def find(self, *a):
            finds[0] += 1
            return super().find(*a)

    class _Fh:
        def __init__(self, fh):
            self._fh = fh

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._fh.close()

        def read(self, n=-1):
            return _Counted(self._fh.read(n))

        def seek(self, *a):
            return self._fh.seek(*a)

    def counting_open(path, mode="r", *a, **kw):
        return _Fh(open(path, mode, *a, **kw))

    mib = 1 << 20
    short = tmp_path / "short.txt"  # 3 MiB of 2-byte lines: 1.5M lines, newline on each chunk edge
    short.write_bytes(b"x\n" * (3 * mib // 2) + b"tail")
    ops = ShellFileOperations(LocalEnvironment(cwd=str(tmp_path)), cwd=str(tmp_path))
    with patch.object(ops.shell, "native_read_enabled", return_value=True), \
            patch.object(ops_mod, "open", counting_open, create=True):
        deep = ops.read_file(str(short), offset=mib + 7, limit=10)
        full_counts.clear()
        sparse = tmp_path / "sparse.txt"
        sparse.write_bytes((b"a" * 8191 + b"\n") * 256 + b"answer")
        assert ops.read_file(str(sparse), offset=257, limit=1).content.startswith("257|answer")
        assert mib not in full_counts
    assert deep.total_lines == 3 * mib // 2 + 1 and deep.content.startswith(f"{mib + 7}|x")
    assert finds[0] < mib // 4, finds[0]  # per-line walk would be ~1M finds

    spanning = tmp_path / "spanning.txt"  # one line crosses two chunk edges; no trailing newline
    spanning.write_bytes(b"a\n" * (mib // 2 - 1) + b"Z" * (2 * mib) + b"\nend\nlast")
    edge = mib // 2
    for path in (short, spanning):
        for offset in (edge - 1, edge, edge + 1, edge + 2, mib - 1, mib, mib + 1, 3 * mib // 2, 3 * mib // 2 + 1, 10**7):
            got = {}
            for native in (True, False):
                with patch.object(ops.shell, "native_read_enabled", return_value=native):
                    r = ops.read_file(str(path), offset=offset, limit=3)
                got[native] = (r.content, r.total_lines, r.truncated, r.error, r.hint)
            assert got[True] == got[False], (path.name, offset)


@settings(max_examples=20)
@given(
    prefix_len=st.integers(min_value=995, max_value=1002),
    glyph=st.sampled_from(["漢", "Ж", "🚀", "é"]),
)
def test_utf8_boundary_cut_never_classified_as_binary(tmp_path_factory, prefix_len, glyph):
    root = tmp_path_factory.mktemp("u8")
    target = root / "utf8.txt"
    content = ("a" * prefix_len) + (glyph * 20) + "\n"
    target.write_text(content, encoding="utf-8")

    ops = ShellFileOperations(LocalEnvironment(cwd=str(root)), cwd=str(root))
    r = ops.read_file(str(target))
    assert r.error is None and glyph in r.content
    raw = ops.read_file_raw(str(target))
    assert raw.error is None and raw.content == content


@pytest.mark.parametrize("native", [True, False], ids=["native", "shell"])
def test_utf16_and_binary_disclosure_and_raw_read_cap(tmp_path, monkeypatch, native):
    monkeypatch.setenv("HERMES_NATIVE_FILE_READ", "1" if native else "0")
    ops = ShellFileOperations(LocalEnvironment(cwd=str(tmp_path)), cwd=str(tmp_path))

    # UTF-16 LE BOM, BE BOM, BOMless LE, CRLF normalized, mixed CJK.
    for name, raw_bytes, expected in (
        ("le.txt", "Hello\r\n世界\n".encode("utf-16-le"), "1|Hello\n2|世界"),
        ("le_bom.txt", b"\xff\xfe" + "Line1\r\nLine2\n".encode("utf-16-le"), "1|Line1\n2|Line2"),
        ("be_bom.txt", b"\xfe\xff" + "Line1\nLine2\n".encode("utf-16-be"), "1|Line1\n2|Line2"),
    ):
        p = tmp_path / name
        p.write_bytes(raw_bytes)
        r = ops.read_file(str(p))
        assert r.error is None, (name, r.error)
        assert r.content == expected, (name, r.content)
        assert r.total_lines == 2 and not r.truncated, (name, r.total_lines)  # final newline is no phantom row

    # A selected blank last row keeps its gutter, like the UTF-8 read paths (#170199).
    blank_tail = tmp_path / "blank_tail.txt"
    blank_tail.write_bytes("a\nb\n\n".encode("utf-16"))
    page = ops.read_file(str(blank_tail), offset=2, limit=2)
    assert (page.content, page.total_lines) == ("2|b\n3|", 3)

    # Binary magic detection & lying extension disclosure.
    assert "PNG" in identify_binary_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
    assert "ELF" in identify_binary_bytes(b"\x7fELF" + b"\x00" * 16)
    assert identify_binary_bytes(b"\x00\x00\x00\x18ftypisom") != "unknown binary"
    assert identify_binary_bytes(b"\x00\x00\x00\x18notf") == "unknown binary"
    assert identify_binary_bytes(b"") == "unknown binary"
    assert describe_binary_file(None, 512) and describe_binary_file(b"\x89PNG\r\n\x1a\n", 5 * 1024 * 1024)

    lying = tmp_path / "photo.txt"
    lying.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
    r_bin = ops.read_file(str(lying))
    assert r_bin.error and "PNG" in r_bin.error

    extless = tmp_path / "blob"
    extless.write_bytes(b"\x7fELF" + b"\x00" * 64)
    assert ops.read_file(str(extless)).error

    # Raw read cap enforced on both native and shell transports.
    import tools.builtin.files.operations as fo_mod
    big = tmp_path / "big.log"
    big.write_text("a" * 4096, encoding="utf-8")
    small = tmp_path / "small.log"
    small.write_text("ok\n", encoding="utf-8")
    monkeypatch.setattr(fo_mod, "_RAW_READ_MAX_BYTES", 64)
    r_cap = ops.read_file_raw(str(big))
    assert r_cap.error and "too large" in r_cap.error and not r_cap.content
    # A size probe that went stale (the file grew after it) must not let the transfer past the cap:
    # the native read stops one byte past it and the shell read runs behind `head -c`.
    with patch.object(ops, "_probe_regular_file", lambda path: (1, "ok")):
        r_stale = ops.read_file_raw(str(big))
    assert r_stale.error and "too large" in r_stale.error and not r_stale.content
    r_ok = ops.read_file_raw(str(small))
    assert r_ok.error is None and r_ok.content == "ok\n"


def test_shell_monster_line_clamp_utf8_safe_and_past_eof_note(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_NATIVE_FILE_READ", "0")
    ops = ShellFileOperations(LocalEnvironment(cwd=str(tmp_path)), cwd=str(tmp_path))

    # Monster line is clamped with truncation suffix and zero U+FFFD mojibake; raw read is unclamped.
    monster = tmp_path / "monster.txt"
    monster.write_text(("漢" * 5000) + "\nnormal-line\n", encoding="utf-8")
    r_m = ops.read_file(str(monster), offset=1, limit=1)
    assert r_m.error is None and "\ufffd" not in r_m.content and "truncated" in r_m.content.lower()
    r_next = ops.read_file(str(monster), offset=2, limit=1)
    assert r_next.error is None and "normal-line" in r_next.content
    r_raw = ops.read_file_raw(str(monster))
    assert r_raw.error is None and len(r_raw.content) > 5000

    # Past-EOF offset names recovery; empty file says so; offset at last line reads cleanly.
    short = tmp_path / "short.txt"
    short.write_text("a\nb\n", encoding="utf-8")
    r_eof = ops.read_file(str(short), offset=99, limit=10)
    assert r_eof.error is None and r_eof.total_lines == 2
    r_last = ops.read_file(str(short), offset=2, limit=10)
    assert r_last.error is None and "2|b" in r_last.content
    empty = tmp_path / "empty.txt"
    empty.write_text("", encoding="utf-8")
    r_empty = ops.read_file(str(empty))
    assert r_empty.error is None and r_empty.total_lines == 0

    # normalize_read_pagination clamps invalid inputs; conflict block counter counts only balanced blocks.
    assert normalize_read_pagination(0, -5) == (1, 1)
    assert count_conflict_blocks("1|<<<<<<< HEAD\n2|a\n3|=======\n4|b\n5|>>>>>>> main\n") == 1
    assert count_conflict_blocks("1|<<<<<<< HEAD\n2|a\n") == 0


def _refused_neighbours(tmp_path):
    """A plain folder whose refused files are links into the vault, some with a line break in the name."""
    vault, plain = tmp_path / ".hermes" / "vault", tmp_path / "plain"
    vault.mkdir(parents=True)
    plain.mkdir()
    (vault / "RFN1.txt").write_text("SECRET one\n", encoding="utf-8")
    (tmp_path / ".hermes" / "auth.json").write_text('{"k": "SECRET"}\n', encoding="utf-8")
    for line_break in ("\n", "\r", "\x85", "\u2028"):
        (plain / f"note{line_break}RFNlink.txt").symlink_to(vault / "RFN1.txt")
        (plain / f"note{line_break}RFNfile.txt").write_text("x\n", encoding="utf-8")
    (plain / "RFNdirect.txt").symlink_to(vault / "RFN1.txt")
    (plain / "RFN\u00a0space.txt").symlink_to(vault / "RFN1.txt")
    return vault, plain


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize("lane", ["native", "shell"])
def test_similar_files_do_not_name_a_refused_file(tmp_path, monkeypatch, lane):
    _bind_local(monkeypatch, tmp_path)
    monkeypatch.setenv("HERMES_NATIVE_FILE_READ", "1" if lane == "native" else "0")
    _vault, plain = _refused_neighbours(tmp_path)
    home, task = tmp_path / ".hermes", f"t-similar-{lane}"
    for miss in (home / "auth.jso", plain / "RFNlin.txt", plain / "RFNfil.txt", plain / "RFNdirec.txt"):
        reply = _j(read_file_tool(str(miss), task_id=task))
        assert reply["error"] == f"File not found: {miss}" and not reply.get("similar_files"), reply
    (home / "auth_notes.txt").write_text("x\n", encoding="utf-8")
    (plain / "RFNplain.txt").write_text("x\n", encoding="utf-8")
    for miss, near in ((home / "auth_note.txt", home / "auth_notes.txt"),
                       (plain / "RFNplai.txt", plain / "RFNplain.txt")):
        assert _j(read_file_tool(str(miss), task_id=task))["similar_files"] == [str(near)]


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize("lane", ["native", "shell"])
def test_a_retyped_name_does_not_open_a_refused_file(tmp_path, monkeypatch, lane):
    """The no-break-space retry opens a name the caller did not type, so the read check has to see that name."""
    _bind_local(monkeypatch, tmp_path)
    monkeypatch.setenv("HERMES_NATIVE_FILE_READ", "1" if lane == "native" else "0")
    _vault, plain = _refused_neighbours(tmp_path)
    raw = read_file_tool(str(plain / "RFN space.txt"), task_id=f"t-retype-{lane}")
    assert "SECRET" not in raw and "\u00a0" not in raw and "\\u00a0" not in raw and "similar_files" not in raw, raw
    (plain / "RFN\u202fspace.txt").write_text("fine\n", encoding="utf-8")
    assert "fine" in _j(read_file_tool(str(plain / "RFN space.txt"), task_id=f"t-retype2-{lane}"))["content"]


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize("lane", ["native", "shell"])
def test_a_refused_folder_is_not_listed_for_similar_files(tmp_path, monkeypatch, lane):
    """A link in a refused folder may point at a file that can be read; its name stays private."""
    _bind_local(monkeypatch, tmp_path)
    monkeypatch.setenv("HERMES_NATIVE_FILE_READ", "1" if lane == "native" else "0")
    vault, plain = _refused_neighbours(tmp_path)
    (plain / "open.txt").write_text("fine\n", encoding="utf-8")
    (vault / "RFNout.txt").symlink_to(plain / "open.txt")
    (vault / "RFN\u00a0out.txt").symlink_to(plain / "open.txt")
    home = tmp_path / ".hermes"
    ops = ShellFileOperations(LocalEnvironment(cwd=str(home)), cwd=str(home))
    for miss in ("vault/RFNou.txt", "vault/RFN out.txt", str(vault / "RFNou.txt")):
        for reply in (ops.read_file(miss), ops.read_file_raw(miss)):
            assert reply.error == f"File not found: {miss}" and reply.similar_files == [] and not reply.content


@pytest.mark.platforms("linux", "macos")
def test_refused_files_and_odd_links_do_not_change_similar_files(tmp_path, monkeypatch):
    """Refused names take none of the places looked at, and a link loop is no reason to fail."""
    _bind_local(monkeypatch, tmp_path)
    vault, plain = _refused_neighbours(tmp_path)
    for i in range(60):
        (plain / f"a{i:02}.txt").symlink_to(vault / "RFN1.txt")
    (plain / "zebra-lop.txt").symlink_to("zebra-lop.txt")

    def check(path, *rules):
        if path.endswith("zebra-lop.txt"):
            raise RuntimeError("Symlink loop")  # as Path.resolve() does before Python 3.13
        return get_read_block_error(path, *rules)

    monkeypatch.setattr("tools.builtin.files.search.get_read_block_error", check)
    (plain / "zebra.txt").write_text("x\n", encoding="utf-8")
    reply = _j(read_file_tool(str(plain / "zebr.txt"), task_id="t-similar-odd"))
    assert reply["error"].startswith("File not found") and str(plain / "zebra.txt") in reply["similar_files"], reply


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize("lane", ["native", "shell"])
def test_a_miss_looks_the_refused_places_up_once(tmp_path, monkeypatch, lane):
    """Resolving every credential store per name made a miss over 20,000 refused links take half a minute,
    and the wait told how many refused names had matched."""
    _bind_local(monkeypatch, tmp_path)
    monkeypatch.setenv("HERMES_NATIVE_FILE_READ", "1" if lane == "native" else "0")
    vault, _plain = _refused_neighbours(tmp_path)
    lookups: list[int] = []
    stores = file_safety._credential_store_dirs
    monkeypatch.setattr(file_safety, "_credential_store_dirs", lambda: lookups.append(1) or stores())
    costs = []
    for count, refused in ((2, True), (60, True), (5, False), (60, False)):
        folder = tmp_path / f"many{count}{refused}"
        folder.mkdir()
        for i in range(count):
            (folder / f"notes{i:03}.txt").symlink_to(vault / "RFN1.txt" if refused else tmp_path / "ok.txt")
        lookups.clear()
        reply = _j(read_file_tool(str(folder / "notes.txt"), task_id=f"t-once-{lane}"))
        assert len(reply.get("similar_files", [])) == (0 if refused else 5), reply
        costs.append(len(lookups))
    assert costs[0] == costs[1] and costs[2] == costs[3], costs
    # Refused names that match as well as the ordinary one, and sort before it, do not push it out.
    (tmp_path / "many60True" / "notes999.txt").write_text("x\n", encoding="utf-8")
    reply = _j(read_file_tool(str(tmp_path / "many60True" / "notes.tx"), task_id=f"t-once-{lane}"))
    assert reply["similar_files"] == [str(tmp_path / "many60True" / "notes999.txt")]


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize("lane", ["native", "shell"])
@pytest.mark.parametrize("moment", ["listing", "opening", "opening, then gone"])
def test_a_file_refused_since_the_listing_is_not_read_or_named(tmp_path, monkeypatch, lane, moment):
    """The refused places are looked up once per listing: a profile made after that must still be refused."""
    _bind_local(monkeypatch, tmp_path)
    monkeypatch.setenv("HERMES_NATIVE_FILE_READ", "1" if lane == "native" else "0")
    store = tmp_path / ".hermes" / "profiles" / "new" / "auth.json"
    plain = tmp_path / "plain"
    plain.mkdir()
    link = plain / "my\u00a0notes.txt"
    link.symlink_to(plain / "ok.txt" if moment == "opening" else store)
    (plain / "ok.txt").write_text("fine\n", encoding="utf-8")
    owner, name = (Searcher, "whole_names") if moment == "listing" else (ShellFileOperations, "read_file")
    run = getattr(owner, name)

    def with_new_profile(self, path, *args, **kwargs):
        if moment != "listing" and "\u00a0" not in path:
            return run(self, path, *args, **kwargs)
        found = run(self, path, *args, **kwargs) if moment == "listing" else None
        store.parent.mkdir(parents=True, exist_ok=True)
        store.write_text("SECRET\n", encoding="utf-8")
        link.unlink()
        link.symlink_to(store)
        found = found or run(self, path, *args, **kwargs)
        if moment == "opening, then gone":
            shutil.rmtree(store.parent)
        return found

    monkeypatch.setattr(owner, name, with_new_profile)
    opened = []
    if moment == "listing":
        read_file = ShellFileOperations.read_file
        monkeypatch.setattr(ShellFileOperations, "read_file", lambda self, path, *args, **kwargs: (
            opened.append(path), read_file(self, path, *args, **kwargs))[1])
    for miss in ("my notes.txt", "my\u00a0note.txt"):
        raw = read_file_tool(str(plain / miss), task_id=f"t-since-{lane}-{moment}")
        assert "SECRET" not in raw and (link.name not in raw or not store.exists()), raw
        assert not [path for path in opened if path.endswith("my\u00a0notes.txt")]
        if moment != "listing":
            break  # a near miss opens nothing
        shutil.rmtree(store.parent)


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize("lane", ["native", "shell"])
def test_look_alike_names_work_without_find(tmp_path, monkeypatch, lane):
    _bind_local(monkeypatch, tmp_path)
    monkeypatch.setenv("HERMES_NATIVE_FILE_READ", "1" if lane == "native" else "0")
    run = LocalEnvironment.execute
    monkeypatch.setattr(LocalEnvironment, "execute", lambda self, command, *args, **kwargs: run(
        self, "find() { echo 'find: not found' >&2; return 127; }; shopt -s dotglob; " + command, *args, **kwargs))
    _vault, plain = _refused_neighbours(tmp_path)
    task = f"t-nofind-{lane}"
    for miss in ("RFNlin.txt", "RFNdirec.txt", "RFN space.txt"):
        raw = read_file_tool(str(plain / miss), task_id=task)
        assert "SECRET" not in raw and "similar_files" not in raw and "File not found" in raw, raw
    (plain / ".RFNplain.txt").write_text("x\n", encoding="utf-8")
    (plain / "RFNplain.txt").write_text("x\n", encoding="utf-8")
    assert _j(read_file_tool(str(plain / "RFNplai.txt"), task_id=task))["similar_files"] == [str(plain / "RFNplain.txt")]
    (plain / "it\u2019s a.txt").write_text("fine\n", encoding="utf-8")
    assert "fine" in _j(read_file_tool(str(plain / "it's a.txt"), task_id=task))["content"]
    empty = tmp_path / "empty"
    empty.mkdir()
    assert not _j(read_file_tool(str(empty / "a.txt"), task_id=task)).get("similar_files")


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize("name", [".env", "link.txt"])
def test_patch_does_not_quote_a_file_that_cannot_be_read(tmp_path, monkeypatch, name):
    """A project .env may be edited, but read_file refuses its content, so a patch reply must not hold it."""
    _bind_local(monkeypatch, tmp_path)
    env, target = tmp_path / ".env", tmp_path / name
    env.write_text("A=1\nDB=SECRET-db\nC=3\nC=3\n", encoding="utf-8")
    if name != ".env":
        target.symlink_to(env)
    task = f"t-quote-{name}"

    def v4a(body):
        return patch_tool(patch=f"*** Begin Patch\n{body}\n*** End Patch", task_id=task)

    def replace(old, new):
        return patch_tool(path=str(target), old_string=old, new_string=new, task_id=task)

    missed = [replace("A=1\nDB=SECRE\nqqq", "x"), replace("C=3", "x"),
              v4a(f"*** Update File: {target}\n@@\n-A=1\n-DB=SECXYZ\n-qqq\n+x")]
    assert all(_j(raw)["success"] is False and _j(raw)["_withheld"] for raw in missed), missed
    assert len({raw for raw in missed}) == 1, missed
    landed = [replace("A=1", "A=2"), v4a(f"*** Update File: {target}\n@@\n-A=2\n+A=3")]
    assert env.read_text(encoding="utf-8") == "A=3\nDB=SECRET-db\nC=3\nC=3\n"
    landed.append(v4a(f"*** Delete File: {target}"))
    assert not target.is_symlink() and not target.exists()
    assert all(_j(raw)["success"] and _j(raw)["files_modified"] for raw in landed), landed
    assert not any("SECRET" in raw or "C=3" in raw for raw in missed + landed), missed + landed
    plain = tmp_path / "plain.txt"
    plain.write_text("a\nb\n", encoding="utf-8")
    assert "+c" in _j(patch_tool(path=str(plain), old_string="b", new_string="c", task_id=task))["diff"]


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize("lane", ["native", "shell"])
@pytest.mark.parametrize("then", [
    "*** Update File: {link}\n@@\n-A=1\n+A=2", "*** Delete File: {link}", "*** Update File: {link}\n@@\n-A=1\n-plain\n+x",
    "*** Update File: {link}\n@@\n-A=1\n+A=2\n*** Update File: {last}\n@@\n-z\n+y"])
def test_patch_does_not_quote_a_refused_file_its_own_move_leads_to(tmp_path, monkeypatch, lane, then):
    """A relative link leads to the .env only once the patch has moved it, so each operation is judged when it runs."""
    _bind_local(monkeypatch, tmp_path)
    monkeypatch.setenv("HERMES_NATIVE_FILE_READ", "1" if lane == "native" else "0")
    old, new = tmp_path / "a", tmp_path / "b"
    old.mkdir()
    new.mkdir()
    (old / "cfg").write_text("A=1\nplain\n", encoding="utf-8")
    (old / "l").symlink_to("cfg")
    (new / ".env").write_text("A=1\nDB=SECRET-db\nC=3\n", encoding="utf-8")
    (new / "cfg").symlink_to(".env")
    (tmp_path / "z.txt").write_text("z\n", encoding="utf-8")
    body = f"*** Move File: {old / 'l'} -> {new / 'l'}\n" + then.format(link=new / "l", last=tmp_path / "z.txt")
    raw = patch_tool(patch=f"*** Begin Patch\n{body}\n*** End Patch", task_id=f"t-moved-{lane}")
    assert not (old / "l").is_symlink(), raw  # the move ran
    assert "SECRET" not in raw and "C=3" not in raw and _j(raw)["_withheld"], raw


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize("moment", ["before the read", "during the read", "before the read, and back"])
def test_patch_does_not_quote_a_file_swapped_for_a_refused_one_after_the_first_check(tmp_path, monkeypatch, moment):
    _bind_local(monkeypatch, tmp_path)
    env, target = tmp_path / ".env", tmp_path / "cfg.txt"
    file_ops, read = file_tools._get_file_ops, ShellFileOperations._read_exact_bytes

    def swap():
        target.unlink(missing_ok=True)
        target.symlink_to(env)

    def file_ops_after_swap(task_id):  # the patch has judged its headers and waited for its locks
        if moment != "during the read":
            swap()
        return file_ops(task_id)

    def read_around_swap(self, path, *args, **kwargs):
        if moment == "during the read":
            swap()
        found = read(self, path, *args, **kwargs)
        if moment.endswith("back"):
            target.unlink()
            target.write_text("A=1\n", encoding="utf-8")
        return found

    monkeypatch.setattr(file_tools, "_get_file_ops", file_ops_after_swap)
    monkeypatch.setattr(ShellFileOperations, "_read_exact_bytes", read_around_swap)
    for edit in ({"path": str(target), "old_string": "A=1", "new_string": "A=2"},
                 {"patch": f"*** Begin Patch\n*** Update File: {target}\n@@\n-A=1\n+A=2\n*** End Patch"}):
        env.write_text("A=1\nDB=SECRET-db\n", encoding="utf-8")
        target.unlink(missing_ok=True)
        target.write_text("A=1\n", encoding="utf-8")
        raw = patch_tool(**edit, task_id="t-swapped")
        assert "SECRET" not in raw and _j(raw)["_withheld"], raw


@pytest.mark.platforms("linux", "macos")
def test_patch_and_write_do_not_name_a_refused_file(tmp_path, monkeypatch):
    _bind_local(monkeypatch, tmp_path)
    _vault, plain = _refused_neighbours(tmp_path)
    home = tmp_path / ".hermes"
    for n, (folder, miss) in enumerate(((home, "auth.jso"), (plain, "RFNlin.txt"), (plain, "RFNdirec.txt"),
                                        (plain, "RFN space.txt"))):
        path = folder / miss
        replies = [patch_tool(mode="replace", path=str(path), old_string="a", new_string="b", task_id=f"t-pw-{n}")]
        for body in (f"*** Update File: {path}\n@@\n-a\n+b", f"*** Delete File: {path}",
                     f"*** Move File: {path} -> {folder / 'moved.txt'}"):
            replies.append(patch_tool(mode="patch", patch=f"*** Begin Patch\n{body}\n*** End Patch",
                                      task_id=f"t-pw-{n}"))
        assert all(_j(reply).get("error") for reply in replies), replies
        replies.append(write_file_tool(str(path), "new\n", task_id=f"t-pw-{n}"))
        path.unlink(missing_ok=True)
        replies.append(patch_tool(mode="patch", patch=f"*** Begin Patch\n*** Add File: {path}\n+new\n*** End Patch",
                                  task_id=f"t-pw-{n}"))
        for reply in replies:
            shown = reply.replace(miss, "")
            assert not any(name in shown for name in ("SECRET", "similar_files", "auth.json", "RFN")), reply


def test_read_views_tail_directory_unicode_retry_and_dedup_loop(tmp_path, monkeypatch):
    _bind_local(monkeypatch, tmp_path)
    log = tmp_path / "app.log"
    log.write_text("".join(f"row-{i}\n" for i in range(1, 21)), encoding="utf-8")

    # Negative offset reads the last N lines with real line numbers.
    tail = _j(read_file_tool(str(log), offset=-3, limit=10, task_id="tv"))
    assert not tail.get("error")
    assert "18|row-18" in tail["content"] and "20|row-20" in tail["content"]

    # Directory path returns listing instead of error.
    listing = _j(read_file_tool(str(tmp_path), task_id="tv"))
    assert not listing.get("error") and "app.log" in json.dumps(listing)

    # Unicode NFC/NBSP filename repair & AGENT.md -> AGENTS.md suggestion.
    nbsp_file = tmp_path / "caf\u00e9\u00a0notes.txt"
    nbsp_file.write_text("espresso\n", encoding="utf-8")
    repaired = _j(read_file_tool(str(tmp_path / (unicodedata.normalize("NFD", "caf\u00e9") + " notes.txt")), task_id="tu"))
    assert not repaired.get("error") and "espresso" in repaired["content"]

    (tmp_path / "AGENTS.md").write_text("# rules\n", encoding="utf-8")
    miss_agent = _j(read_file_tool(str(tmp_path / "AGENT.md"), task_id="tu"))
    assert miss_agent.get("error") and any("AGENTS.md" in s for s in miss_agent.get("similar_files", []))

    # Dedup stub -> 3rd read blocked -> other tool / file change / reset_file_dedup clears block.
    target = tmp_path / "dedup.txt"
    target.write_text("v1\n", encoding="utf-8")
    r1 = _j(read_file_tool(str(target), task_id="td"))
    assert "1|v1" in r1["content"]
    r2 = _j(read_file_tool(str(target), task_id="td"))
    assert "1|v1" not in r2.get("content", "") and not r2.get("error")
    r3 = _j(read_file_tool(str(target), task_id="td"))
    assert r3.get("error") or "BLOCKED" in json.dumps(r3)

    # Background review fork sharing parent task_id gets real content, never stub.
    tok = set_current_write_origin(BACKGROUND_REVIEW)
    try:
        r_fork = _j(read_file_tool(str(target), task_id="td"))
        assert "1|v1" in r_fork.get("content", "")
    finally:
        reset_current_write_origin(tok)

    # Intervening tool call or file modification or compaction reset restores full read.
    notify_other_tool_call("td")
    target.write_text("v2\n", encoding="utf-8")
    r4 = _j(read_file_tool(str(target), task_id="td"))
    assert "1|v2" in r4["content"]
    file_tools_read_tracking.reset_file_dedup("td")
    r5 = _j(read_file_tool(str(target), task_id="td"))
    assert "1|v2" in r5["content"]

    # Reads the dedup stub never answers (the review fork) still loop-guard: the 3rd identical read
    # warns with content, the 4th is BLOCKED without it.
    tok = set_current_write_origin(BACKGROUND_REVIEW)
    try:
        loop = [_j(read_file_tool(str(target), task_id="tloop")) for _ in range(4)]
    finally:
        reset_current_write_origin(tok)
    assert all("1|v2" in r["content"] for r in loop[:3]) and "_warning" in loop[2]
    assert "BLOCKED" in (loop[3].get("error") or "") and "content" not in loop[3]

    # A region whose content changes between reads (an external writer, same size) is not a loop:
    # every read serves the new content with no "unchanged" warning and no block.
    live = tmp_path / "colors.txt"
    changing = []
    for color in ("cyan", "gold", "pink", "mint"):
        live.write_text(f"{color}\nblue\n", encoding="utf-8")
        changing.append(_j(read_file_tool(str(live), task_id="tchange")))
    assert [f"1|{c}" in r.get("content", "") for c, r in zip(("cyan", "gold", "pink", "mint"), changing)] == [True] * 4
    assert not any("_warning" in r or r.get("error") for r in changing)

    # Negative cache: a repeated miss is served from the cache without touching the backend, per task;
    # out-of-band creation then defeats the cache immediately.
    ghost = tmp_path / "ghost.txt"
    backend_reads: list[str] = []
    real_read = ShellFileOperations.read_file

    def counting_read(self, path, *args, **kwargs):
        backend_reads.append(path)
        return real_read(self, path, *args, **kwargs)

    monkeypatch.setattr(ShellFileOperations, "read_file", counting_read)
    first_miss = _j(read_file_tool(str(ghost), task_id="tneg"))
    assert "File not found" in (first_miss.get("error") or "") and len(backend_reads) == 1
    assert _j(read_file_tool(str(ghost), task_id="tneg")) == first_miss and len(backend_reads) == 1
    assert "File not found" in (_j(read_file_tool(str(ghost), task_id="tneg-other")).get("error") or "")
    assert len(backend_reads) == 2  # another task's miss is its own
    ghost.write_text("appeared\n", encoding="utf-8")
    r_found = _j(read_file_tool(str(ghost), task_id="tneg"))
    assert not r_found.get("error") and "appeared" in r_found["content"]

    # Char-budget truncation (multi-line & single-line clamping) via config.yaml.
    home = tmp_path / ".hermes"
    home.mkdir(exist_ok=True)
    (home / "config.yaml").write_text(json.dumps({"file_read_max_chars": 60}), encoding="utf-8")
    big_txt = tmp_path / "budget.txt"
    big_txt.write_text("".join(f"line-{i:03d} payload\n" for i in range(1, 20)), encoding="utf-8")
    r_bud = _j(read_file_tool(str(big_txt), task_id="tbud"))
    assert r_bud.get("truncated") is True and r_bud.get("truncated_by") == "bytes" and r_bud.get("next_offset", 0) > 1

    one_long = tmp_path / "onelong.txt"
    one_long.write_text("Z" * 120 + "\n", encoding="utf-8")
    r_long = _j(read_file_tool(str(one_long), task_id="tbud"))
    assert r_long.get("truncated") is True and r_long.get("truncated_lines") is True

    # Consecutive identical search loop blocks on 4th repeat; paginating offset does not block.
    from tools.builtin.files.tool import search_tool
    for i in range(1, 4):
        sr = _j(search_tool(pattern="v2", path=str(tmp_path), task_id="tsloop"))
        assert not sr.get("error"), f"call {i} unexpectedly blocked: {sr}"
    sr4 = _j(search_tool(pattern="v2", path=str(tmp_path), task_id="tsloop"))
    assert sr4.get("error") or "BLOCKED" in json.dumps(sr4)
    sr_page = _j(search_tool(pattern="v2", path=str(tmp_path), offset=1, task_id="tsloop"))
    assert not sr_page.get("error")


def test_secret_file_read_redaction_and_source_policy(tmp_path, monkeypatch):
    _bind_local(monkeypatch, tmp_path)
    home = tmp_path / ".hermes"
    home.mkdir(exist_ok=True)

    # Quoted YAML under HERMES_HOME masks secrets while keeping non-secret code examples;
    # outside HERMES_HOME preserves plain examples.
    secret_cfg = home / "config.yaml"
    synth = "3JcQ1UqZ8mNp4Rt6vWx2Yb9Ad0Ef7Gh5Ij2kS"
    secret_cfg.write_text(
        f'password: "shortsecret"\nADS_API_TOKEN: {synth}\napi_key: "os.getenv(\'OPENAI_API_KEY\')"\n',
        encoding="utf-8",
    )
    r_home = _j(read_file_tool(str(secret_cfg), task_id="tsec"))
    assert not r_home.get("error")
    assert synth not in r_home["content"]
    assert 'password: "shortsecret"' not in r_home["content"]
    assert 'api_key: "os.getenv(\'OPENAI_API_KEY\')"' in r_home["content"]

    plain_cfg = tmp_path / "config.yaml"
    plain_cfg.write_text('password: "shortsecret"\n', encoding="utf-8")
    r_plain = _j(read_file_tool(str(plain_cfg), task_id="tsec"))
    assert 'password: "shortsecret"' in r_plain["content"]

    # Credential stores (.netrc, .pgpass, .aws/credentials) mask stored passwords.
    secret = "hunter2weak"
    for rel, body in (
        (".netrc", f"machine api.example.com login bob password {secret}\n"),
        (".pgpass", f"db.example.com:5432:app:bob:{secret}\n"),
        (".aws/credentials", f"[default]\naws_secret_access_key = {secret}\n"),
    ):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
        r_cred = _j(read_file_tool(str(p), task_id="tcred"))
        assert not r_cred.get("error") and secret not in r_cred["content"]


@pytest.mark.platforms("linux")
def test_linux_device_and_proc_read_guards(tmp_path, monkeypatch):
    _bind_local(monkeypatch, tmp_path)
    for blocked in ("/dev/zero", "/dev/urandom", "/proc/self/environ", "/proc/self/cmdline",
                    "/proc/self/maps", "/proc/self/fd/0", "/proc/1/task/1/environ"):
        assert is_blocked_device_path(blocked) or get_read_block_error(blocked)
    assert not is_blocked_device_path("/proc/cpuinfo")
    assert not is_blocked_device_path("/dev/null")

    link = tmp_path / "link_zero"
    link.symlink_to("/dev/zero")
    assert _j(read_file_tool(str(link), task_id="tdev")).get("error")

    # Every symlink hop is checked, not only the final target: /dev/stdin -> /proc/self/fd/0 is blocked
    # mid-chain while its realpath (a pty, pipe or /dev/null) is not. Relative to the task cwd, not
    # the process cwd.
    (tmp_path / "stdin-link").symlink_to("/dev/../dev/stdin")
    elsewhere = tmp_path / "process-cwd"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    hop = _j(read_file_tool("stdin-link", task_id="tdev-hop"))
    assert "device file" in (hop.get("error") or ""), hop


@pytest.mark.platforms("posix")
def test_read_file_on_fifo_errors_without_blocking(tmp_path, monkeypatch):
    _bind_local(monkeypatch, tmp_path)
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    res = _j(read_file_tool(str(fifo), task_id="tfifo"))
    assert res.get("success") is False and "block" in res.get("note", "").lower()
