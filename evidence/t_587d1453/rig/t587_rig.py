"""Rig half 2: real AIAgent call + the gateway's real progress loop; when does the chat first show a tool line, and what did it ever show?"""
import asyncio, json, os, subprocess, sys, tempfile, time
from contextlib import suppress
B = sys.argv[1]
os.environ["HERMES_HOME"] = tempfile.mkdtemp(prefix="t587home")
sys.path[:0] = [B + "/hermes-agent"]
import anthropic
from run_agent import AIAgent
from agent.fork_ext.relay_headers import merge_pool_capability_headers
from tests.gateway.test_early_tool_line import _Screen, _turn

rows = json.load(open(B + "/evidence_rig50.json"))["rows"]

class Screen(_Screen):
    def __init__(self): super().__init__(); self.t = []
    def _shot(self): super()._shot(); self.t.append(time.monotonic())

def make(port):
    url = "http://127.0.0.1:%d" % port
    a = AIAgent(api_key="k", base_url=url, model="claude-opus-4-1-20250805", quiet_mode=True, skip_context_files=True, skip_memory=True)
    a.provider, a.api_mode, a.valid_tool_names = "claude-alr", "anthropic_messages", {"terminal", "read_file"}
    a._create_request_anthropic_client = lambda *x, **k: anthropic.Anthropic(api_key="k", base_url=url, max_retries=0)
    return a

async def one(agent, key, on):
    screen = Screen(); runner, early = _turn(screen, on=on)
    agent.early_tool_callback, agent._early_tool_shown = early, False
    loop = asyncio.create_task(runner.send_progress_messages())
    kw = merge_pool_capability_headers(agent, {"model": "claude-opus-4-1-20250805", "max_tokens": 9000,
                                               "messages": [{"role": "user", "content": "rig " + key}]})
    t0 = time.monotonic()
    out = await asyncio.to_thread(agent._interruptible_streaming_api_call, kw)
    t_reply = time.monotonic() - t0
    await asyncio.sleep(0.118)   # reply to tool start in the live log, median of the same 50 turns
    calls = [b for b in out.content if b.type == "tool_use"]
    for b in calls: runner.progress_callback("tool.started", b.name, str(next(iter(b.input.values())))[:40], dict(b.input))
    await asyncio.sleep(2.5)
    live = dict(screen.now)
    loop.cancel()
    with suppress(asyncio.CancelledError): await loop
    return dict(key=key, first=screen.t[0] - t0, reply=t_reply, tools=[(b.name, dict(b.input)) for b in calls], shots=screen.history, live=live, final=screen.now)

async def main(ports):
    res = {}
    for on in (False, True):
        keys = asyncio.Queue(); [keys.put_nowait("turn %d %s" % (i, on)) for i in range(len(rows))]; [keys.put_nowait("fault %d %s" % (i, on)) for i in range(10)]
        got = res[on] = {}
        agents = [make(ports[on]) for _ in range(10)]
        async def work(a):
            while not keys.empty():
                k = keys.get_nowait(); got[" ".join(k.split()[:2])] = await one(a, k, on)
        await asyncio.gather(*map(work, agents))
    return res

p = subprocess.Popen([os.path.expanduser("~/.hermes-worker/test-venv/bin/python"), B + "/rig/t587_rig_relay.py", B + "/claude-pool", B + "/evidence_rig50.json"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
try: res = asyncio.run(main(json.loads(p.stdout.readline())))
finally: p.stdin.close(); p.wait(10)
json.dump({str(k): v for k, v in res.items()}, open(B + "/rig/result.json", "w"))
q = lambda v, f: sorted(v)[min(len(v) - 1, int(f * len(v)))]
off, on = res[False], res[True]; T = [k for k in off if k.startswith("turn")]; F = [k for k in off if k.startswith("fault")]
for name, v in (("first line, off", [off[k]["first"] for k in T]), ("first line, on", [on[k]["first"] for k in T]),
                ("gain per turn", [off[k]["first"] - on[k]["first"] for k in T]), ("reply complete, off", [off[k]["reply"] for k in T]),
                ("reply complete, on", [on[k]["reply"] for k in T])):
    print("%-20s n=%d p50=%.2f p90=%.2f min=%.2f max=%.2f s" % (name, len(v), q(v, .5), q(v, .9), min(v), max(v)))
print("same parsed tool calls off/on:", sum(off[k]["tools"] == on[k]["tools"] for k in off), "of", len(off))
print("same final chat off/on:", sum(off[k]["final"] and list(off[k]["final"].values()) == list(on[k]["final"].values()) for k in off), "of", len(off))
print("full line on screen 2.5 s after the reply, turn still running (on):", sum("..." not in "".join(on[k]["live"].values()).split("echo")[0] and "echo" in "".join(on[k]["live"].values()) for k in T), "of", len(T))
print("never two lines at once (on):", sum(all(len(s.splitlines()) <= 1 for s in on[k]["shots"]) for k in on), "of", len(on))
print("fault turns: final chat names only the call that ran (on):", sum("terminal" not in "".join(on[k]["final"].values()) and "a.py" in "".join(on[k]["final"].values()) for k in F), "of", len(F))
print("fault turn frames:", on[F[0]]["shots"]); print("a turn's frames:", [s[:60] for s in on[T[0]]["shots"]])
