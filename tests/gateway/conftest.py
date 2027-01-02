"""Shared fixtures for gateway tests.

The ``_ensure_telegram_mock`` helper guarantees that a minimal mock of
the ``telegram`` package is registered in :data:`sys.modules` **before**
any test file triggers ``from plugins.platforms.telegram.adapter import ...``.

Without this, pytest sessions that happen to collect
``test_telegram_caption_merge.py`` (bare top-level import, no per-file
mock) first will cache ``ChatType = None`` from the production
ImportError fallback, causing 30+ downstream test failures wherever
``ChatType.GROUP`` / ``ChatType.SUPERGROUP`` is accessed.

Individual test files may still call their own ``_ensure_telegram_mock``
— it short-circuits when the mock is already present.

Plugin-adapter anti-pattern guard
---------------------------------
Tests for platform plugins (``plugins/platforms/<name>/adapter.py``)
must load the adapter via
:func:`tests.gateway._plugin_adapter_loader.load_plugin_adapter`, not by
adding the plugin directory to ``sys.path`` and doing a bare
``from adapter import ...``. The guard at the bottom of this file
scans test module ASTs at collection time and fails collection with a
pointer to the helper if the anti-pattern is detected.

Rationale: every plugin ships its own ``adapter.py``, and two tests each
inserting their plugin dir on ``sys.path[0]`` race for
``sys.modules["adapter"]`` in the same pytest session. Whichever collects
first wins; the other fails with ``ImportError``, and the polluted
``sys.path`` cascades into unrelated tests. See PR #17764 for the
incident.
"""

import ast
import asyncio
import importlib.util
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest


@pytest.fixture(autouse=True)
def _gateway_placement_root_receipt(_hermetic_environment, monkeypatch):
    """A production gateway carries PLACEMENT_ROOT_RECEIPT (the allocd plist value); without it the kanban
    dispatcher logs one ERROR at boot (t_77aa2e0e). Give the gateway suite the same env so a healthy startup
    logs no ERROR. The root conftest's provisioning fixture treats this placeholder as unset."""
    from tests.conftest import TEST_PLACEMENT_ROOT_RECEIPT

    monkeypatch.setenv("PLACEMENT_ROOT_RECEIPT", TEST_PLACEMENT_ROOT_RECEIPT)


@pytest.fixture(autouse=True)
def _wake_queue_past_boot(monkeypatch):
    """An empty board-wake queue that gives out slots, as after a gateway's first notifier tick (t_af5e0309).
    A test of the boot itself replaces it with ``WakeQueue()``."""
    from gateway import kanban_wake_queue

    queue = kanban_wake_queue.WakeQueue()
    queue.open()
    monkeypatch.setattr(kanban_wake_queue, "QUEUE", queue)


@pytest.fixture
def durable_chat_queue(monkeypatch):
    """Chats on the session authority's durable FIFO (``gateway.chat_queue_in_process: false``).

    The fork keeps chats on the in-process queue by default (operator ruling, parity slice 2, lane 11);
    a test of upstream's durable queue names this fixture. A test that boots a real daemon sets the key
    in that daemon's config.yaml instead."""
    from gateway.run import GatewayRunner

    monkeypatch.setattr(GatewayRunner, "_load_chat_queue_in_process", staticmethod(lambda: False))


@pytest.fixture
def later(monkeypatch):
    """``later(seconds)`` moves the loop's clock: every timer due by then fires now."""
    loop_offset = [0.0]

    def move(seconds):
        loop = asyncio.get_running_loop()
        if not loop_offset[0]:
            real = loop.time
            monkeypatch.setattr(loop, 'time', lambda: real() + loop_offset[0], raising=False)
        loop_offset[0] += seconds
    return move


@pytest.fixture(autouse=True)
def _restore_os_environ_after_test(_hermetic_environment):
    """Snapshot ``os.environ`` at setup and diff-restore it at teardown.

    **Why:** ``load_gateway_config()`` (``gateway/config.py``) bridges
    ``config.yaml`` platform settings into the process environment via *raw
    assignment* — ``os.environ["TELEGRAM_ALLOWED_TOPICS"] = ...``,
    ``os.environ["SLACK_ALLOWED_CHANNELS"] = ...`` and ~40 sibling keys across 7
    platforms. A raw ``os.environ[...] =`` write is **NOT** reverted by
    ``monkeypatch`` (monkeypatch only undoes what *it* set), so any test body that
    calls the loader leaks those values into every later test in the same
    process. A later test that builds a real ``SlackAdapter``/``TelegramAdapter``
    then reads the leaked gating var and silently changes behavior (e.g. a leaked
    ``TELEGRAM_ALLOWED_TOPICS=8`` makes a general-topic guest message fail the
    allowed-topics gate; a leaked ``SLACK_ALLOWED_CHANNELS`` drops a mention
    before ``handle_message``). These only bite single-process / random-order
    runs (the per-file CI runner gets a fresh interpreter), so CI is green while
    a local ``-p randomly`` run fails.

    **The fix is by construction and immune to *how* the bridge codes the write
    (literal, loop, ``update``, ``setdefault``, computed key):** snapshot the
    whole environment at setup and re-establish it exactly at teardown. There is
    no enumerated var list anywhere — the source of truth is the live
    ``os.environ`` — so the fix can never drift as the bridge adds vars, and it
    fails *closed* (anything a test mutates is reverted).

    **Scope & ordering:** gateway-scoped (this conftest), so the blast radius
    equals the suite whose evidence we run. It explicitly depends on the root
    ``_hermetic_environment`` fixture (requested as a parameter) so it is
    guaranteed to snapshot the *already-clean* env (after the root fixture's
    HERMES_HOME redirect + credential/behavioral strip) and to finalize *before*
    the root fixture's monkeypatch undo — the dependency is explicit so a future
    autouse-ordering change can't silently invert it.

    **What this does NOT do (honest scope):** it reverts only *test-induced*
    mutations. A bridge-gating var inherited from the CI/dev shell at session
    start is faithfully *preserved* (not stripped) — ambient-env hygiene is the
    root ``_hermetic_environment`` strip list's job, not this fixture's.
    """
    snapshot = dict(os.environ)
    try:
        yield
    finally:
        # Re-establish the exact snapshot: revert test-added, test-removed, and
        # test-changed keys in one shot. (clear()+update() over the live mapping
        # so the same os.environ object identity is preserved for any code
        # holding a reference.)
        if os.environ != snapshot:
            os.environ.clear()
            os.environ.update(snapshot)


