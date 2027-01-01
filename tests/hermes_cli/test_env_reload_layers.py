"""``/reload`` and the layers of a profile's keys: root ``.env``, own ``.env``, ``.op.env``, project ``.env``, the shell,
a secret source and a managed pin. For a profile that lists the name in ``secrets.inherit_env``:

P1  with no file changed it changes nothing, after every load sequence with and without the project file, and what the
    loads left is what the first load of a fresh process gives;
P2  after the files are deleted in any order it gives what a fresh process that loads the remaining files gives.

A profile that lists no name keeps what ``/reload`` did before (``env_reload_unlisted.json``). Values are labels.
"""
import contextlib
import itertools
import json
import os
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings, strategies as st

from agent.secret_sources import registry
from agent.secret_sources.base import FetchResult
from terminal_backends.local import restore_managed_env
from hermes_cli import env_loader, env_reload
from hermes_cli.config import reload_env
from hermes_constants import hermes_home_key

NAME, PIN, OTHER = NAMES = "OPENROUTER_API_KEY", "XAI_API_KEY", "GROQ_API_KEY"
LAYERS = ("root", ".env", ".op.env", "project")
LABELS = dict(zip(LAYERS, ("root", "env", "openv", "project")))
STATE = ("_DOTENV_PUBLISHED", "_INHERITED_SEEN", "_INHERITED_LIVE", "_SECRET_SOURCE_VALUES_BY_HOME",
         "_SECRET_SOURCE_RESTORE_BY_HOME", "_SECRET_SOURCE_WRITES_BY_HOME", "_DOTENV_SEEN", "_APPLIED_HOMES",
         "_LOADED_DOTENV_KEYS", "_MANAGED_DOTENV_KEYS", "_RELOAD_RECEIPTS")
SEQUENCES = ((True,), (False,), (True, False), (False, True), (True, True))  # each load: with the project file or not
UNLISTED = Path(__file__).parents[1] / "fixtures" / "env_reload_unlisted.json"


class Rig:
    """A named profile and its files. ``start`` is a new process: the loader's state and the environment start over."""

    def __init__(self, tmp_path, monkeypatch, *, listed=True, pin=False, source=None):
        self.monkeypatch, self.home, managed = monkeypatch, tmp_path / "hermes" / "profiles" / "a", tmp_path / "managed"
        self.home.mkdir(parents=True)
        managed.mkdir()
        self.managed = managed / ".env"
        self.files = {"root": tmp_path / "hermes" / ".env", ".env": self.home / ".env",
                      ".op.env": self.home / ".op.env", "project": tmp_path / "project.env"}
        (tmp_path / "hermes" / "config.yaml").write_text("{}\n")
        (self.home / "config.yaml").write_text("secrets:\n  other: 1\n" + f"  inherit_env: [{NAME}]\n" * listed
                                               + "  fake:\n    enabled: true\n" * bool(source))
        if pin:
            self.managed.write_text(f"{PIN}=${{{NAME}:-none}}\n")
        monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
        if source:
            self._source(override=source == "override")
        self.clean = {k: v for k, v in os.environ.items() if k not in (*NAMES, "OP_SERVICE_ACCOUNT_TOKEN")}

    def _source(self, override):
        class Fake:
            name, label, shape = "fake", "Fake", "mapped"

            def override_existing(self, _cfg):
                return override

            def protected_env_vars(self, _cfg):
                return ()

        self.monkeypatch.setattr(registry, "_ordered_enabled_sources", lambda _cfg, **_kw: [Fake()])
        self.answers(secrets={NAME: "vault"})

    def answers(self, **result):
        """What the source says from now on, and have the next load ask it again."""
        self.monkeypatch.setattr(registry, "_fetch_with_timeout", lambda *_a: FetchResult(**result))
        env_loader.reset_secret_source_cache(self.home)

    def start(self, values, *loads, shell=None, **launch):
        for state in STATE:
            getattr(env_loader, state).clear()
        env_reload._RECEIPTS.clear()
        env_loader._LAUNCH_ENVIRON = None
        environ = {**self.clean, "HERMES_HOME": str(self.home), **({NAME: shell} if shell else {}), **launch}
        os.environ.clear()
        os.environ.update(environ)
        self.monkeypatch.setattr(env_loader, "_PROCESS_START_ENV", environ)
        for layer in LAYERS:
            self.set(layer, values.get(layer))
        for with_project in loads:
            self.load(with_project)

    def set(self, layer, value):
        """Write *layer*'s one line, or delete the file (the root profile keeps an empty one)."""
        if value is not None:
            self.files[layer].write_text(f"{NAME}={value}\n")
        elif layer == "root":
            self.files[layer].write_text("")
        else:
            self.files[layer].unlink(missing_ok=True)

    def load(self, with_project=True):
        env_loader.load_hermes_dotenv(hermes_home=self.home,
                                      **({"project_env": self.files["project"]} if with_project else {}))

    def source_wrote(self):
        return NAME in env_loader._SECRET_SOURCE_WRITES_BY_HOME.get(hermes_home_key(self.home), {})

    def now(self):
        return [os.environ.get(NAME), os.environ.get(PIN)]

    def reloaded(self):
        reload_env()
        return self.now()


