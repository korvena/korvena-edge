"""MCP for outside agents: tools mirror the device functions and every call goes through the safety layer.
python3 -m unittest discover -s tests
"""
import io
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from korvena_edge import mcp  # noqa: E402
from korvena_edge.adapters import make_adapter  # noqa: E402
from korvena_edge.agent import Runtime  # noqa: E402
from korvena_edge.device import Device  # noqa: E402
from korvena_edge.server import make_handler  # noqa: E402

SHOP = '''state = {"refunds": [], "open": True}
def get_status():
    return {"open": state["open"], "refunds": len(state["refunds"])}
def refund(order, amount):
    state["refunds"].append((order, amount))
    return "refunded"
def wipe():
    return "gone"
def pause_shop():
    state["open"] = False
    return "paused"
'''
SOFTWARE = {"name": "shop", "kind": "software", "model": "x", "objective": "Helps run a small web shop.",
            "status_function": "get_status", "emergency": {"function": "pause_shop"},
            "functions": [
                {"name": "get_status", "safety": "read", "description": "shop status"},
                {"name": "refund", "safety": "act", "description": "refund an order", "confirm_if": "args.amount > 200",
                 "parameters": {"type": "object", "required": ["order", "amount"], "properties": {
                     "order": {"type": "string"}, "amount": {"type": "number", "minimum": 0, "maximum": 1000}}},
                 "requires": [{"rule": "open", "message": "the shop is paused"}]},
                {"name": "wipe", "safety": "never", "description": "delete everything"},
                {"name": "pause_shop", "safety": "act", "description": "pause the shop"}]}

PRESS = '''state = {"down": False}
def get_status():
    return dict(state)
def press():
    state["down"] = True
    return "pressed"
def stop():
    state["down"] = False
    return "stopped"
'''
MACHINE = {"name": "press", "model": "x", "status_function": "get_status", "emergency": {"function": "stop"},
           "functions": [{"name": "get_status", "safety": "read", "description": "status"},
                         {"name": "press", "safety": "act", "description": "press down"},
                         {"name": "stop", "safety": "act", "description": "stop"}]}


def runtime(spec, code):
    d = tempfile.mkdtemp()
    with open(os.path.join(d, "handlers.py"), "w") as f:
        f.write(code)
    dev = Device(json.loads(json.dumps(spec)), d)
    return Runtime(dev, make_adapter(dev), None)