# Module slots whose identity several gateway test files mutate at import (by
# installing a mock ``telegram``/``discord`` into ``sys.modules`` — often via
# ``setdefault`` so the FIRST file to run wins the slot — and by popping +
# reimporting the consumer). A file that does this without restoring leaks two
# things into every later single-process test:
#   1. the ``sys.modules`` slot itself (a foreign mock with different type
#      objects — e.g. ``discord.DMChannel`` is a different class than the one a
#      later test patches, so its ``isinstance`` checks silently mismatch);
#   2. the CONSUMER module's early-bound globals — ``gateway.platforms.telegram``
#      caches ``ParseMode``/``ChatType`` from whatever ``telegram.constants`` was
#      live at its import; ``plugins.platforms.discord.adapter`` caches the
#      ``discord`` module object — so a rebind during one test poisons the
#      identity every later test reads (the PR #89 ParseMode-plain-string leak,
#      reappearing under random order via a different leaker than the one #89
#      fixed; and the discord-mock-identity leak).
_GUARDED_SYS_MODULE_SLOTS = (
    "telegram",
    "telegram.ext",
    "telegram.constants",
    "telegram.request",
    "telegram.error",
    "discord",
    "discord.ext",
    "discord.ext.commands",
)

# Consumer modules + the attribute names they early-bind from the slots above.
# We snapshot/restore these attributes IN PLACE on the live module object (NOT by
# re-import — a fresh import makes a NEW module object, but consumers that did
# ``from gateway.platforms.telegram import X`` at their module top read X from the
# ORIGINAL module __dict__, so the live dict is what must be reverted).
_GUARDED_CONSUMER_BINDINGS = {
    "gateway.platforms.telegram": ("ParseMode",),
    "plugins.platforms.discord.adapter": ("discord",),
}


@pytest.fixture(autouse=True)
def _restore_mock_module_slots_after_test(_hermetic_environment):
    """Snapshot + restore the ``sys.modules`` mock slots and consumer bindings.

    By construction (no per-file fixture to forget): any test that mutates a
    guarded ``telegram``/``discord`` ``sys.modules`` slot, or rebinds a consumer
    module's early-bound ``ParseMode``/``ChatType``/``discord`` global, has that
    mutation reverted at teardown — so it cannot poison a later test in a
    single-process / random-order run. Mirrors the ``os.environ`` snapshot/restore
    fixture above, applied to ``sys.modules`` + the consumer bindings.

    Only reverts state that actually CHANGED during the test (identity compare),
    so the steady-state shared mocks the suite relies on are untouched on the
    overwhelming majority of tests that don't mutate these slots.

    **Setup-time normalization (the collection-time-poison case):** some leaker
    files install a plain-STRING ParseMode mock (``ParseMode.MARKDOWN_V2 =
    "MarkdownV2"``) at *module import / collection* time — BEFORE any test setup
    runs — via ``setdefault`` (so they win the slot only when it's empty). A
    snapshot-then-restore can't fix that: by this test's setup the consumer is
    ALREADY poisoned, so the snapshot captures the poison. So at setup we also
    *detect the poison signature* (consumer ``ParseMode.MARKDOWN_V2`` is a plain
    ``str`` whose repr lost the ``MARKDOWN_V2`` member name) and re-bind the
    consumer's ``ParseMode``/``ChatType`` to the canonical conftest telegram mock,
    so every test starts from a good binding regardless of collection order. (The
    canonical mock's members are MagicMock attributes whose repr DOES carry the
    member name — what the real ``StringEnum`` and the telegram tests rely on.)
    """
    _normalize_poisoned_telegram_consumer_binding()
    sentinel = object()
    slot_snapshot = {name: sys.modules.get(name, sentinel) for name in _GUARDED_SYS_MODULE_SLOTS}
    binding_snapshot = {}
    for mod_name, attrs in _GUARDED_CONSUMER_BINDINGS.items():
        mod = sys.modules.get(mod_name)
        if mod is not None:
            binding_snapshot[mod_name] = {a: getattr(mod, a, sentinel) for a in attrs}
    try:
        yield
    finally:
        # 1. Restore the sys.modules slots to their pre-test identity.
        for name, prior in slot_snapshot.items():
            current = sys.modules.get(name, sentinel)
            if current is prior:
                continue
            if prior is sentinel:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = prior
        # 2. Restore consumer early-bound globals IN PLACE on the live module.
        for mod_name, attrs in binding_snapshot.items():
            mod = sys.modules.get(mod_name)
            if mod is None:
                continue
            for attr, prior in attrs.items():
                if getattr(mod, attr, sentinel) is prior:
                    continue
                if prior is sentinel:
                    if hasattr(mod, attr):
                        try:
                            delattr(mod, attr)
                        except AttributeError:
                            pass
                else:
                    setattr(mod, attr, prior)