@pytest.fixture(autouse=True)
def _process(monkeypatch):
    saved = dict(os.environ)
    for state in STATE:
        monkeypatch.setattr(env_loader, state, type(getattr(env_loader, state))())
    monkeypatch.setattr(env_loader, "_LAUNCH_ENVIRON", None)
    monkeypatch.setattr(env_reload, "_RECEIPTS", {})
    yield
    os.environ.clear()
    os.environ.update(saved)


def _p1(rig, equal):
    """``(state, after the loads, after one /reload, after two)`` for every set of layers and load sequence."""
    for present in itertools.product((False, True), repeat=4):
        values = {layer: "same" if equal else LABELS[layer] for layer, on in zip(LAYERS, present) if on}
        for shell, loads in itertools.product((None, "shell"), SEQUENCES):
            rig.start(values, *loads, shell=shell)
            yield (sorted(values), shell, loads), rig.now(), rig.reloaded(), rig.reloaded()


def _p2(rig, equal):
    """``(state, after /reload, in a fresh process)`` at each step of deleting the four layers in every order."""
    values = {layer: "same" if equal else LABELS[layer] for layer in LAYERS}
    for shell in (None, "shell"):
        fresh = {}
        for count in range(4):
            for left in itertools.combinations(LAYERS, count):
                rig.start({layer: values[layer] for layer in left}, True, shell=shell)
                fresh[frozenset(left)] = rig.now()
        for order in itertools.permutations(LAYERS):
            rig.start(values, True, shell=shell)
            for step, layer in enumerate(order, 1):
                rig.set(layer, None)
                yield (order[:step], shell), rig.reloaded(), fresh[frozenset(order[step:])]


grid = pytest.mark.parametrize("pin, equal", list(itertools.product((False, True), repeat=2)))


@grid
def test_reload_with_no_file_changed_changes_nothing(tmp_path, monkeypatch, pin, equal):
    """Judged by a fresh process, not by what the loads left: a second load must not differ from the first either."""
    rig, rows = Rig(tmp_path, monkeypatch, pin=pin), []
    for state, *results in list(_p1(rig, equal)):
        present, shell, loads = state
        rig.start({layer: "same" if equal else LABELS[layer] for layer in present}, any(loads), shell=shell)
        if any(result != rig.now() for result in results):
            rows.append((state, results, rig.now()))
    assert not rows, f"{len(rows)} of 160, first {rows[:5]}"


def test_a_second_load_keeps_a_managed_pin_on_an_op_env_value(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch)
    rig.managed.write_text(f"{PIN}=${{{NAME}:-none}}\n")
    for extra in ("", "OP_SERVICE_ACCOUNT_TOKEN=token\n"):  # with the token there the next load used to skip the file
        rig.start({})
        rig.files[".op.env"].write_text(f"{NAME}=op\n{extra}")
        for step in (rig.load, rig.load, reload_env, rig.load):
            step()
            assert rig.now() == ["op", "op"]