def rpc(m, method, params=None, mid=1, session=None):
    reply, _ = m.handle({"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}}, session)
    return reply


def call(m, name, args=None, session=None):
    return rpc(m, "tools/call", {"name": name, "arguments": args or {}}, session=session)


class SoftwareTest(unittest.TestCase):
    def setUp(self):
        self.rt = runtime(SOFTWARE, SHOP)
        self.m = mcp.Mcp(self.rt)
        reply, self.sid = self.m.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "clientInfo": {"name": "Claude Code"}, "capabilities": {}}})
        self.init = reply["result"]

    def test_initialize_and_tools(self):
        self.assertEqual(self.init["protocolVersion"], "2025-06-18")
        self.assertEqual(self.init["serverInfo"]["title"], "shop")
        self.assertIn("safety layer", self.init["instructions"])
        self.assertEqual(self.m.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}), (None, None))
        tools = {t["name"]: t for t in rpc(self.m, "tools/list")["result"]["tools"]}
        self.assertEqual(set(tools), {"get_status", "refund", "pause_shop", mcp.PENDING_TOOL})   # never: hidden
        self.assertTrue(tools["get_status"]["annotations"]["readOnlyHint"])
        self.assertTrue(tools["refund"]["annotations"]["destructiveHint"])
        self.assertIn("args.amount > 200", tools["refund"]["description"])
        self.assertEqual(tools["refund"]["inputSchema"]["required"], ["order", "amount"])
        # an old client gets the newest version we speak
        r, _ = self.m.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "1999-01-01"}})
        self.assertEqual(r["result"]["protocolVersion"], mcp.VERSIONS[0])

    def test_calls_go_through_the_safety_layer(self):
        r = call(self.m, "refund", {"order": "A1", "amount": 50}, self.sid)["result"]
        self.assertFalse(r["isError"])
        self.assertEqual(self.rt.recent[-1]["source"], "agent:Claude Code")
        # out of limits: refused, nothing runs
        r = call(self.m, "refund", {"order": "A2", "amount": 5000}, self.sid)["result"]
        self.assertTrue(r["isError"])
        self.assertEqual(len(self.rt.adapter.module.state["refunds"]), 1)
        # a big refund waits for a person; the agent can see it but not approve it
        r = call(self.m, "refund", {"order": "A3", "amount": 300}, self.sid)["result"]
        self.assertFalse(r["isError"])
        self.assertIn("waiting for an operator", r["content"][0]["text"])
        self.assertEqual(len(self.rt.adapter.module.state["refunds"]), 1)
        waiting = json.loads(call(self.m, mcp.PENDING_TOOL)["result"]["content"][0]["text"])
        self.assertEqual((waiting[0]["function"], waiting[0]["args"]["amount"]), ("refund", 300))
        self.assertEqual(rpc(self.m, "tools/call", {"name": "approve", "arguments": {"id": 1}})["error"]["code"], -32602)
        # the never function cannot be called either
        self.assertIn("unknown tool", rpc(self.m, "tools/call", {"name": "wipe"})["error"]["message"])
        # the emergency function always runs and clears what waits; rules then refuse the next refund
        r = call(self.m, "pause_shop", {}, self.sid)["result"]
        self.assertFalse(r["isError"])
        self.assertEqual(self.rt.pending, {})
        r = call(self.m, "refund", {"order": "A4", "amount": 10}, self.sid)["result"]
        self.assertTrue(r["isError"])
        self.assertIn("the shop is paused", r["content"][0]["text"])

    def test_bad_requests(self):
        self.assertEqual(rpc(self.m, "resources/list")["error"]["code"], -32601)
        self.assertEqual(self.m.handle({"id": 3, "method": "ping"})[0]["error"]["code"], -32600)
        self.assertEqual(rpc(self.m, "ping")["result"], {})
        self.assertEqual(rpc(self.m, "tools/call", {"name": "refund", "arguments": [1]})["error"]["code"], -32602)
        batch, _ = self.m.handle([{"jsonrpc": "2.0", "id": 1, "method": "ping"}, {"jsonrpc": "2.0", "method": "notifications/x"}])
        self.assertEqual(len(batch), 1)


class MachineTest(unittest.TestCase):
    def tearDown(self):
        os.environ.pop("KORVENA_MCP_ACTIONS", None)

    def test_machines_are_read_and_stop_only_unless_the_owner_allows_actions(self):
        rt = runtime(MACHINE, PRESS)
        m = mcp.Mcp(rt)
        names = {t["name"] for t in rpc(m, "tools/list")["result"]["tools"]}
        self.assertEqual(names, {"get_status", "stop", mcp.PENDING_TOOL})
        err = call(m, "press")["error"]
        self.assertIn("KORVENA_MCP_ACTIONS", err["message"])
        self.assertFalse(rt.adapter.module.state["down"])
        os.environ["KORVENA_MCP_ACTIONS"] = "1"
        self.assertFalse(call(m, "press")["result"]["isError"])
        self.assertTrue(rt.adapter.module.state["down"])
        self.assertFalse(call(m, "stop")["result"]["isError"])
        self.assertEqual(rt.recent[-1].get("kind"), "emergency")