def _parse_mode_is_poisoned(parse_mode) -> bool:
    """True when a ParseMode object is the leaked plain-string poison.

    The poison signature: ``MARKDOWN_V2`` is a plain ``str`` (``"MarkdownV2"``)
    whose repr LOST the member name. A real ``StringEnum`` member and the gateway
    test env's ``MagicMock`` member both keep ``MARKDOWN_V2`` in their repr — only
    the leaked plain string does not. (Asserting on repr, not ``==``: ParseMode is
    a ``str`` subclass so ``MARKDOWN_V2 == "MarkdownV2"`` is True for BOTH the real
    enum and the poison — a ``==`` check can't tell them apart.)
    """
    member = getattr(parse_mode, "MARKDOWN_V2", None)
    return isinstance(member, str) and "MARKDOWN_V2" not in repr(member)


def _normalize_poisoned_telegram_consumer_binding() -> None:
    """If the telegram consumer's ParseMode is the leaked plain string, re-bind it.

    Corrects a collection-time poison (a leaker file that installed a plain-string
    ParseMode mock via ``setdefault`` before any test setup ran) so each test
    starts from a good binding. No-op when the binding is already healthy or the
    real telegram library is installed.

    The healthy replacement is a ``MagicMock`` ParseMode whose members keep their
    name in ``repr`` (``<MagicMock name='...ParseMode.MARKDOWN_V2'>``) — matching
    what the real ``StringEnum`` member and the normal gateway-test mock provide,
    and what the telegram tests assert via ``"MARKDOWN_V2" in repr(parse_mode)``.
    """
    consumer = sys.modules.get("gateway.platforms.telegram")
    if consumer is None:
        return
    # If the real telegram library is installed, never touch the binding.
    tg = sys.modules.get("telegram")
    if tg is not None and hasattr(tg, "__file__"):
        return
    parse_mode = getattr(consumer, "ParseMode", None)
    if parse_mode is None or not _parse_mode_is_poisoned(parse_mode):
        return
    # Build a healthy ParseMode whose members keep their name in repr. ONLY
    # ParseMode is normalized — ChatType is NOT touched: ChatType carries
    # meaningful string values (PRIVATE="private", GROUP="group", …) that tests
    # compare against (chat_type == "group"), so replacing it with a generic
    # MagicMock whose members return arbitrary mocks would BREAK those tests. The
    # poison only ever affects ParseMode (the plain-string MARKDOWN_V2), so the
    # repair is scoped to it.
    healthy_parse_mode = MagicMock(name="ParseMode")
    consumer.ParseMode = healthy_parse_mode
    # Keep the sys.modules telegram.constants slot's ParseMode consistent so a
    # later consumer re-import also sees a healthy binding.
    constants = sys.modules.get("telegram.constants")
    if constants is not None:
        try:
            constants.ParseMode = healthy_parse_mode
        except Exception:
            pass


@pytest.fixture(autouse=True)
def _join_api_turn_workers():
    """Join the API turn workers a test left running, as its loop's teardown used to.

    API turns ran on the loop's default executor, which each test's loop teardown joined. They now
    run on ``api_server_runs``' own executor, which only an adapter disconnect retires, and most
    API-server tests never disconnect: a worker still finishing would raise the process-global
    ``api_worker_live_count`` inside the next test (the shutdown close-gate tests read it).
    """
    yield
    runs = sys.modules.get("gateway.platforms.api_server_runs")
    executor = runs.retire_api_turn_executor() if runs is not None else None
    for thread in list(getattr(executor, "_threads", ())):
        thread.join(30)


@pytest.fixture
def private_db_probe_cleanup(tmp_path):
    """Release only this test's probe fds after its explicit SQLite-handle finalizers.

    Production intentionally keeps these probes open: closing one while SQLite still
    owns the inode cancels its POSIX locks. Opt-in tests must first register normal
    runner/store cleanup and use only databases underneath their private tmp_path.
    """
    from tests.fixtures.storage_holder import header_probe_fds

    lock, fds = header_probe_fds()
    with lock:
        existing = set(fds)
    yield
    with lock:
        for key in set(fds) - existing:
            if Path(key).is_relative_to(tmp_path):
                fd, _dev, _ino = fds.pop(key)
                os.close(fd)


class _FakeEnumMember(str):
    """A python-telegram-bot-faithful stand-in for a ``StrEnum`` member.

    PTB constants (``ParseMode``, ``ChatType``) are ``StrEnum`` members:
    ``str(x)`` and equality give the *value* (``"supergroup"``) while
    ``repr(x)`` shows the qualified *member name*
    (``<ChatType.SUPERGROUP>``). Test stubs that pick only one of those
    shapes break the other consumer: plain strings fail assertions like
    ``"MARKDOWN_V2" in repr(parse_mode)``, while auto-generated MagicMock
    attributes fail the adapter's ``str(chat.type)`` normalization
    (``adapter.py`` ``_build_message_event``). This class satisfies both,
    so every telegram test sees the same semantics regardless of which
    file's mock installed first.
    """

    _qualname: str

    def __new__(cls, enum_name: str, member_name: str, value: str):
        obj = str.__new__(cls, value)
        obj._qualname = f"{enum_name}.{member_name}"
        return obj

    def __repr__(self) -> str:  # pragma: no cover - trivial
        return f"<{self._qualname}: {str.__repr__(self)}>"


def _fake_str_enum(enum_name: str, **members: str):
    """Build a ``SimpleNamespace``-like enum of :class:`_FakeEnumMember`."""
    from types import SimpleNamespace

    return SimpleNamespace(
        **{name: _FakeEnumMember(enum_name, name, value) for name, value in members.items()}
    )


