"""t_6ee5ae02: what a compaction asks the filesystem does not grow with the transcript or the skill tree.

In a busy gateway each file call hands the GIL to another thread, so calls per string and per folder entry
turned into minutes. Counts, not times. Every secret value here is made up."""
import contextlib
import json
import os
import threading
import time
import types

import pytest

from agent import memory_manager, prompt_builder as pb, redact_home_files, redact_secret_sources, secret_served, skill_folders
from agent.redact import redact_for_egress
from agent.redact_secret_sources import REDACTED_SECRET_SOURCE_VALUE

SERVED, HOME_FILE, VAULT = "k7Qp2xRa9served", "Wq8ZtN5rLx2Vmnop3JhG6sKd", "TSTvaultValue00012"
MASKS = {SERVED: secret_served.MASK, HOME_FILE: REDACTED_SECRET_SOURCE_VALUE, VAULT: secret_served.VAULT_MASK}
SID = "20261228_000000_abcdef"


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    root = tmp_path / "fleet"
    home = root / "profiles" / "worker"
    for folder in (home, root / "state" / "secret-served", root / "secrets" / "op-cache", root / "config"):
        folder.mkdir(parents=True)
    _json(root / "config" / "secret-classes.json", {"never_print_names": {"password": "password"}, "printable_names": []})
    for name, ref, value in (("a" * 64, "op://v/i/code", SERVED), ("b" * 64, "op://v/i/password", VAULT)):
        _json(root / "secrets" / "op-cache" / f"{name}.json", {"ref": ref, "value": value, "fetched_at": 1})
    _json(root / "state" / "secret-served" / f"{SID}.jsonl", {"cache_file": "a" * 64 + ".json", "class": "recovery"})
    (home / ".env").write_text(f"SERVICE_API_KEY={HOME_FILE}\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_SESSION_ID", SID)
    monkeypatch.delenv("HERMES_SESSION_KEY", raising=False)
    monkeypatch.delenv("OP_CACHE_DIR", raising=False)
    for name in ("_HELD", "_VIEWS", "_DUE", "_ROOTS", "_NAMED"):
        monkeypatch.setattr(redact_home_files, name, {})
    monkeypatch.setattr(redact_secret_sources, "_VALUES_BY_HOME", {})
    secret_served.clear_served_values()
    yield root
    secret_served.clear_served_values()


def _json(path, doc):
    path.write_text(json.dumps(doc) + "\n", encoding="utf-8")


def _ledger(fleet):
    return fleet / "state" / "secret-served" / f"{SID}.jsonl"


def _serve(fleet, value):
    """What a command that prints a recovery code leaves behind."""
    name = value.encode().hex().ljust(64, "0") + ".json"
    _json(fleet / "secrets" / "op-cache" / name, {"ref": "op://v/i/code", "value": value, "fetched_at": 1})
    with open(_ledger(fleet), "a", encoding="utf-8") as ledger:
        ledger.write(json.dumps({"cache_file": name, "class": "recovery"}) + "\n")


def _transcript(strings):
    values = list(MASKS)
    return [{"role": "tool", "content": f"row {i}: {values[i % 3]} seen" if i % 50 < 3 else f"row {i}: the build ended"}
            for i in range(strings)]


@pytest.fixture
def file_calls(monkeypatch):
    """This thread's calls of the functions the masks ask the filesystem with."""
    seen, me = [], threading.current_thread()

    def count(module, name):
        real = getattr(module, name)

        def counted(*args, **kwargs):
            if threading.current_thread() is me:
                seen.append((name, str(args[0]) if args else ""))
            return real(*args, **kwargs)
        monkeypatch.setattr(module, name, counted)
    for name in ("stat", "lstat", "scandir"):
        count(os, name)
    for name in ("exists", "realpath"):
        count(os.path, name)
    return seen


def test_a_hand_off_asks_the_files_once_not_once_per_string(fleet, file_calls, monkeypatch):
    monkeypatch.setattr(redact_home_files, "_RECHECK_S", 3600.0)  # its look once a second goes by time, not by strings
    counts = []
    for strings in (20, 1000):  # each row is two strings: role and content
        memory_manager._redact_messages_for_egress(_transcript(20))  # loaded
        file_calls.clear()
        memory_manager._redact_messages_for_egress(_transcript(strings))
        counts.append(len(file_calls))
        assert file_calls.count(("stat", str(_ledger(fleet)))) == 2  # the reading, and the look at its end
    assert max(counts) < 100, counts


