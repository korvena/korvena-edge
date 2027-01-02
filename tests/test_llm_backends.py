"""Model backends: an OpenAI-compatible local server (llama.cpp, vLLM, NPU vendor servers) drives the
same runtime as Ollama, and doctor names the accelerators it finds."""
import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from korvena_edge import doctor  # noqa: E402
from korvena_edge.agent import Ollama, OpenAICompat, Runtime, make_llm  # noqa: E402
from korvena_edge.device import Device  # noqa: E402


class Lamp:
    def __init__(self):
        self.on, self.calls = False, []

    def call(self, name, args):
        self.calls.append(name)
        if name == "status":
            return {"on": self.on}
        self.on = name == "turn_on"
        return "ok"


SPEC = {"name": "lamp", "model": "local", "status_function": "status",
        "functions": [{"name": "status", "safety": "read", "description": "Is the lamp on"},
                      {"name": "turn_on", "safety": "act", "description": "Switch the lamp on"}]}


def fake_server(requests):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            self._send({"data": [{"id": "qwen3.5-2b-q4.gguf"}]})

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, self.headers.get("Authorization"), body))
            if any(m["role"] == "tool" for m in body["messages"]):
                msg = {"role": "assistant", "content": "The lamp is on now."}
            else:
                msg = {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "abc", "type": "function", "function": {"name": "turn_on", "arguments": "{}"}}]}
            self._send({"choices": [{"index": 0, "message": msg, "finish_reason": "stop"}]})

        def _send(self, obj):
            raw = json.dumps(obj).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


class Backends(unittest.TestCase):
    def test_make_llm(self):
        self.assertIsInstance(make_llm("http://127.0.0.1:11434", "m"), Ollama)
        self.assertIsInstance(make_llm("http://127.0.0.1:8080/v1", "m"), OpenAICompat)
        self.assertEqual(make_llm("http://127.0.0.1:8080", "m", api="openai").url, "http://127.0.0.1:8080/v1")
        with self.assertRaises(ValueError):
            make_llm("http://x", "m", api="cloud")

    def test_history_conversion(self):
        msgs = [{"role": "user", "content": "on please"},
                {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "turn_on", "arguments": {"a": 1}}},
                                                                     {"function": {"name": "status", "arguments": {}}}]},
                {"role": "tool", "tool_name": "turn_on", "content": "ok"},
                {"role": "tool", "tool_name": "status", "content": '{"on": true}'}]
        out = OpenAICompat.to_openai(msgs)
        ids = [c["id"] for c in out[1]["tool_calls"]]
        self.assertEqual([m.get("tool_call_id") for m in out[2:]], ids)
        self.assertEqual(out[1]["tool_calls"][0]["function"]["arguments"], '{"a": 1}')
        got = OpenAICompat.from_openai({"choices": [{"message": {"tool_calls": [
            {"id": "x", "function": {"name": "turn_on", "arguments": "not json"}}]}}]})
        # bad JSON is kept as _raw so the safety layer refuses it, never run with defaults
        self.assertEqual(got["message"]["tool_calls"][0]["function"]["arguments"], {"_raw": "not json"})

    def test_runtime_through_openai_server(self):
        reqs = []
        srv, url = fake_server(reqs)
        os.environ["KORVENA_LLM_KEY"] = "local-test"
        try:
            lamp = Lamp()
            rt = Runtime(Device(SPEC, HERE), lamp, make_llm(url + "/v1", "local"))
            out = rt.handle("Switch the lamp on")
        finally:
            os.environ.pop("KORVENA_LLM_KEY", None)
            srv.shutdown()
            srv.server_close()
        self.assertTrue(lamp.on)
        self.assertIn("on now", json.dumps(out))
        path, auth, first = reqs[0]
        self.assertEqual((path, auth), ("/v1/chat/completions", "Bearer local-test"))
        self.assertEqual({t["function"]["name"] for t in first["tools"]}, {"status", "turn_on"})
        second = reqs[1][2]["messages"]
        tool_msg = next(m for m in second if m["role"] == "tool")
        call_ids = [c["id"] for m in second if m.get("tool_calls") for c in m["tool_calls"]]
        self.assertIn(tool_msg["tool_call_id"], call_ids)

    def test_doctor_accelerators_and_server(self):
        rep = doctor.Report()
        found = doctor.check_accelerators(rep, exists=lambda p: p in ("/dev/hailo0", "/etc/nv_tegra_release"))
        self.assertEqual(found, ["Hailo NPU (Raspberry Pi AI HAT+ or M.2)", "NVIDIA Jetson GPU"])
        self.assertEqual(doctor.check_accelerators(doctor.Report(), exists=lambda p: False), [])
        reqs = []
        srv, url = fake_server(reqs)
        try:
            rep = doctor.Report()
            doctor.check_openai_model(rep, Device(SPEC, HERE), url, "local")
        finally:
            srv.shutdown()
            srv.server_close()
        levels = {i["area"]: i["level"] for i in rep.items}
        self.assertEqual(levels, {"model server": "WARN", "model": "OK"})