def _ensure_telegram_mock() -> None:
    """Install a comprehensive telegram mock in sys.modules.

    Idempotent — skips when the real library is already imported.
    Uses ``sys.modules[name] = mod`` (overwrite) instead of
    ``setdefault`` so it wins even if a partial/broken import
    already cached a module with ``ChatType = None``.
    """
    if "telegram" in sys.modules and hasattr(sys.modules["telegram"], "__file__"):
        return  # Real library is already imported — nothing to mock
    if "telegram" not in sys.modules and importlib.util.find_spec("telegram") is not None:
        return  # Real library is installed — let real imports succeed

    mod = MagicMock()
    mod.ext.ContextTypes.DEFAULT_TYPE = type(None)
    # One shared PTB-faithful enum namespace per constant, attached to BOTH
    # access paths: ``sys.modules["telegram.constants"]`` is registered as
    # the root mock below, so ``from telegram.constants import ParseMode``
    # resolves ``mod.ParseMode`` — while config/docs-style access reads
    # ``telegram.constants.ParseMode``. Binding the same object to both
    # keeps every consumer comparing against identical members.
    _parse_mode = _fake_str_enum(
        "ParseMode", MARKDOWN="Markdown", MARKDOWN_V2="MarkdownV2", HTML="HTML"
    )
    _chat_type = _fake_str_enum(
        "ChatType",
        PRIVATE="private",
        GROUP="group",
        SUPERGROUP="supergroup",
        CHANNEL="channel",
    )
    mod.ParseMode = _parse_mode
    mod.constants.ParseMode = _parse_mode
    mod.ChatType = _chat_type
    mod.constants.ChatType = _chat_type

    # Mirror PTB's exception hierarchy: BadRequest is a semantic API error,
    # but inherits from NetworkError in python-telegram-bot 22.x.
    mod.error.TelegramError = type("TelegramError", (Exception,), {})
    mod.error.NetworkError = type("NetworkError", (mod.error.TelegramError,), {})
    mod.error.TimedOut = type("TimedOut", (mod.error.NetworkError,), {})
    mod.error.BadRequest = type("BadRequest", (mod.error.NetworkError,), {})
    mod.error.Forbidden = type("Forbidden", (mod.error.TelegramError,), {})
    mod.error.InvalidToken = type("InvalidToken", (mod.error.TelegramError,), {})

    class RetryAfter(mod.error.TelegramError):
        def __init__(self, retry_after=1):
            self.retry_after = retry_after

    mod.error.RetryAfter = RetryAfter
    mod.error.Conflict = type("Conflict", (mod.error.TelegramError,), {})

    # Update.ALL_TYPES used in start_polling()
    mod.Update.ALL_TYPES = []

    # PerChatUpdateProcessor subclasses this at import time: a MagicMock base
    # would turn the subclass itself into a mock that fails on its second call.
    class SimpleUpdateProcessor:
        def __init__(self, max_concurrent_updates):
            self.max_concurrent_updates = max_concurrent_updates

    mod.SimpleUpdateProcessor = SimpleUpdateProcessor

    for name in (
        "telegram",
        "telegram.ext",
        "telegram.constants",
        "telegram.request",
    ):
        sys.modules[name] = mod
    sys.modules["telegram.error"] = mod.error


