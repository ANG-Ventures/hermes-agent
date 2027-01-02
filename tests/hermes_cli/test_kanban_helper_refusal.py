"""A card-event helper on a pool host ends on a safety refusal (t_c8e96ae5) and, with a chain, waits for an overloaded
provider once (t_e3667fc9): the pool host's own code from ``run`` to its answer, in a process of its own, with two model
lanes on this computer. After a refusal its owner moves the job, never its list."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from hermes_cli import kanban_loop_attach as attach

pytestmark = pytest.mark.platforms("posix")
REPO = Path(__file__).resolve().parents[2]

_POOL_SIDE = """
import json, sys
from pathlib import Path
sys.path.insert(0, @REPO@)      # the pinned test environment has no installed hermes_cli
from hermes_cli import kanban_helper_remote as remote, kanban_loop_remote as loop
from agent import turn_recovery_autorecover as ladder
ladder.ladder_wait_seconds = lambda *_a: 0.0        # the cycles are counted here, not waited for
loop.send_transcript_home = lambda *_a, **_kw: None
home, out = map(Path, sys.argv[1:])

class Link:
    closed = False
    def watch(self):
        pass
    def request(self, op, **msg):
        if op == "answer":
            out.write_text(json.dumps(msg))
        return {"text": "THE CARD", "as_of": 1} if op == "card" else None

remote.run(Link(), {"env": {}, "secret_names": [], "helper": {"grant": "G", "session": "S",
    "goal": "GOAL", "model": "first-model", "provider": "first", "seconds": 600}}, home)
