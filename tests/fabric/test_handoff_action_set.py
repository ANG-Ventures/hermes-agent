"""The hand-over's code and its checked model list the same things.

The hand-over of a chat between the gateway and the pool computers is checked by a TLA+ model (skill
``verify-session-placement``, in hermes-skills). Faults were missed where the code could do a thing the model had
no action for. ``handoff_surface.derive`` lists what the code can do, from the code; ``fixtures/
handoff_action_map.json`` maps each line to the model actions that cover it, or to the reason it needs none;
``fixtures/handoff_model_actions.txt`` is the model's own list of its actions (written there by the skill's
``actions.sh``, which fails when a model's ``Next`` and the list differ, and copied here).

So: a verb, op, frame or write of the placed file that the map does not name fails here, and so does a mapped
action that the model no longer has. Both are proved below with planted ones. This file reads the source on
purpose: what it holds together is two lists, the code's and the model's, and neither is behaviour a call could
show.

When this fails after a change to the hand-over: add the model action first (the skill's "Inputs and actions"),
run its ``check.sh``, copy its ``references/model-actions.txt`` here, then map the new line. A line the model
has no action for yet is mapped with a ``finding`` that says what is missing.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.fabric import handoff_surface as surface

FIXTURES = Path(__file__).parent / "fixtures"


def _map() -> dict[str, dict]:
    return json.loads((FIXTURES / "handoff_action_map.json").read_text(encoding="utf-8"))


def _model_actions() -> set[str]:
    return set((FIXTURES / "handoff_model_actions.txt").read_text(encoding="utf-8").split())


def problems(derived: list[str], mapped: dict[str, dict], actions: set[str]) -> list[str]:
    """Every way the three lists disagree, one line each; [] when they agree."""
    found = [f"the code can do this and the map does not name it: {entry}" for entry in derived if entry not in mapped]
    found += [f"the map names this and the code no longer does it: {entry}" for entry in mapped if entry not in derived]
    for entry, value in mapped.items():
        covered, reason = value.get("actions"), value.get("none")
        if bool(covered) == bool(reason) or set(value) - {"actions", "none", "finding"}:
            found.append(f"mapped to model actions or to a reason, one of the two: {entry}")
        if reason is not None and len(str(reason).split()) < 5:
            found.append(f"the reason it needs no action is not written out: {entry}")
        if "finding" in value and len(str(value["finding"]).split()) < 5:
            found.append(f"the finding is not written out: {entry}")
        found += [f"mapped to {action}, which the model does not have: {entry}"
                  for action in covered or () if action not in actions]
    return found


def test_everything_the_handover_code_can_do_is_mapped_to_the_model():
    assert problems(surface.derive(), _map(), _model_actions()) == []


def _planted(path: str, old: str, new: str) -> surface.Source:
    """The tree's hand-over code with *old* replaced by *new* in *path*."""
    text = surface.Source().text(path)
    assert text.count(old) == 1, f"{old!r} is in {path} {text.count(old)} times"
    return surface.Source(changed={path: text.replace(old, new)})