def _ensure_discord_mock() -> None:
    """Install a comprehensive discord mock in sys.modules.

    Idempotent — skips when the real library is already imported.
    Uses ``sys.modules[name] = mod`` (overwrite) instead of
    ``setdefault`` so it wins even if a partial/broken import already
    cached the module.

    This mock is comprehensive — it includes **all** attributes needed by
    every gateway discord test file.  Individual test files should call
    this function (it short-circuits when already present) rather than
    maintaining their own mock setup.
    """
    if "discord" in sys.modules and hasattr(sys.modules["discord"], "__file__"):
        return  # Real library is already imported — nothing to mock
    if "discord" not in sys.modules and importlib.util.find_spec("discord") is not None:
        return  # Real library is installed — let real imports succeed

    from types import SimpleNamespace

    discord_mod = MagicMock()
    discord_mod.Intents.default.return_value = MagicMock()
    discord_mod.Client = MagicMock
    discord_mod.File = MagicMock
    discord_mod.DMChannel = type("DMChannel", (), {})
    discord_mod.Thread = type("Thread", (), {})
    discord_mod.ForumChannel = type("ForumChannel", (), {})
    discord_mod.Interaction = object
    discord_mod.Message = type("Message", (), {})

    # Embed: accept the kwargs production code / tests use
    # (title, description, color). MagicMock auto-attributes work too,
    # but some tests construct and inspect .title/.description directly.
    class _FakeEmbed:
        def __init__(self, *, title=None, description=None, color=None, **_):
            self.title = title
            self.description = description
            self.color = color
            self.fields = []
            self.footer = None
        def add_field(self, *, name=None, value=None, inline=False, **_):
            self.fields.append({"name": name, "value": value, "inline": inline})
            return self
        def set_footer(self, *, text=None, icon_url=None, **_):
            self.footer = {"text": text, "icon_url": icon_url}
            return self
    discord_mod.Embed = _FakeEmbed

    # ui.View / ui.Select / ui.Button: real classes (not MagicMock) so
    # tests that subclass ModelPickerView / iterate .children / clear
    # items work.
    class _FakeView:
        def __init__(self, timeout=None):
            self.timeout = timeout
            self.children = []
            self._finished = False
        def stop(self):
            self._finished = True
        def is_finished(self):
            return self._finished
        def add_item(self, item):
            self.children.append(item)
        def clear_items(self):
            self.children.clear()

    class _FakeSelect:
        def __init__(self, *, placeholder=None, options=None, custom_id=None, **_):
            self.placeholder = placeholder
            self.options = options or []
            self.custom_id = custom_id
            self.callback = None
            self.disabled = False

    class _FakeButton:
        def __init__(self, *, label=None, style=None, custom_id=None, emoji=None,
                     url=None, disabled=False, row=None, sku_id=None, **_):
            self.label = label
            self.style = style
            self.custom_id = custom_id
            self.emoji = emoji
            self.url = url
            self.disabled = disabled
            self.row = row
            self.sku_id = sku_id
            self.callback = None

    class _FakeSelectOption:
        def __init__(self, *, label=None, value=None, description=None, **_):
            self.label = label
            self.value = value
            self.description = description
    discord_mod.SelectOption = _FakeSelectOption

    # AudioSource: real class so VoiceMixer(discord.AudioSource) can subclass
    # it cleanly in tests.  MagicMock auto-attributes would make is_opus()
    # return a Mock instead of False, breaking 9 TestVoiceMixerCore tests.
    class _FakeAudioSource:
        def is_opus(self):
            return False
        def read(self):
            return b"\x00" * 3840  # one silent stereo s16 frame
        def cleanup(self):
            pass
    discord_mod.AudioSource = _FakeAudioSource

    class _FakeModal(_FakeView):
        def __init__(self, *, title=None, timeout=None, custom_id=None):
            super().__init__(timeout=timeout)
            self.title = title

    class _FakeTextInput:
        def __init__(self, *, label=None, placeholder=None, min_length=None, max_length=None, **_):
            self.label = label
            self.placeholder = placeholder
            self.min_length = min_length
            self.max_length = max_length
            self.value = ""

    class _FakeLabel:
        def __init__(self, *, text=None, component=None, description=None, **_):
            self.text = text
            self.component = component
            self.description = description

    discord_mod.ui = SimpleNamespace(
        View=_FakeView,
        Select=_FakeSelect,
        Button=_FakeButton,
        Modal=_FakeModal,
        TextInput=_FakeTextInput,
        Label=_FakeLabel,
        button=lambda *a, **k: (lambda fn: fn),
    )
    discord_mod.ButtonStyle = SimpleNamespace(
        success=1, primary=2, secondary=2, danger=3,
        green=1, grey=2, blurple=2, red=3,
    )
    discord_mod.Color = SimpleNamespace(
        orange=lambda: 1, green=lambda: 2, blue=lambda: 3,
        red=lambda: 4, purple=lambda: 5, greyple=lambda: 6,
        gold=lambda: 7,
    )

    # app_commands — needed by _register_slash_commands auto-registration
    class _FakeGroup:
        def __init__(self, *, name, description, parent=None):
            self.name = name
            self.description = description
            self.parent = parent
            self._children: dict = {}
            if parent is not None:
                parent.add_command(self)

        def add_command(self, cmd):
            self._children[cmd.name] = cmd

    class _FakeCommand:
        def __init__(self, *, name, description, callback, parent=None):
            self.name = name
            self.description = description
            self.callback = callback
            self.parent = parent

    discord_mod.app_commands = SimpleNamespace(
        describe=lambda **kwargs: (lambda fn: fn),
        choices=lambda **kwargs: (lambda fn: fn),
        Choice=lambda **kwargs: SimpleNamespace(**kwargs),
        Group=_FakeGroup,
        Command=_FakeCommand,
    )

    ext_mod = MagicMock()
    commands_mod = MagicMock()
    commands_mod.Bot = MagicMock
    ext_mod.commands = commands_mod

    for name in ("discord", "discord.ext", "discord.ext.commands"):
        sys.modules[name] = discord_mod
    sys.modules["discord.ext"] = ext_mod
    sys.modules["discord.ext.commands"] = commands_mod


# Run at collection time — before any test file's module-level imports.
_ensure_telegram_mock()
_ensure_discord_mock()


# ---------------------------------------------------------------------------
# Plugin-adapter anti-pattern guard
# ---------------------------------------------------------------------------

_GATEWAY_DIR = Path(__file__).resolve().parent
_GUARD_HINT = (
    "Plugin adapter tests must use "
    "``from tests.gateway._plugin_adapter_loader import load_plugin_adapter`` "
    "and call ``load_plugin_adapter('<plugin_name>')`` instead of inserting "
    "``plugins/platforms/<name>/`` on sys.path and doing a bare ``import "
    "adapter`` / ``from adapter import ...``. See the 'Plugin-adapter "
    "anti-pattern guard' docstring in tests/gateway/conftest.py."
)


