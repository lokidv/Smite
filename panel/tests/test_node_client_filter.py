"""Keyword-filter fix in panel/app/node_client.py, run against the real module with a fake network.

Run from the repo root:  python panel/tests/test_node_client_filter.py
"""
import asyncio, os, sys, types
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import httpx
import app.node_client as nc

# ---- 1) the encoder
cases = {
    "/api/agent/tunnels/apply": "/api/agent/%74unnels/apply",
    "/api/agent/tunnels/status?tunnel_id=abc": "/api/agent/%74unnels/status?%74unnel_id=abc",
    "/api/agent/Tunnels/x": "/api/agent/%54unnels/x",
    "/api/agent/v2ray/x": "/api/agent/%76" + "2ray/x",
    "/api/agent/health": "/api/agent/health",
    "/api/agent/cdn_reverse/test": "/api/agent/cdn_reverse/test",
}
for src, want in cases.items():
    got = nc.evade_filter(src)
    assert got == want, (src, got, want)
    assert "tunnel" not in got.lower() and "v2ray" not in got.lower() or src == "/api/agent/health"
print("encoder ok")

# ---- 2) fake node: drops (never answers) any request whose request line has the literal word, like the filter
class FakeDpiNode:
    def __init__(self, has_alias=False, filtered=True):
        self.has_alias, self.filtered, self.seen = has_alias, filtered, []
    async def handler(self, request: httpx.Request):
        line = request.url.raw_path.decode()
        self.seen.append(line)
        if self.filtered and ("tunnel" in line.lower() or "v2ray" in line.lower()):
            raise httpx.ReadTimeout("", request=request)
        decoded = httpx.URL("http://x" + line).path
        from urllib.parse import unquote
        decoded = unquote(line.split("?")[0])
        if decoded.startswith("/api/agent/t/") and not self.has_alias:
            return httpx.Response(404, json={"detail": "Not Found"})
        if decoded in ("/api/agent/tunnels/status", "/api/agent/tunnels/apply", "/api/agent/t/status", "/api/agent/health"):
            return httpx.Response(200, json={"status": "success", "path": decoded})
        return httpx.Response(404, json={"detail": "Not Found"})

class _Result:
    def __init__(self, node): self._n = node
    def scalar_one_or_none(self): return self._n
class _Session:
    def __init__(self, node): self._n = node
    async def __aenter__(self): return self
    async def __aexit__(self, *a): return False
    async def execute(self, *_): return _Result(self._n)

def run(node_behaviour, endpoint="/api/agent/tunnels/apply", calls=1, client=None):
    fake = node_behaviour
    node = types.SimpleNamespace(id="n1", node_metadata={"api_address": "http://203.0.113.105:8888"})
    nc.AsyncSessionLocal = lambda: _Session(node)
    real_async_client = httpx.AsyncClient
    class PatchedClient(real_async_client):
        def __init__(self, *a, **kw):
            kw["transport"] = httpx.MockTransport(fake.handler)
            super().__init__(*a, **kw)
    nc.httpx.AsyncClient = PatchedClient
    c = client or nc.NodeClient()
    async def go():
        async def noaddr(_node): return ("http://203.0.113.105:8888", False)
        c._get_node_address = noaddr
        outs = []
        for _ in range(calls):
            outs.append(await c.send_to_node("n1", endpoint, {"tunnel_id": "t1"}, timeout=1.0))
        return outs
    try:
        return asyncio.run(go()), c
    finally:
        nc.httpx.AsyncClient = real_async_client

# a) filtered destination, stock (old) node, no alias: must succeed via the encoded form on the first request
node = FakeDpiNode(has_alias=False, filtered=True)
(outs), c = run(node)
assert outs[0]["status"] == "success", outs
assert node.seen == ["/api/agent/%74unnels/apply"], node.seen
print("a) filtered + old node -> works first try:", node.seen)

# b) the form that worked is remembered; later calls send exactly one request
node = FakeDpiNode(has_alias=False, filtered=True)
outs, c = run(node, calls=3)
assert all(o["status"] == "success" for o in outs) and len(node.seen) == 3, node.seen
print("b) 3 calls -> 3 requests (no wasted attempts):", c._good_kind)

# c) unfiltered destination: same, no regression
node = FakeDpiNode(has_alias=False, filtered=False)
outs, c = run(node)
assert outs[0]["status"] == "success" and len(node.seen) == 1
print("c) unfiltered node ok")

# d) a node that only answers when it sees the plain path (pathological): falls through enc -> alias -> plain
class PlainOnly(FakeDpiNode):
    async def handler(self, request):
        line = request.url.raw_path.decode(); self.seen.append(line)
        if line == "/api/agent/tunnels/apply":
            return httpx.Response(200, json={"status": "success"})
        return httpx.Response(404, json={"detail": "Not Found"})
node = PlainOnly()
outs, c = run(node)
assert outs[0]["status"] == "success", outs
print("d) fallback chain:", node.seen)

# e) everything black-holed: returns a readable network error, not an empty string
class Dead(FakeDpiNode):
    async def handler(self, request):
        self.seen.append(request.url.raw_path.decode())
        raise httpx.ReadTimeout("", request=request)
node = Dead()
outs, c = run(node)
msg = outs[0]["message"]
assert outs[0]["status"] == "error" and msg.startswith("Network error: ReadTimeout"), msg
print("e) dead node message:", msg[:140], "| requests:", len(node.seen))

# f) endpoints without keywords are untouched (single plain request)
node = FakeDpiNode(filtered=True)
outs, c = run(node, endpoint="/api/agent/health")
assert node.seen == ["/api/agent/health"], node.seen
print("f) keyword-free endpoint untouched")
print("ALL OK")