def test_a_hand_off_masks_what_a_string_by_string_scrub_masks(fleet):
    rows = _transcript(200)
    out = memory_manager._redact_messages_for_egress(rows)
    alone = [redact_for_egress(row["content"], urls=True, keep_phone_numbers=True) for row in rows]
    assert [row["content"] for row in out] == alone
    expected = [row["content"] for row in rows]
    for value, mask in MASKS.items():
        expected = [text.replace(value, mask) for text in expected]
    assert alone == expected


def test_a_value_served_after_one_hand_off_is_masked_in_the_next(fleet):
    memory_manager._redact_messages_for_egress(_transcript(4))
    late = "m3Vt9LzB7late"
    _serve(fleet, late)
    out = memory_manager._redact_messages_for_egress([{"role": "tool", "content": f"code {late}"}])
    assert late not in out[0]["content"]


@pytest.mark.parametrize("changes", [1, 2, 3])
def test_a_value_served_while_a_hand_off_runs_is_masked_in_it(fleet, monkeypatch, changes):
    """One value is served after the first string of each of the first ``changes`` walks. The third walk asks the
    lists at every string, so it also masks what is served during it."""
    late, real, walks = ["m3Vt9LzB7one", "p8Kd2WqX5two", "r6Hj4TnC1three"], memory_manager._scrub, []

    def scrub(text, **kwargs):
        out = real(text, **kwargs)
        if text.startswith("first"):
            walks.append(text)
            if len(walks) <= changes:
                _serve(fleet, late[len(walks) - 1])
        return out
    monkeypatch.setattr(memory_manager, "_scrub", scrub)
    first, second = memory_manager._redact_for_provider(f"first {late[0]} {late[1]}", "second " + " ".join(late))
    assert len(walks) == min(changes + 1, 3)
    assert not any(value in first + second for value in late[:changes])
    assert all(value in second for value in late[changes:])


def test_an_answer_that_met_an_unreadable_file_is_asked_again_in_the_same_hand_off(fleet, monkeypatch):
    """Held for the whole walk, it would leave every later string unmasked."""
    real_load, real_read, fails = secret_served._load, redact_home_files._credentials, ["served", "home"]
    monkeypatch.setattr(redact_home_files, "_RECHECK_S", 0.0)

    def load(*args):
        return fails.remove("served") if "served" in fails else real_load(*args)

    def read(*args):
        if "home" in fails:
            fails.remove("home")
            raise OSError("busy")
        return real_read(*args)
    monkeypatch.setattr(secret_served, "_load", load)
    monkeypatch.setattr(redact_home_files, "_credentials", read)
    with secret_served.one_reading():
        first, second = (redact_for_egress(f"{SERVED} {HOME_FILE}") for _ in range(2))
    assert not fails and SERVED in first
    assert SERVED not in second and HOME_FILE not in second


@pytest.fixture
def clock(monkeypatch):
    """The monotonic clock both masks read, moved by hand."""
    now = [1000.0]
    fake = types.SimpleNamespace(**{**vars(time), "monotonic": lambda: now[0]})
    monkeypatch.setattr(redact_home_files, "time", fake)
    monkeypatch.setattr(secret_served, "time", fake)
    return now


def test_a_home_file_recheck_that_falls_due_during_a_hand_off_is_made(fleet, clock):
    """A credential stored after the last look and before the hand-off: some of its strings can hold it."""
    late = "Zr4HtY8wQe1Uio6PaS9dFg"
    redact_for_egress("the build ended")
    (fleet / "profiles" / "worker" / ".env").write_text(f"SERVICE_API_KEY={late}\n", encoding="utf-8")
    with secret_served.one_reading():
        clock[0] += 0.5
        assert late in redact_for_egress(f"row {late}")  # not due yet, as outside of a hand-off
        clock[0] += 1.0
        assert late not in redact_for_egress(f"row {late}")


def test_a_vault_refresh_that_falls_due_during_a_hand_off_is_started(fleet, clock):
    late = "TSTlateVaultValue00077"
    redact_for_egress("the build ended")
    _json(fleet / "secrets" / "op-cache" / ("d" * 64 + ".json"), {"ref": "op://v/j/password", "value": late, "fetched_at": 1})
    with secret_served.one_reading():
        clock[0] += 299
        assert late in redact_for_egress(f"row {late}")
        clock[0] += 2
        redact_for_egress("the build ended")
        for thread in threading.enumerate():
            if thread.name == "vault-mask-refresh":
                thread.join(10)
        assert late not in redact_for_egress(f"row {late}")