def _scan_for_plugin_adapter_antipattern(source: str) -> list[str]:
    """Return a list of offending-line descriptions, or [] if clean.

    Flags two things:
    1. ``sys.path.insert(..., <something mentioning 'plugins/platforms'>)``
    2. ``import adapter`` or ``from adapter import ...`` at module level.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []  # Let pytest surface the real syntax error.

    offenses: list[str] = []

    for node in ast.walk(tree):
        # sys.path.insert(0, ".../plugins/platforms/...")
        if isinstance(node, ast.Call):
            func = node.func
            target_name: str | None = None
            if isinstance(func, ast.Attribute):
                # sys.path.insert / sys.path.append
                if (
                    isinstance(func.value, ast.Attribute)
                    and isinstance(func.value.value, ast.Name)
                    and func.value.value.id == "sys"
                    and func.value.attr == "path"
                    and func.attr in {"insert", "append", "extend"}
                ):
                    target_name = f"sys.path.{func.attr}"

            if target_name is not None:
                call_src = ast.unparse(node)
                # Match both the string-literal form
                # ``.../plugins/platforms/...`` and the Path-operator form
                # ``Path(...) / 'plugins' / 'platforms' / ...`` that
                # plugin tests typically use.
                _src_no_ws = "".join(call_src.split())
                if (
                    "plugins/platforms" in call_src
                    or "plugins\\platforms" in call_src
                    or "'plugins'/'platforms'" in _src_no_ws
                    or '"plugins"/"platforms"' in _src_no_ws
                ):
                    offenses.append(
                        f"line {node.lineno}: {target_name}(...) points into "
                        f"plugins/platforms/"
                    )

    # Bare `import adapter` / `from adapter import ...` anywhere (module level
    # OR inside functions — both are symptoms of the same pattern).
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "adapter":
                    offenses.append(
                        f"line {node.lineno}: ``import adapter`` "
                        f"(bare — resolves to whichever plugin's adapter.py "
                        f"is first on sys.path)"
                    )
        elif isinstance(node, ast.ImportFrom):
            if node.module == "adapter" and node.level == 0:
                offenses.append(
                    f"line {node.lineno}: ``from adapter import ...`` "
                    f"(bare — resolves to whichever plugin's adapter.py "
                    f"is first on sys.path)"
                )

    return offenses


def _fingerprint_gateway_tests() -> str:
    """Return a short fingerprint that changes when any gateway test file changes.

    Uses (mtime, size) pairs instead of content hashing — fast to compute
    (stat-only, no reads) and sufficient for cache invalidation across
    per-file subprocess runs.
    """
    import hashlib

    h = hashlib.sha256()
    for path in sorted(_GATEWAY_DIR.rglob("test_*.py")):
        try:
            st = path.stat()
            h.update(f"{path.name}:{st.st_mtime_ns}:{st.st_size}".encode())
        except OSError:
            h.update(f"{path.name}:missing".encode())
    return h.hexdigest()[:16]


def _run_adapter_antipattern_scan() -> list[str]:
    """Scan gateway test files for the plugin-adapter anti-pattern.

    Returns a list of violation strings (empty if clean).
    """
    violations: list[str] = []
    for path in _GATEWAY_DIR.rglob("test_*.py"):
        if path.name in {"_plugin_adapter_loader.py", "conftest.py"}:
            continue
        try:
            source = path.read_text(encoding="utf-8")
        except OSError:
            continue
        # Fast string pre-filter: skip files that can't possibly violate.
        # A violating file MUST contain both (a) an adapter/plugins/platforms
        # reference AND (b) either sys.path manipulation or a bare adapter import.
        if "adapter" not in source and "plugins/platforms" not in source:
            continue
        if not (
            "sys.path" in source
            or "import adapter" in source
            or "from adapter import" in source
        ):
            continue
        offenses = _scan_for_plugin_adapter_antipattern(source)
        if offenses:
            violations.append(
                f"  {path.relative_to(_GATEWAY_DIR.parent.parent)}:\n    "
                + "\n    ".join(offenses)
            )
    return violations


_ORIG_ARGV: list[str] | None = None


def _sanitize_pytest_randomly_argv(config) -> None:
    """Reduce ``sys.argv`` to just the program name (in place).

    Several gateway tests import ``hermes_cli.main`` inside a test body. That
    module runs ``_apply_profile_override()`` at import time, which scans the live
    ``sys.argv`` for a ``-p <profile>`` flag. Under pytest **any** ``-p <name>``
    plugin flag (``-p randomly``, ``-p no:cacheprovider``, …) is mis-read as a
    Hermes profile — ``-p randomly`` resolves to a nonexistent profile and the
    import ``sys.exit(1)``s, killing whichever test triggers the first
    ``hermes_cli.main`` import during the run. Because the collision is general to
    pytest's ``-p`` (not specific to pytest-randomly — review R6), we blanket-reduce
    argv to ``[argv0]`` rather than maintain an incomplete token allowlist. Gateway
    tests never read the process ``sys.argv`` (verified: zero ``sys.argv`` reads in
    ``tests/gateway/``), so this is side-effect-free for them. Captured ONCE and
    restored at session end (INV-6); re-entrancy-safe under xdist (review R5).
    """
    global _ORIG_ARGV
    # Capture-once: a 2nd pytest_configure (xdist controller+workers, or a re-run)
    # must NOT re-capture an already-reduced argv, or the restore would write garbage.
    if _ORIG_ARGV is not None:
        return
    _ORIG_ARGV = list(sys.argv)
    if sys.argv:
        sys.argv[:] = [sys.argv[0]]


def _restore_sanitized_argv() -> None:
    """Restore ``sys.argv`` to its pre-sanitize value (session teardown — INV-6)."""
    global _ORIG_ARGV
    if _ORIG_ARGV is not None:
        sys.argv[:] = _ORIG_ARGV
        _ORIG_ARGV = None


# Of the reader's probe 12 (/yolo, two gateways on one store): these drive the gateway before this release, or two at once,
# as processes of ``zz_w/zz_worker.py`` and ``zz_base/``, which are not in the repository. What they show was accepted:
# a gateway locks its home from before the load until it exits (``runtime_ownership``), and an older one reads no notes.
_PROBE_12_PROCESSES = ("test_case2_old_has_it_off", "test_interleaved_200_rounds", "test_rollback_reads_a_note")


def pytest_collection_modifyitems(items):
    if (Path(__file__).resolve().parents[2] / "zz_w" / "zz_worker.py").exists():
        return
    for item in items:
        if item.path.name == "test_zz_probe12.py" and item.originalname in _PROBE_12_PROCESSES:
            item.add_marker(pytest.mark.skip(reason="needs the older gateway's code in zz_base/ and zz_w/"))


def pytest_unconfigure(config):
    """Restore the argv we sanitized in ``pytest_configure`` (INV-6)."""
    _restore_sanitized_argv()


def pytest_configure(config):
    """Reject plugin-adapter tests that use the sys.path anti-pattern.

    Runs once per pytest session, before any test is collected. If any
    file under ``tests/gateway/`` matches the anti-pattern, we fail the
    whole session with a clear message — before a polluted ``sys.path``
    can cascade.

    **Performance**: in the per-file subprocess isolation model, every
    subprocess runs this hook — so the naive scan would run 257
    times, each costing ~1s of AST walking.  We avoid this with two
    strategies:

    1. **Tight string pre-filter**: a file can only violate if it contains
       *both* an adapter/plugins/platforms reference *and* a sys.path
       manipulation or bare ``import adapter``.  This drops ~95% of files
       from needing AST parsing.
    2. **File-locked cache**: the scan result is cached in
       ``.pytest-cache/gw-adapter-guard-<fingerprint>`` keyed on a
       fingerprint of the gateway test file mtimes/sizes.  Concurrent
       subprocesses acquire a lock; only the first performs the scan;
       the rest wait and read the cached result.
    """
    # --- Random-order argv-collision guard (runs on EVERY process incl. workers) ---
    # Several gateway tests import ``hermes_cli.main`` inside a test body. That
    # module runs ``_apply_profile_override()`` at import time (main.py:508), which
    # scans the live ``sys.argv`` for a ``-p <profile>`` flag. Under pytest-randomly
    # the argv carries ``-p randomly`` / ``--randomly-seed=N``; ``_apply_profile_override``
    # parses ``randomly`` as a Hermes profile, fails to resolve it, and calls
    # ``sys.exit(1)`` — killing whichever test triggers the first ``hermes_cli.main``
    # import during a ``-p randomly`` run (a seed-dependent victim, a constant cause).
    # Because the collision is GENERAL to pytest's ``-p <plugin>`` flag (not specific to
    # randomly), we BLANKET-reduce argv to ``[argv0]`` rather than maintain an incomplete
    # token allowlist; gateway tests never read the process argv. Restored at session end
    # (see _restore_sanitized_argv / pytest_unconfigure).
    _sanitize_pytest_randomly_argv(config)

    fp = _fingerprint_gateway_tests()
    cache_dir = Path.cwd() / ".pytest-cache"
    cache_file = cache_dir / f"gw-adapter-guard-{fp}"
    lock_file = cache_dir / f".gw-adapter-guard-{fp}.lock"

    cache_dir.mkdir(parents=True, exist_ok=True)

    # Evict stale cache entries from previous fingerprints (best-effort).
    # ``.tmp-gw-adapter-guard-*`` staging files (see
    # ``_write_guard_cache_atomic``) deliberately do NOT match these globs:
    # a sibling process evicting mid-publish must never unlink a temp file
    # between its write and its ``os.replace``.
    try:
        for old in cache_dir.glob("gw-adapter-guard-*"):
            if old.name != f"gw-adapter-guard-{fp}":
                old.unlink(missing_ok=True)
        for old in cache_dir.glob(".gw-adapter-guard-*.lock"):
            if old.name != f".gw-adapter-guard-{fp}.lock":
                old.unlink(missing_ok=True)
    except OSError:
        pass  # Non-critical; old files are harmless.

    # Use filelock to ensure only one process scans at a time.
    # Concurrent subprocesses all hit pytest_configure simultaneously;
    # without a lock they'd all find no cache and all run the scan.
    #
    # NOTE: filelock is NOT in CI's app and dev/test dependency closure,
    # so on CI the _NoLock fallback is
    # what actually runs. Correctness therefore cannot depend on the lock:
    # the cache write must be atomic and the read must tolerate a
    # not-yet-visible cache. Before the atomic-write fix, a reader could
    # observe a sibling's ``write_text`` mid-truncate, read "" and raise
    # ``UsageError("")`` — the empty ``ERROR:`` flake that hit
    # tests/gateway/relay/* files under the 96-way per-file runner.
    try:
        from filelock import FileLock
        lock = FileLock(str(lock_file), timeout=120)
    except ImportError:
        # Fallback: no locking (still correct, just slower under contention).

        class _NoLock:
            def __enter__(self):
                return self
            def __exit__(self, *a):
                pass
        lock = _NoLock()

    with lock:
        cached = _read_guard_cache(cache_file)
        if cached == "clean":
            return
        if cached is not None:
            raise pytest.UsageError(cached)

        # Slow path: this process is the first to acquire the lock.
        violations = _run_adapter_antipattern_scan()

        if violations:
            msg = (
                "Plugin-adapter-import anti-pattern detected in gateway tests:\n"
                + "\n".join(violations)
                + "\n\n"
                + _GUARD_HINT
            )
            _write_guard_cache_atomic(cache_file, msg)
            raise pytest.UsageError(msg)
        else:
            _write_guard_cache_atomic(cache_file, "clean")


def _read_guard_cache(cache_file: Path) -> str | None:
    """Read the guard cache, treating unreadable/empty content as a miss.

    Returns the cached text, or ``None`` when the cache should be treated as
    absent (missing file, concurrent delete, or empty content). An empty or
    vanished file is NEVER a violation — before this guard existed, a reader
    racing a sibling's non-atomic write raised ``UsageError("")``, failing a
    perfectly healthy test file with a blank ``ERROR:`` line.
    """
    try:
        cached = cache_file.read_text(encoding="utf-8")
    except (FileNotFoundError, OSError):
        return None
    if not cached.strip():
        return None
    return cached


def _write_guard_cache_atomic(cache_file: Path, content: str) -> None:
    """Publish the guard cache atomically (write-temp + ``os.replace``).

    ``Path.write_text`` opens with truncation, so concurrent readers can see
    an empty or partial file. ``os.replace`` makes the new content appear
    all-at-once under the final name — readers see either the old state
    (miss → they scan too, harmless) or the complete verdict, never a
    torn write. This must hold WITHOUT the filelock, which CI doesn't
    install.

    The staging name starts with ``.tmp-`` so it can never match the stale
    eviction globs (``gw-adapter-guard-*`` / ``.gw-adapter-guard-*.lock``);
    otherwise a sibling's eviction pass could unlink the temp between the
    write and the ``os.replace``.
    """
    tmp = cache_file.with_name(f".tmp-{cache_file.name}.{os.getpid()}")
    try:
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, cache_file)
    except OSError:
        # Best-effort cache: losing it costs a rescan, never correctness.
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Canonical session-authority fixtures shared by several test files.
#
# Imports stay inside the fixture bodies: this conftest must install the
# telegram/discord mocks above before any gateway module is imported.
# ---------------------------------------------------------------------------


@pytest.fixture
def owner(tmp_path):
    """A canonical ``SessionAuthority`` over a fresh profile ``state.db``."""
    from types import SimpleNamespace

    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from gateway.session_authority import SessionAuthority
    from persistence_assembly import open_persistence, profile_scope

    persistence = open_persistence(profile_scope(home=tmp_path))
    store = SessionStore(config=GatewayConfig(), sessions_dir=tmp_path / 'sessions')
    # production: the routing store and the authority share the profile's state.db
    store._db, store._persistence_beside = persistence, lambda pinned: pinned
    runner = SimpleNamespace(_draining=False, session_store=store)
    authority = SessionAuthority(runner, profile_id='default', instance_id='first',
                                 epoch=persistence.runtime.begin_epoch(instance_id='first'), persistence=persistence)
    runner.session_authority = authority
    yield authority
    persistence.close()


@pytest.fixture
def home_state_db():
    """The profile home has a ``state.db``, as the home of every running gateway: the API server serves no stored
    answer without one, since nothing could say whether the user deleted its chat."""
    from persistence_assembly import open_persistence, profile_scope
    from hermes_constants import get_hermes_home

    with open_persistence(profile_scope(home=get_hermes_home()), eager=True):
        yield


@pytest.fixture
def api_store(monkeypatch):
    """``api_store(db)``: a storage interface handle on the file of ``db`` (a storage interface handle or a store
    with a ``db_path``), which every API server session lookup in the test answers with (an adapter opens none beside
    a pinned ``_session_db``)."""
    from pathlib import Path

    from persistence_assembly import open_persistence, profile_scope

    handles = []

    def pin(db):
        home = db.scope.profile_dir if hasattr(db, "scope") else Path(db.db_path).parent
        handles.append(handle := open_persistence(profile_scope(home=home)))
        monkeypatch.setattr('gateway.platforms.api_server_store.adapter_persistence', lambda *_a, **_kw: handle)
        return handle
    yield pin
    for handle in handles:
        handle.close()


@pytest.fixture
def api(owner, tmp_path, monkeypatch):
    """The API server adapter bound to ``owner``'s runner and database."""
    from gateway.config import PlatformConfig
    from gateway.platforms.api_server import APIServerAdapter

    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    adapter = APIServerAdapter(PlatformConfig(enabled=True))
    adapter.gateway_runner = owner.runner
    adapter._session_db = owner.persistence
    owner.runner._adapter_for_source = lambda source: adapter
    yield adapter
    adapter._response_store.close()
    adapter._run_idempotency_store.close()