def garbling_ollama(requests, also_fail_retry=False, error="XML syntax error on line 3: element <function> closed by </parameter>"):
    """An Ollama that answers 500 when tools are declared (the model wrote a tool call it could not
    parse), and a JSON call as plain text when they are not."""
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(body)
            if body.get("tools") or also_fail_retry:
                raw = json.dumps({"error": error}).encode()
                self.send_response(500)
            else:
                done = any("Result:" in (m.get("content") or "") for m in body["messages"])
                text = "The lamp is on now." if done else '{"name": "turn_on", "arguments": {}}'
                raw = json.dumps({"message": {"role": "assistant", "content": text}}).encode()
                self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


class GarbledToolCalls(unittest.TestCase):
    def test_retry_reads_the_call_as_text_and_it_runs_through_the_checks(self):
        reqs = []
        srv = garbling_ollama(reqs)
        try:
            lamp = Lamp()
            rt = Runtime(Device(SPEC), lamp, Ollama(f"http://127.0.0.1:{srv.server_address[1]}", "qwen3.5:4b"))
            out = rt.handle("turn the lamp on")
        finally:
            srv.shutdown()
            srv.server_close()
        self.assertTrue(lamp.on)
        self.assertIn("turn_on", lamp.calls)
        self.assertEqual([c["name"] for c in out["calls"]], ["turn_on"])
        retry = reqs[1]
        self.assertNotIn("tools", retry)
        self.assertIn("turn_on()", retry["messages"][0]["content"])
        self.assertTrue(all(m["role"] != "tool" and "tool_calls" not in m for m in r["messages"])
                        for r in reqs if "tools" not in r)

    def test_second_failure_still_raises(self):
        reqs = []
        srv = garbling_ollama(reqs, also_fail_retry=True)
        try:
            llm = Ollama(f"http://127.0.0.1:{srv.server_address[1]}", "qwen3.5:4b")
            with self.assertRaises(Exception):
                llm.chat([{"role": "user", "content": "hi"}], [{"type": "function", "function": {"name": "turn_on"}}])
        finally:
            srv.shutdown()
            srv.server_close()
        self.assertEqual(len(reqs), 2)

    def test_out_of_memory_is_not_retried(self):
        reqs = []
        srv = garbling_ollama(reqs, error="model requires more system memory (5.1 GiB) than is available")
        try:
            llm = Ollama(f"http://127.0.0.1:{srv.server_address[1]}", "qwen3.5:4b")
            with self.assertRaises(Exception):
                llm.chat([{"role": "user", "content": "hi"}], [{"type": "function", "function": {"name": "turn_on"}}])
        finally:
            srv.shutdown()
            srv.server_close()
        self.assertEqual(len(reqs), 1)


if __name__ == "__main__":
    unittest.main()