class HttpTest(unittest.TestCase):
    def setUp(self):
        self.rt = runtime(SOFTWARE, SHOP)
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.rt, "s3cret"))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def post(self, body, token="s3cret", session=None):
        h = {"Content-Type": "application/json"}
        if token:
            h["Authorization"] = f"Bearer {token}"
        if session:
            h["Mcp-Session-Id"] = session
        req = urllib.request.Request(self.url + "/mcp", json.dumps(body).encode(), h)
        with urllib.request.urlopen(req, timeout=10) as r:
            raw = r.read()
            return r.status, r.headers.get("Mcp-Session-Id"), (json.loads(raw) if raw else None)

    def test_streamable_http(self):
        with self.assertRaises(urllib.error.HTTPError) as e:
            self.post({"jsonrpc": "2.0", "id": 1, "method": "ping"}, token=None)
        self.assertEqual(e.exception.code, 401)
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(self.url + "/mcp", timeout=10)
        self.assertEqual(e.exception.code, 405)
        status, sid, r = self.post({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                    "params": {"protocolVersion": "2025-03-26", "clientInfo": {"name": "cursor"}}})
        self.assertEqual((status, r["result"]["protocolVersion"]), (200, "2025-03-26"))
        self.assertTrue(sid)
        self.assertEqual(self.post({"jsonrpc": "2.0", "method": "notifications/initialized"}, session=sid)[0], 202)
        _, _, r = self.post({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                             "params": {"name": "refund", "arguments": {"order": "B1", "amount": 20}}}, session=sid)
        self.assertFalse(r["result"]["isError"])
        self.assertEqual(self.rt.recent[-1]["source"], "agent:cursor")

    def test_stdio_bridge(self):
        lines = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"clientInfo": {"name": "claude-ai"}}},
                 {"jsonrpc": "2.0", "method": "notifications/initialized"},
                 {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                 {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "refund", "arguments": {"order": "C1", "amount": 5}}}]
        out = io.StringIO()
        mcp.bridge(self.url, "s3cret", io.StringIO("\n".join(json.dumps(x) for x in lines) + "\nnot json\n"), out)
        replies = [json.loads(x) for x in out.getvalue().splitlines()]
        self.assertEqual([r.get("id") for r in replies], [1, 2, 3, None])
        self.assertIn("refund", {t["name"] for t in replies[1]["result"]["tools"]})
        self.assertEqual(self.rt.recent[-1]["source"], "agent:claude-ai")   # the session carried across lines
        self.assertEqual(replies[3]["error"]["code"], -32700)
        # wrong token and a stopped runtime come back as readable errors, never crash
        out = io.StringIO()
        mcp.bridge(self.url, "wrong", io.StringIO(json.dumps(lines[2]) + "\n"), out)
        self.assertIn("KORVENA_EDGE_TOKEN", json.loads(out.getvalue())["error"]["message"])
        out = io.StringIO()
        mcp.bridge("http://127.0.0.1:1", "", io.StringIO(json.dumps(lines[2]) + "\n"), out, timeout=2)
        self.assertIn("korvena_edge run", json.loads(out.getvalue())["error"]["message"])

    def test_config(self):
        cfg = mcp.client_config("http://127.0.0.1:8700", True)["mcpServers"]["korvena"]
        self.assertEqual(cfg["args"][-1], "http://127.0.0.1:8700")
        self.assertTrue(os.path.isdir(os.path.join(cfg["env"]["PYTHONPATH"], "korvena_edge")))
        self.assertEqual(cfg["env"]["KORVENA_EDGE_TOKEN"], "<the runtime's token>")
        self.assertEqual(mcp.client_config("u", "abc")["mcpServers"]["korvena"]["env"]["KORVENA_EDGE_TOKEN"], "abc")
        with tempfile.NamedTemporaryFile("w", suffix=".env", delete=False) as f:
            f.write("OTHER=1\nKORVENA_EDGE_TOKEN=tok123\n")
        self.addCleanup(os.remove, f.name)
        self.assertEqual(mcp.installed_token(f.name), "tok123")
        self.assertEqual(mcp.installed_token("/nonexistent/env"), "")


if __name__ == "__main__":
    unittest.main()