@pytest.fixture
def hosted_owner(tmp_path, monkeypatch):
    """A hosted-room source authority on its own loop thread: ``(authority, loop, principal, agent)``."""
    import threading
    from types import SimpleNamespace

    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from gateway.session_authority import initialize_session_authority
    from gateway.session_contract import SessionActor
    from gateway import run, session_policy
    from persistence_assembly import close_stores_under
    monkeypatch.setattr(run, '_load_gateway_config', lambda: {'model': {'default': 'fixture'}, 'platform_toolsets': {'cli': []}})
    monkeypatch.setattr(run, '_resolve_gateway_model', lambda cfg: 'fixture')
    # Parent-owned private restore hook, explicitly not an ordinary-daemon proof.
    original = session_policy.restore_policy
    def restore(data):
        from dataclasses import replace
        if data['source'] == 'bot_room':
            return replace(original({**data, 'source': 'gui', 'platform': 'desktop'}), source='bot_room', platform='bot_room')
        return original(data)
    monkeypatch.setattr(session_policy, 'restore_policy', restore)
    store = SessionStore(tmp_path / 'sessions', GatewayConfig())
    agent = SimpleNamespace(interrupted=False)
    agent.interrupt = lambda: setattr(agent, 'interrupted', True)
    runner = SimpleNamespace(session_store=store, _session_db=store.persistence, adapters={}, _draining=False,
                             _cached_agent_for=lambda route: agent)
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever)
    thread.start()
    authority = asyncio.run_coroutine_threadsafe(initialize_session_authority(runner, profile_id='owned', instance_id='first'), loop).result()
    monkeypatch.setattr(authority, '_schedule', lambda ref: None)
    principal = SessionActor('durable-room-owner', 'owned', frozenset({'session:create', 'session:read', 'session:submit', 'session:control', 'session:approve'}), 'room-worker')
    yield authority, loop, principal, agent
    loop.call_soon_threadsafe(loop.stop)
    thread.join()
    loop.close()
    close_stores_under(store.persistence.scope.profile_dir)
