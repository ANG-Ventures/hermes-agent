import sys, re, hashlib, json, socket
P, T = sys.argv[1:3]            # relay under test, tree that holds the shared test harness
sys.path[:0] = [P, T + "/tests"]
import claude_pool_relay as R
assert R.__file__.startswith(P), R.__file__
sys.path.insert(0, P)
import test_stream_after_commit as S
assert S.R is R
def raw(relay, extra):
    s = socket.create_connection(("127.0.0.1", relay.server_address[1]), timeout=60)
    s.sendall(b"POST /v1/messages HTTP/1.1\r\nHost: x\r\nConnection: close\r\nContent-Type: application/json\r\n" + extra + b"Content-Length: %d\r\n\r\n" % len(S.BODY) + S.BODY)
    b = b""
    while d := s.recv(65536): b += d
    return re.sub(rb"(?mi)^(date|x-pool-route-id): .*\r\n", b"", b)
TOOL = S.MSG_START + S._block_start("tool_use", "terminal") + S._ev("content_block_delta", {"index": 0, "delta": {"type": "input_json_delta", "partial_json": "{}"}}) + S._tail(stop="tool_use")
two = S.MSG_START + S._cb(0, {"type": "tool_use", "id": "a", "name": "terminal", "input": {}}) + S._stop(0) + S._cb(1, {"type": "tool_use", "id": "b", "name": "mcp__a", "input": {}}) + S._stop(1) + S._end("tool_use") + S.INBAND_TRUNCATED
cases = {"text": [S.GOOD], "tool": [TOOL], "thinking+tool": [S.MSG_START + S.THINK + S._tool(1, "terminal") + S._end("tool_use")], "empty then good": [S.EMPTY, S.GOOD], "late truncated then tool": [two, TOOL], "overloaded then good": [S.OVERLOADED, S.GOOD]}
out = {}
for name, bodies in cases.items():
    for tok, extra in (("v2", b"x-hermes-accepts: error-class-v2\r\n"), ("asks", b"x-hermes-accepts: error-class-v2, tool-start\r\n")):
        boxes = [S.Box(S._ok_script(b)) for b in bodies]
        relay, d, _ = S._relay(boxes, on=True)
        b = raw(relay, extra); relay.shutdown(); [x.stop() for x in boxes]
        out[name + "/" + tok] = (len(b), hashlib.sha256(b).hexdigest()[:16], [x.calls for x in boxes])
print(json.dumps(out))