"""


@pytest.fixture
def lanes():
    """Two lanes on one port, by path: ``answers[lane]`` is ``(HTTP status, finish reason)``; ``asked`` who was called."""
    asked, answers = [], {"first": (200, "stop"), "second": (200, "stop")}

    class Model(BaseHTTPRequestHandler):
        def log_message(self, *_a):
            pass

        def do_GET(self):
            self._send(200, "application/json", b'{"data": []}')

        def _send(self, status, kind, body):
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            lane = self.path.split("/")[1]
            asked.append(lane)
            status, finish = answers[lane]
            if status != 200:
                self._send(status, "application/json", json.dumps({"error": {"message": finish}}).encode())
                return
            text = "" if finish == "content_filter" else f"read by {lane}"
            if finish == "tool_calls":      # one call of the terminal, then the answer
                answers[lane] = (200, "stop")
            head = {"id": "c", "created": 1, "model": request["model"]}
            usage = {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}
            said = {"role": "assistant", "content": text}
            if finish == "tool_calls":
                said["tool_calls"] = [{"index": 0, "id": "t1", "type": "function", "function": {
                    "name": "terminal", "arguments": json.dumps({"command": "true"})}}]
            if not request.get("stream"):
                self._send(200, "application/json", json.dumps({**head, "object": "chat.completion", "usage": usage, "choices": [
                    {"index": 0, "message": said, "finish_reason": finish}]}).encode())
                return
            chunks = [{**head, "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": d, "finish_reason": f}]}
                      for d, f in ((said, None), ({}, finish))]
            self._send(200, "text/event-stream",
                       "".join(f"data: {json.dumps(c)}\n\n" for c in chunks).encode() + b"data: [DONE]\n\n")
    server = ThreadingHTTPServer(("127.0.0.1", 0), Model)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1], asked, answers
    server.shutdown()
    server.server_close()


def _helper(port, tmp_path, chain=("second",), keep=(), **config):
    """The answer of one helper whose route is ``first`` and whose list is ``chain``."""
    home, out = tmp_path / "run" / "profiles" / "p", tmp_path / "answer.json"
    home.mkdir(parents=True)
    (home / "config.yaml").write_text(json.dumps({
        "model": {"provider": "first", "default": "first-model"},
        "providers": {n: {"base_url": f"http://127.0.0.1:{port}/{n}/v1", "api_key": "k", "model": f"{n}-model",
                          "models": {f"{n}-model": {"context_length": 200000}}} for n in ("first", "second")},
        "fallback_providers": [{"provider": n, "model": f"{n}-model"} for n in chain], **config}), encoding="utf-8")
    script = tmp_path / "pool_side.py"
    script.write_text(_POOL_SIDE.replace("@REPO@", repr(str(REPO))), encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k in keep or not k.startswith(("HERMES_KANBAN_", "KANBAN_"))}
    env.update(HERMES_HOME=str(home), HOME=str(tmp_path), HERMES_ONLY_MODEL_ENDPOINT=f"127.0.0.1:{port}",
               HERMES_MODEL_TEST_RIG="1")
    ran = subprocess.run([sys.executable, str(script), str(home), str(out)], env=env, cwd=tmp_path, capture_output=True,
                         text=True, timeout=240)
    assert out.exists(), ran.stderr[-3000:]
    return json.loads(out.read_text(encoding="utf-8"))


@pytest.mark.parametrize("first, ends", [
    ((200, "content_filter"), True),
    ((400, "Content Exists Risk"), True),
    ((401, "bad key"), False),          # the list is still there for everything else
])
def test_a_refused_helper_asks_no_other_lane(lanes, tmp_path, first, ends):
    port, asked, answers = lanes
    answers["first"] = first
    said = _helper(port, tmp_path)
    assert ("second" in asked) is not ends, (asked, said)
    assert "first" in asked
    assert (said["final"] == "") is ends and ("read by second" in said["final"]) is not ends, said
    assert bool(said["error"]) is ends


@pytest.mark.parametrize("chain, second, calls", [
    (["second"], 200, ["first", "second"]),                 # the list comes before any recovery cycle
    (["second"], 503, ["first", "second", "second"]),       # no lane left: one cycle, as a gateway helper with a chain
    ([], 200, ["first"] * 6),                               # no chain: the configured five
])
def test_a_helper_with_a_chain_makes_one_recovery_cycle(lanes, tmp_path, chain, second, calls):
    """Five cycles held a helper about 300 s of its 600 when every lane of its chain was overloaded."""
    port, asked, answers = lanes
    answers.update(first=(503, "Overloaded"), second=(second, "stop" if second == 200 else "Overloaded"))
    said = _helper(port, tmp_path, chain, agent={"api_max_retries": 1})
    assert asked == calls, said
    assert bool(said["error"]) is (calls[-1] == "first" or second != 200), said


def test_a_turn_writes_down_what_it_waits_on(lanes, tmp_path, monkeypatch):
    """Through the real turn: each model call and tool call is a line before it begins, for a run that is ended there."""
    port, _asked, answers = lanes
    answers["first"] = (200, "tool_calls")
    run = tmp_path / "loops" / "f"
    run.mkdir(parents=True)
    monkeypatch.setenv(attach.FENCE_ENV, str(run))
    said = _helper(port, tmp_path, keep=(attach.FENCE_ENV,))
    lines = [json.loads(line) for line in (run / "did").read_text(encoding="utf-8").splitlines()]
    waits = [[what for what, _since in line["waits"]] for line in lines]
    assert waits == [["the start of its turn"], ["model custom/first-model"], [], ["tool terminal"], [],
                     ["model custom/first-model"], []]
    done = attach.did(run)["did"]
    assert (done["model_calls"], done["tool_calls"]) == (said["model_calls"], said["tool_calls"]) == (2, 1)
    assert done["waited_on"] == "nothing, after model custom/first-model"


def test_a_model_call_that_failed_is_counted_and_not_waited_on(lanes, tmp_path, monkeypatch):
    """A run ended in the pause after a 503 said ``model_calls=0`` and that it waited on the model (c0704944baa1)."""
    port, asked, answers = lanes
    answers["first"] = (503, "Overloaded: PROVIDER TEXT")
    run = tmp_path / "loops" / "f"
    run.mkdir(parents=True)
    monkeypatch.setenv(attach.FENCE_ENV, str(run))
    said = _helper(port, tmp_path, keep=(attach.FENCE_ENV,), agent={"api_max_retries": 2})
    assert asked == ["first", "first", "second"]
    wrote = (run / "did").read_text(encoding="utf-8")
    lines = [json.loads(line) for line in wrote.splitlines()]
    failed = "its next step after model custom/first-model failed"
    assert [(line["model_calls"], [what for what, _since in line["waits"]]) for line in lines] == [
        (0, ["the start of its turn"]), (0, ["model custom/first-model"]), (1, [failed]), (1, ["model custom/first-model"]),
        (2, [failed]), (2, ["model second/second-model"]), (3, [])]
    assert (said["model_calls"], said["routes"]) == (3, ["custom/first-model", "second/second-model"])
    first, second = ((line["waits"][0][1] for line in lines[n:n + 2]) for n in (1, 3))
    tries = sum((later - began) / 1e9 for began, later in (first, second))
    assert tries - 0.1 <= lines[4]["model_s"] <= tries + 0.1         # without the pause between them
    assert "PROVIDER TEXT" not in wrote