def test_an_off_switch_removed_during_a_hand_off_masks_again(fleet):
    switch = fleet / "state" / "secret-guard-off"
    switch.touch()
    with secret_served.one_reading():
        assert VAULT in redact_for_egress(f"row {VAULT}")
        switch.unlink()
        text = redact_for_egress(" ".join(MASKS))
    assert not any(value in text for value in MASKS)


@pytest.fixture
def skills(tmp_path, monkeypatch):
    import utils.files as uf
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(uf, "RACY_MTIME_WINDOW_NS", 0)
    monkeypatch.setattr(pb, "get_disabled_skill_names", lambda *_: set())
    pb.clear_skills_system_prompt_cache(clear_snapshot=True)
    for i in range(5):
        _skill(tmp_path / "skills", f"ops-{i}", "Alpha.")
    return tmp_path / "skills"


def _skill(skills, name, description):
    path = skills / "devops" / name / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\nname: {name}\ndescription: {description}\n---\nBody.\n", encoding="utf-8")


def _listed(file_calls, skills):
    return [path for name, path in file_calls if name == "scandir" and path.startswith(str(skills))]


@pytest.mark.platforms("posix")
def test_a_prompt_build_lists_only_the_skill_folders_that_changed(skills, file_calls):
    pb.build_skills_system_prompt()
    file_calls.clear()
    first = pb.build_skills_system_prompt()
    assert _listed(file_calls, skills) == []
    pb.build_skills_system_prompt(available_tools={"terminal"})  # a new index over the same tree
    assert _listed(file_calls, skills) == []

    _skill(skills, "ops-0", "Beta, rewritten in place.")
    assert "ops-0: Beta, rewritten in place." in pb.build_skills_system_prompt() != first
    _skill(skills, "ops-new", "Gamma.")
    file_calls.clear()
    assert "ops-new: Gamma." in pb.build_skills_system_prompt()
    assert set(_listed(file_calls, skills)) == {str(skills / "devops"), str(skills / "devops" / "ops-new")}
    (skills / "devops" / "ops-1" / "SKILL.md").unlink()
    assert "ops-1:" not in pb.build_skills_system_prompt()


@pytest.mark.platforms("posix")
def test_a_link_that_starts_to_resolve_is_followed(skills, tmp_path):
    """The folder that holds the link does not change when its target appears."""
    (skills / "linked").symlink_to(tmp_path / "elsewhere")
    assert "ops-far" not in pb.build_skills_system_prompt()
    _skill(tmp_path / "elsewhere", "ops-far", "Far.")
    assert "ops-far: Far." in pb.build_skills_system_prompt()


@pytest.mark.platforms("posix")
def test_a_folder_changed_a_moment_ago_is_listed_again(skills, monkeypatch):
    """A second change in the same clock tick would leave its signature as it was."""
    import utils.files as uf
    monkeypatch.setattr(uf, "RACY_MTIME_WINDOW_NS", 3_600_000_000_000)
    monkeypatch.setattr(skill_folders, "_KEPT", type(skill_folders._KEPT)())
    assert len(list(skill_folders.walk(str(skills)))) == 7
    assert not skill_folders._KEPT


@pytest.mark.platforms("posix")
def test_the_kept_walk_agrees_with_os_walk(skills):
    (skills / "devops" / "note.txt").write_text("x", encoding="utf-8")
    (skills / "alias").symlink_to(skills / "devops")
    real = [(folder, sorted(dirs), sorted(files)) for folder, dirs, files in os.walk(skills, followlinks=True)]
    for _ in range(2):
        assert [(f, sorted(d), sorted(n)) for f, d, n in skill_folders.walk(str(skills))] == real


@pytest.mark.platforms("posix")
def test_an_entry_that_cannot_be_told_keeps_its_siblings(skills, monkeypatch):
    real, bad = os.scandir, str(skills / "devops" / "ops-2")

    class Entry:
        def __init__(self, entry):
            self.name, self.is_dir, self._entry = entry.name, entry.is_dir, entry

        def is_symlink(self):
            if self._entry.path == bad:
                raise OSError("busy")
            return self._entry.is_symlink()

    @contextlib.contextmanager
    def scandir(path):
        with real(path) as entries:
            yield map(Entry, entries)
    monkeypatch.setattr(skill_folders, "_KEPT", type(skill_folders._KEPT)())
    monkeypatch.setattr(os, "scandir", scandir)
    walked = {folder: dirs for folder, dirs, _ in skill_folders.walk(str(skills))}
    assert sorted(walked[str(skills / "devops")]) == [f"ops-{i}" for i in range(5)]
    assert str(skills / "devops") not in skill_folders._KEPT[str(skills)]  # listed again next time
