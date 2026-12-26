"""Rig half 1: the real claude_pool_relay in front of scripted seats that replay 50 measured turns. Prints two ports."""
import json, sys, threading, time
CP, DATA = sys.argv[1:3]
sys.path[:0] = [CP + "/tests", CP]
import claude_pool_relay as R
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from test_stream_after_commit import _seat, _send, _ev, MSG_START
from test_routing_index_events import dispatcher

rows = json.load(open(DATA))["rows"]
hits, lock = {}, threading.Lock()

def blk(i, b): return _ev("content_block_start", {"index": i, "content_block": b})
def dl(i, d): return _ev("content_block_delta", {"index": i, "delta": d})
def stop(i): return _ev("content_block_stop", {"index": i})
def end(kind, n): return _ev("message_delta", {"delta": {"stop_reason": kind}, "usage": {"output_tokens": n}}) + _ev("message_stop", {})
def tool(i, name): return blk(i, {"type": "tool_use", "id": "toolu_%d" % i, "name": name, "input": {}})

def turn(r):
    held, pre = r["heldA"] / 1000, max(0.0, r["gen"] - r["heldA"]) / 1000
    yield (r["pre"] + r["ttfb"]) / 1000, None
    yield 0, MSG_START
    i = 0
    if r["toolat"]:
        yield 0, blk(0, {"type": "thinking", "thinking": "", "signature": ""})
        for _ in range(10): yield pre / 10, dl(0, {"type": "thinking_delta", "thinking": "hm "})
        yield 0, dl(0, {"type": "signature_delta", "signature": "c2ln"}) + stop(0)
        i = 1
    else: yield pre, b""
    yield 0, tool(i, "terminal")
    arg = json.dumps({"command": "echo " + "x" * max(1, r["argch"] - 20)})
    for k in range(20): yield held / 20, dl(i, {"type": "input_json_delta", "partial_json": arg[len(arg) * k // 20: len(arg) * (k + 1) // 20]})
    yield 0, stop(i) + end("tool_use", r["out"])

def fault(nth):
    """A started call the relay throws away twice (in-band truncated name), then the reply that stands: another tool."""
    yield 0.3, None
    if nth < 2:
        yield 0, MSG_START + tool(0, "terminal")
        yield 1.0, dl(0, {"type": "input_json_delta", "partial_json": "{}"}) + stop(0)
        yield 0, tool(1, "mcp__a") + stop(1) + end("tool_use", 9) + b": x-relay-anomaly: truncated_tool_name\n\n"
    else:
        yield 0, MSG_START + tool(0, "read_file")
        yield 1.0, dl(0, {"type": "input_json_delta", "partial_json": json.dumps({"path": "/a.py"})}) + stop(0) + end("tool_use", 9)

class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *a): pass
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        key = body["messages"][-1]["content"]
        key = key if isinstance(key, str) else key[0]["text"]
        with lock: nth = hits[key] = hits.get(key, -1) + 1
        kind, n = key.split()[1:3]
        started = False
        for wait, data in (turn(rows[int(n)]) if kind == "turn" else fault(nth)):
            time.sleep(wait)
            if data is None: continue
            if not started:
                self.send_response(200); self.send_header("Content-Type", "text/event-stream")
                self.send_header("Transfer-Encoding", "chunked"); self.end_headers(); started = True
            if data: self.wfile.write(b"%x\r\n" % len(data) + data + b"\r\n"); self.wfile.flush()
        self.wfile.write(b"0\r\n\r\n"); self.wfile.flush(); self.close_connection = True

class Seat:
    def __init__(self):
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H); self.srv.daemon_threads = True
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
    @property
    def port(self): return self.srv.server_address[1]

ports = []
for on in (False, True):
    d = dispatcher([_seat(Seat(), "sub-vps-%d" % (i + 1), i + 1) for i in range(3)], _send, [])
    d.stream_after_commit_cfg = {"apr": True}
    d.tool_start_notice_cfg = {"apr": True} if on else None
    s = R.build_server("127.0.0.1", 0, d); threading.Thread(target=s.serve_forever, daemon=True).start()
    ports.append(s.server_address[1])
print(json.dumps(ports), flush=True)
sys.stdin.read()