def test_a_line_that_refers_to_itself_keeps_the_launch_value(tmp_path, monkeypatch):
    """The launch value is then no copy of a line: it stays after other lines change, and after this one goes."""
    rig = Rig(tmp_path, monkeypatch)
    for line in (f"{PIN}=${{{PIN}}}\n", f"{OTHER}=${{{PIN}}}\n{PIN}=${{{OTHER}}}\n"):  # itself, or by way of another
        rig.start({}, **{PIN: "launch"})
        own = rig.files[".env"]
        own.write_text(line)
        rig.load()
        assert rig.now() == [None, "launch"]
        for text in (f"{line}{NAME}=first\n", f"{line}{NAME}=second\n", f"{NAME}=second\n", ""):
            own.write_text(text)
            reload_env()
            assert rig.now() == [dict(x.split("=") for x in text.split()).get(NAME), "launch"]
            rig.load()
            assert rig.now()[1] == "launch"


def _lines(layer):
    """Any lines of one file: labels, blanks and references to the same or another name."""
    values = st.sampled_from([f"{layer}-1", f"{layer}-2", "", *(f"${{{n}}}" for n in NAMES), *(f"${{{n}:-d}}" for n in NAMES)])
    return st.dictionaries(st.sampled_from(NAMES), values, max_size=3)


FILES = (*LAYERS, "managed")
STEP = st.one_of(st.booleans(), st.just("reload"), st.sampled_from(FILES).flatmap(
    lambda layer: st.tuples(st.just(layer), st.none() | _lines(layer.strip(".")))))