#: A verb, op, frame or write that nobody listed, planted in a copy of the code: where, what is replaced, by what,
#: and a word of the line the test must then name.
PLANTED = {
    "a /host verb": (surface.SLASH, '{"clear": _clear}', '{"clear": _clear, "evict": _clear}', "slash verb: evict"),
    "a /host flag": (surface.SLASH, 'if "--force" not in flags:', 'if "--now" in flags or "--force" not in flags:',
                     "slash flag: --now"),
    "an op the session process takes": (
        surface.HOST, '        elif message["op"] == "end":',
        '        elif message["op"] == "forget":\n            self.chats.pop(session_id, None)\n'
        '        elif message["op"] == "end":', "message['op'] == 'forget'"),
    "an op the gateway sends": (
        surface.STUB, '_send_quietly(process, {"op": "end", "session_id": session_id})',
        '_send_quietly(process, {"op": "forget", "session_id": session_id})', "to-session sends: forget"),
    "an ask of the session process": (
        surface.HOST, 'self.link.request("replaced", session_id=session_id)',
        'self.link.request("moved_on", session_id=session_id)', "from-session asks: moved_on"),
    "an ask the gateway answers": (
        surface.STUB, '        if op == "replaced":', '        if op == "moved_on":\n            return None\n'
        '        if op == "replaced":', "op == 'moved_on'"),
    "an op that is computed": (
        surface.STUB, 'stop = {"op": "stop", "turn": turn_id, "session_id": session_id}',
        'stop = {"op": platform, "turn": turn_id, "session_id": session_id}', "<not a constant: platform>"),
    "a call of the coordinator": (
        surface.LEASE, "self._post(PROGRESS_PATH,", 'self._post("/session/steal",', "lease call: /session/steal"),
    "a method of the lease client": (
        surface.LEASE, "    def ended(self, session_id: str) -> None:",
        "    def forget(self, session_id: str) -> None:\n        self._held.pop(session_id, None)\n\n"
        "    def ended(self, session_id: str) -> None:", "lease method: forget"),
    "an op the holder lets through unfenced": (
        surface.OWNERSHIP, 'READ_ONLY_OPS = frozenset({"get_chat_info"})',
        'READ_ONLY_OPS = frozenset({"get_chat_info", "pin_message"})', "holder READ_ONLY_OPS: pin_message"),
    "a branch of the holder's check": (
        surface.OWNERSHIP, "        if op == HOLD_OP:",
        '        if op == "typing":\n            return await self._send(link, frame)\n        if op == HOLD_OP:',
        "holder branch: op == 'typing'"),
    "a frame type the holder takes": (
        surface.OWNERSHIP, "inbound_failed=self._on_failed)", "inbound_failed=self._on_failed, handed_over=self._on_ack)",
        "holder takes frame type: handed_over"),
    "a write of the placed file": (
        surface.STUB, "        self._forced.pop(session_key, None)     # a force is for the handoff",
        "        note_placed(home, session_id, None)\n"
        "        self._forced.pop(session_key, None)     # a force is for the handoff",
        "SessionHosts.run -> note_placed(home, session_id, None)"),
    "a write of the placed file, passed as a value": (
        surface.STUB, "        return self._forced.pop(session_key, (None, None))[1]",
        "        threading.Thread(target=note_placed, args=(Path(), session_key, None)).start()\n"
        "        return self._forced.pop(session_key, (None, None))[1]", "SessionHosts.unforce -> threading.Thread(target=note_placed"),
    "a write of the placed file from another module": (
        "gateway/mirror.py", "        written = False\n",
        "        host_pin.note_unseen(get_hermes_home(), session_id, '')\n        written = False\n",
        "gateway/mirror.py:mirror_to_session -> host_pin.note_unseen("),
    "a new function that writes a file of the hand-over": (
        surface.HOST_PIN, "def _mirrored_file(home: Path, session_id: str) -> Path:",
        "def forget_placed(home: Path) -> None:\n    (home / PLACED_FILE).unlink(missing_ok=True)\n\n\n"
        "def _mirrored_file(home: Path, session_id: str) -> Path:", "placed primitive: gateway/host_pin.py:forget_placed"),
    "a second write inside a function that already writes a file": (
        surface.HOST_PIN, "    marker.touch()", "    marker.touch()\n    (home / PLACED_FILE).unlink(missing_ok=True)",
        "placed primitive: gateway/host_pin.py:note_mirrored -> (home / PLACED_FILE).unlink(missing_ok=True)"),
    "a second write inside the function that moves a file aside": (
        surface.STUB, "(home / name).replace(home / (name + DAMAGED))",
        "(home / name).replace(home / (name + DAMAGED))\n                    os.remove(home / SILENT_FILE)",
        "placed moves aside: fabric/session/stub.py:was_placed -> os.remove(home / SILENT_FILE)"),
    "a new function that opens a file of the hand-over to write": (
        surface.HOST_PIN, "def _mirrored_file(home: Path, session_id: str) -> Path:",
        "def blank_placed(home: Path) -> None:\n    (home / PLACED_FILE).open('w').close()\n\n\n"
        "def _mirrored_file(home: Path, session_id: str) -> Path:",
        "placed primitive: gateway/host_pin.py:blank_placed -> (home / PLACED_FILE).open('w')"),
    "a /host verb given to the table after it is written": (
        surface.SLASH, "class GatewayHostCommandMixin", '_VERBS["evict"] = _clear\n\n\nclass GatewayHostCommandMixin',
        "slash verb: evict"),
    "a write of the placed file from a module that imports the owner under another name": (
        "gateway/mirror.py", "        written = False\n",
        "        from gateway import host_pin as pins\n        pins.note_unseen(get_hermes_home(), session_id, '')\n"
        "        written = False\n", "gateway/mirror.py:mirror_to_session -> pins.note_unseen("),
    "a module that names the placed file": (
        "gateway/mirror.py", "logger = logging.getLogger(__name__)",
        'logger = logging.getLogger(__name__)\n_PLACED = "fabric-placed.json"', "names-file: gateway/mirror.py:<module>"),
}


@pytest.mark.parametrize("what", sorted(PLANTED))
def test_a_planted_thing_the_map_does_not_name_fails(what):
    path, old, new, line = PLANTED[what]
    found = problems(surface.derive(_planted(path, old, new)), _map(), _model_actions())
    unnamed = [problem for problem in found if problem.startswith("the code can do this and the map does not name it")]
    assert any(line in problem for problem in unnamed), (line, found)


def test_a_mapped_action_the_model_no_longer_has_fails():
    mapped, actions = _map(), _model_actions()
    gone = "placement:LateRefusal"
    assert any(gone in (value.get("actions") or ()) for value in mapped.values())
    found = problems(surface.derive(), mapped, actions - {gone})
    assert found and all(f"mapped to {gone}, which the model does not have" in problem for problem in found)
    # and a line mapped to an action nobody ever wrote
    entry = next(iter(mapped))
    found = problems(surface.derive(), {**mapped, entry: {"actions": ["placement:Evict"]}}, actions)
    assert found == [f"mapped to placement:Evict, which the model does not have: {entry}"]


def test_a_line_needs_actions_or_a_written_reason():
    mapped, actions = _map(), _model_actions()
    entry = next(iter(mapped))
    for value in ({}, {"none": "n/a"}, {"actions": [], "none": ""}, {"actions": ["placement:Tick"], "none": "it is a read only"}):
        assert problems(surface.derive(), {**mapped, entry: value}, actions), value