@pytest.mark.parametrize("source", [None, "fill", "override"])
@settings(max_examples=150, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(st.tuples(*(_lines(layer.strip(".")) for layer in FILES)), st.sets(st.sampled_from(NAMES)), st.lists(STEP, max_size=6))
def test_reload_equals_a_fresh_load_when_lines_refer_to_each_other(
        tmp_path_factory, monkeypatch, source, files, shell, steps):
    """A step is a load (with the project file or not), a ``/reload`` or a file's new content. One difference is
    expected: a source that fills gaps wrote nothing while a file or the shell had its key, so what it would write now
    is not known here until it is asked again. Nor then under a managed pin of that key (the next test)."""
    rig = Rig(tmp_path_factory.mktemp("rig"), monkeypatch, source=source)
    launch, files = {name: f"launch-{name}" for name in shell}, dict(zip(FILES, files))

    def write():
        for layer, lines in files.items():
            path = rig.files.get(layer, rig.managed)
            if lines is None and layer != "root":
                path.unlink(missing_ok=True)
            else:
                path.write_text("".join(f"{name}={value}\n" for name, value in (lines or {}).items()))

    def now():
        return [os.environ.get(name) for name in NAMES]

    rig.start({}, **launch)
    write()
    rig.load()
    for step in (*steps, "reload", True):
        if step == "reload":
            reload_env()
        elif isinstance(step, tuple):
            files[step[0]] = step[1]
            write()
        else:
            rig.load(step)
    got, unasked = now(), source == "fill" and not rig.source_wrote()
    env_loader.reset_secret_source_cache(rig.home)
    rig.load()
    reload_env()
    refreshed = now()
    rig.start({}, **launch)
    write()
    rig.load()
    assert refreshed == now() or (unasked and NAME in (files["managed"] or {}))
    assert got == now() or (unasked and rig.source_wrote())


def test_a_source_asked_again_still_yields_to_a_managed_pin_on_its_own_name(tmp_path, monkeypatch):
    """An expected difference from a fresh load. A source that fills gaps is asked about the live environment, where the
    pin still stands: taking it out for the question would show other threads the name without its pin."""
    rig = Rig(tmp_path, monkeypatch, source="fill")
    rig.managed.write_text(f"{NAME}=${{{NAME}:-none}}\n")
    rig.start({".env": "env"}, True)
    rig.set(".env", None)
    assert rig.reloaded() == ["none", None]
    env_loader.reset_secret_source_cache(rig.home)
    rig.load()
    assert rig.now() == ["none", None]
    rig.start({}, True)
    assert rig.now() == ["vault", None]


@grid
def test_reload_after_deleting_files_in_any_order_equals_a_fresh_load(tmp_path, monkeypatch, pin, equal):
    """No row is expected to differ: ``/reload`` reads every file of the load again."""
    rig = Rig(tmp_path, monkeypatch, pin=pin)
    differ = [row for row in _p2(rig, equal) if row[1] != row[2]]
    assert not differ, f"{len(differ)} of 192, first {differ[:5]}"


@pytest.mark.parametrize("source", ["fill", "override"])
def test_reload_beside_a_secret_source_differs_only_where_the_source_must_be_asked_again(tmp_path, monkeypatch, source):
    """``/reload`` does not ask a source again. One that fills gaps wrote nothing while a file or the shell had the key,
    so its value is not known here: a fresh process gets it, ``/reload`` leaves the key unset until the next source
    refresh. That is every row where a fresh process gets the source's value from a source that only fills."""
    rig = Rig(tmp_path, monkeypatch, pin=True, source=source)
    rows = list(_p2(rig, equal=False))
    differ = [row for row in rows if row[1] != row[2]]
    expected = [(state, [None, "none"], ["vault", "vault"]) for state, _got, fresh in rows
                if source == "fill" and fresh == ["vault", "vault"]]
    assert differ == expected and len(expected) == (0 if source == "override" else 30)


def test_an_own_line_that_expands_to_nothing_leaves_the_sources_value(tmp_path, monkeypatch):  # d85354a88d14
    rig = Rig(tmp_path, monkeypatch, pin=True, source="fill")
    rig.start({".env": "${UNSET_NAME}"}, True)
    assert rig.now() == rig.reloaded() == rig.reloaded() == ["vault", "vault"]


def test_a_load_without_the_project_file_does_not_forget_its_keys(tmp_path, monkeypatch):  # 994aace48562
    rig = Rig(tmp_path, monkeypatch)
    rig.start({".env": "env"}, True)
    rig.files["project"].write_text(f"{PIN}=project\n")  # a name the profile does not list
    rig.load()
    rig.load(with_project=False)
    assert rig.now() == rig.reloaded() == ["env", "project"]
    rig.files["project"].write_text("")
    assert rig.reloaded() == ["env", None]


def test_removing_a_root_key_keeps_an_identical_project_value(tmp_path, monkeypatch):  # 96628ec93d5d
    rig = Rig(tmp_path, monkeypatch)
    rig.start({"root": "same", "project": "same"}, True)
    rig.set("root", None)
    assert rig.reloaded() == rig.reloaded() == ["same", None]


def test_a_value_deleted_from_a_skipped_op_env_does_not_return_as_a_launch_value(tmp_path, monkeypatch):  # de9b23b5edc7
    rig = Rig(tmp_path, monkeypatch)
    rig.start({"root": "root", ".op.env": "old"}, True, shell="old", OP_SERVICE_ACCOUNT_TOKEN="launcher")
    assert rig.now() == ["old", None]
    rig.set(".op.env", None)
    assert rig.reloaded() == ["root", None]
    rig.set("root", None)
    assert rig.reloaded() == rig.reloaded() == [None, None]


def test_a_deleted_own_key_leaves_a_managed_pin_at_the_first_reload(tmp_path, monkeypatch):  # 9c88481cc122
    rig = Rig(tmp_path, monkeypatch, pin=True)
    rig.start({".env": "first"}, True)
    rig.set(".env", "rotated")
    assert rig.reloaded() == ["rotated", "rotated"]
    rig.files[".env"].write_text("")
    assert rig.reloaded() == [None, "none"]


@pytest.mark.parametrize("layer", LAYERS)
def test_a_load_between_a_deletion_and_reload_does_not_hide_the_deletion(tmp_path, monkeypatch, layer):
    """A gateway loads the files again every turn, and a load never unsets a deleted line's value."""
    rig = Rig(tmp_path, monkeypatch)
    rig.start({layer: "old"}, True)
    rig.set(layer, None)
    rig.load()
    rig.load()
    assert rig.reloaded() == [None, None]


@pytest.mark.platforms("posix")
@pytest.mark.skipif(getattr(os, "geteuid", lambda: 1)() == 0, reason="root reads any file")
@pytest.mark.parametrize("token", ["launcher", None])
def test_an_unreadable_op_env_matters_only_where_a_load_reads_it(tmp_path, monkeypatch, token):  # 351d0cf85d94
    rig = Rig(tmp_path, monkeypatch)
    rig.start({".env": "old", ".op.env": "op"}, True, **({"OP_SERVICE_ACCOUNT_TOKEN": token} if token else {}))
    rig.files[".op.env"].chmod(0)
    rig.set(".env", "new")
    assert rig.reloaded() == ["new" if token else "old", None]


@pytest.mark.parametrize("line", ["", "${UNSET_NAME}"])
def test_a_second_load_keeps_a_fill_sources_value_over_a_blank_own_line(tmp_path, monkeypatch, line):  # 17ba8e9650c1
    rig = Rig(tmp_path, monkeypatch, pin=True, source="fill")
    rig.start({".env": line}, True, True)
    assert rig.now() == rig.reloaded() == ["vault", "vault"]


def test_a_line_sees_the_inherited_value_a_source_overrides(tmp_path, monkeypatch):  # 3fcfb0c850d8
    rig = Rig(tmp_path, monkeypatch, source="override")
    rig.start({"root": "root"}, True)
    assert rig.now() == ["vault", None]
    rig.files[".env"].write_text(f"{PIN}=${{{NAME}:-missing}}\n")
    assert rig.reloaded() == ["vault", "root"]
    rig.start({"root": "root"})
    rig.files[".env"].write_text(f"{PIN}=${{{NAME}:-missing}}\n")
    rig.load()
    assert rig.now() == ["vault", "root"]


@pytest.mark.parametrize("layer", [".env", ".op.env", "project"])
@pytest.mark.parametrize("root", [None, "root"])
@pytest.mark.parametrize("source", ["fill", "override"])
def test_a_later_load_hides_the_sources_value_from_a_files_line(tmp_path, monkeypatch, source, root, layer):
    """The source comes after the files: the first load of a process gives the line what was there before it."""
    rig = Rig(tmp_path, monkeypatch, source=source)
    rig.start({"root": root})
    rig.files[layer].write_text(f"{PIN}=${{{NAME}:-none}}\n")
    for step in (rig.load, rig.load, reload_env, rig.load):
        step()
        assert rig.now() == ["vault", root or "none"]


def test_a_later_load_shows_a_line_the_inherited_value_above_a_shell_value_the_source_kept(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch, source="fill")
    rig.start({"root": "root"}, shell="shell")
    rig.files[".env"].write_text(f"{PIN}=${{{NAME}}}\n")
    for step in (rig.load, rig.load, reload_env, rig.load):
        step()
        assert rig.now() == ["shell", "root"]


@pytest.mark.parametrize("source", ["fill", "override"])
def test_a_managed_pin_on_the_sources_own_name_survives_a_load_after_reload(tmp_path, monkeypatch, source):
    rig = Rig(tmp_path, monkeypatch, source=source)
    rig.start({}, True)
    rig.managed.write_text(f"{NAME}=${{{NAME}:-none}}\n")
    for step in (reload_env, rig.load, rig.load, reload_env):
        step()
        assert rig.now() == ["vault", None]


def test_a_changed_root_key_reaches_a_line_beside_a_source_that_fills_it(tmp_path, monkeypatch):  # c927cb652585
    rig = Rig(tmp_path, monkeypatch, source="fill")
    rig.start({"root": "old"})
    rig.files[".env"].write_text(f"{PIN}=${{{NAME}}}\n")
    rig.load()
    assert rig.now() == ["vault", "old"]
    rig.set("root", "new")
    assert rig.reloaded() == rig.reloaded() == ["vault", "new"]


@pytest.mark.parametrize("shell", [None, "shell"])
@pytest.mark.parametrize("root", [None, "old", "vault"])
def test_a_root_value_equal_to_the_overriding_sources_leaves_it_in_place(tmp_path, monkeypatch, root, shell):  # 89e85e9877a1
    rig = Rig(tmp_path, monkeypatch, source="override")
    rig.start({"root": root}, True, shell=shell)
    rig.set("root", "vault")
    for step in (rig.load, rig.load, reload_env, rig.load):
        step()
        assert rig.now() == ["vault", None]


outage = pytest.mark.parametrize("root, shell, line", list(itertools.product(
    (None, "root", "vault"), (None, "shell"),
    ({}, {".env": "own"}, {".env": f"${{{NAME}}}"}, {".op.env": "op"}, {"project": f"${{{NAME}:-none}}"}))))


@outage
def test_an_overriding_source_that_is_down_keeps_its_value(tmp_path, monkeypatch, root, shell, line):
    """Through loads, a ``/reload`` and an edit, as while it was up; it is asked twice and then recovers."""
    rig = Rig(tmp_path, monkeypatch, source="override")
    rig.start({"root": root, **line}, True, shell=shell)
    for _ in range(2):
        rig.answers(error="down")
        for step in (rig.load, rig.load, reload_env, rig.load):
            step()
            assert rig.now() == ["vault", None]
        rig.set("root", "vault")
        assert rig.reloaded() == ["vault", None]
    rig.answers(secrets={NAME: "rotated"})
    rig.load()
    assert rig.now() == rig.reloaded() == ["rotated", None]


@outage
@pytest.mark.parametrize("down_first", [False, True])
def test_a_source_that_answers_without_the_name_gives_it_back(tmp_path, monkeypatch, root, shell, line, down_first):
    """Only a source that is down keeps its value: one that no longer supplies the name leaves what the files give."""
    rig, values = Rig(tmp_path, monkeypatch, source="override"), {"root": root, **line}
    rig.start(values, True, shell=shell)
    if down_first:
        rig.answers(error="down")
        rig.load()
    rig.answers(secrets={})
    rig.load()
    if "project" in line and (root, shell) == ("vault", None):  # an older difference: this one takes a second load
        rig.load()
    got = rig.now()
    rig.start(values, True, shell=shell)
    assert got == rig.now()


def test_a_source_that_no_longer_overrides_yields_to_the_own_line(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch, source="override")
    rig.start({".env": "own"}, True)
    assert rig.now() == ["vault", None]
    rig._source(override=False)
    for step in (rig.load, rig.load, reload_env):
        step()
        assert rig.now() == ["own", None]


@pytest.mark.platforms("posix")
@pytest.mark.skipif(getattr(os, "geteuid", lambda: 1)() == 0, reason="root reads any file")
@pytest.mark.parametrize("refused", ["file", "folder"])
def test_a_managed_file_that_cannot_be_read_keeps_its_pins(tmp_path, monkeypatch, refused):  # ff741f0250c4
    """Over the profile's own line and an inherited value, through a load and an edit; only a deletion revokes them."""
    rig = Rig(tmp_path, monkeypatch)
    rig.start({"root": "root", ".env": "own"})
    rig.managed.write_text(f"{NAME}=managed\n{PIN}=pin-${{{NAME}}}\n")
    rig.load()
    path = rig.managed if refused == "file" else rig.managed.parent
    mode = path.stat().st_mode
    path.chmod(0)
    try:
        for own in ("own", "edited", None):
            rig.files[".env"].write_text(f"{OTHER}={own}\n" + (f"{NAME}={own}\n" if own else ""))
            assert rig.reloaded() == rig.reloaded() == ["managed", "pin-managed"]
            assert os.environ[OTHER] == str(own)
            assert restore_managed_env({NAME: "routed"}) == {NAME: "managed", PIN: "pin-managed"}
            with contextlib.suppress(PermissionError):  # a load still fails on the refused file, as the first one does
                rig.load()
            assert rig.now() == ["managed", "pin-managed"]
    finally:
        path.chmod(mode)
    assert rig.reloaded() == ["managed", "pin-managed"]
    rig.managed.unlink()
    assert rig.reloaded() == ["root", None]
    assert restore_managed_env({NAME: "routed"}) == {NAME: "routed"}


def test_a_deleted_managed_value_does_not_return_as_a_launch_value(tmp_path, monkeypatch):  # aa0ddff950ef
    rig = Rig(tmp_path, monkeypatch)
    rig.managed.write_text(f"{NAME}=managed\n")
    rig.start({}, True, shell="managed")
    rig.managed.write_text("")
    assert rig.reloaded() == rig.reloaded() == [None, None]


@pytest.mark.platforms("windows")
def test_a_line_sees_a_lower_case_name_of_its_own_file(tmp_path, monkeypatch):  # 6651c9a04805
    """Names fold in the process environment there, not inside one file."""
    rig = Rig(tmp_path, monkeypatch)
    rig.start({})
    for part in ("example", "rotated"):
        rig.files[".env"].write_text(f"key_part={part}\n{NAME}=${{key_part}}\n")
        (reload_env if part == "rotated" else rig.load)()
        assert rig.now() == [part, None]
    rig.files[".op.env"].write_text(f"{NAME.lower()}=op\n")
    rig.load()
    assert rig.now() == ["rotated", None]


def test_a_deleted_managed_pin_is_no_longer_policy_for_a_routed_child(tmp_path, monkeypatch):  # dada3a7549f0
    rig = Rig(tmp_path, monkeypatch)
    rig.start({".env": "launch"}, True)
    for text, child in ((f"{NAME}=managed\n", "managed"), ("", "routed")):
        rig.managed.write_text(text)
        reload_env()
        assert restore_managed_env({NAME: "routed"}) == {NAME: child}


@pytest.mark.parametrize("config", ["", "terminal:\n  cwd: /configured\n"])
def test_reload_keeps_the_working_directory_the_cli_selected(tmp_path, monkeypatch, config):  # c86774c24b6a
    """Also when another line was edited, and after one more load."""
    rig = Rig(tmp_path, monkeypatch)
    with (rig.home / "config.yaml").open("a") as file:
        file.write(config)
    rig.start({".env": "env"})
    rig.files["project"].write_text("TERMINAL_CWD=/project\n")
    rig.load()
    os.environ["TERMINAL_CWD"] = "/workspace"  # as hermes_cli.cli_config_load does after the load
    for edit in (None, "first", "second"):
        if edit:
            rig.set(".env", edit)
        reload_env()
        assert os.environ["TERMINAL_CWD"] == "/workspace"


def test_reload_with_no_file_changed_restores_only_what_it_restored_before(tmp_path, monkeypatch):
    """A value code of this process set since the load: the profile's own line takes it back, another file's does not."""
    rig = Rig(tmp_path, monkeypatch)
    rig.start({".env": "env"})
    rig.files["project"].write_text(f"{PIN}=project\n")
    rig.load()
    os.environ.update({NAME: "code", PIN: "code"})
    assert rig.reloaded() == rig.reloaded() == ["env", "code"]


def _unlisted(tmp_path, monkeypatch):
    """Every observation for a profile that lists nothing, as one index string per grid row into the values seen."""
    seen, rows = [], []
    for number, (pin, equal) in enumerate(itertools.product((False, True), repeat=2)):
        (tmp_path / str(number)).mkdir()
        rig = Rig(tmp_path / str(number), monkeypatch, listed=False, pin=pin)
        for observed in (_p1(rig, equal), _p2(rig, equal)):
            row = ""
            for _state, *results in observed:
                for result in results:
                    if result not in seen:
                        seen.append(result)
                    row += chr(ord("A") + seen.index(result))
            rows.append(row)
    return {"seen": seen, "rows": rows}


def test_a_profile_that_lists_no_name_reloads_as_before(tmp_path, monkeypatch):
    """Recorded with ``_unlisted`` at 88405a43c296, the commit before ``env_reload``. It pins what ``/reload`` does, not
    what it should do: there it drops a key only ``.op.env`` or the project file sets, and drops or defaults a managed
    pin (P1 fails in 56 of 160 states without a pin and in all 160 with one)."""
    assert _unlisted(tmp_path, monkeypatch) == json.loads(UNLISTED.read_text())
