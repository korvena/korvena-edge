"""On-device playground and API (stdlib only).

Every /api route needs the token (Authorization: Bearer ...) except
POST /api/stop: like a physical e-stop, anyone who can reach it may stop the
machine, never start it. Without a token the server only listens on
127.0.0.1.
"""
import hmac
import json
import re
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import licence
from .adapters import DeviceCallError

STATIC = os.path.join(os.path.dirname(__file__), "static")



def _simulated(rt):
    from .setup import _simulated as sim
    return sim(rt)

def make_handler(rt, token):
    from .mcp import Mcp, actions_allowed as mcp_actions, client_config as mcp_config
    mcp = Mcp(rt)

    class H(BaseHTTPRequestHandler):
        server_version = "korvena-edge"

        def log_message(self, *a):
            pass

        def _send(self, code, obj, ctype="application/json"):
            body = obj if isinstance(obj, bytes) else json.dumps(obj, default=str).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _same_site(self):
            # Browsers send Origin on cross-site requests. Refuse any that do not come from
            # this page, so another website open in the browser cannot drive the machine.
            host = self.headers.get("Host", "")
            origin = self.headers.get("Origin")
            if origin is not None and origin not in (f"http://{host}", f"https://{host}"):
                return False
            if not token:
                # Tokenless mode listens on 127.0.0.1 only. A Host other than a loopback
                # name means DNS rebinding: a website's own domain pointed at 127.0.0.1.
                name = host.rsplit(":", 1)[0] if not host.startswith("[") else host.split("]")[0] + "]"
                return name in ("127.0.0.1", "localhost", "[::1]")
            return True

        def _authed(self):
            if not self._same_site():
                return False
            if not token:
                return True
            got = self.headers.get("Authorization", "")
            return hmac.compare_digest(got.encode(), f"Bearer {token}".encode())

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n > 1 << 20:
                raise ValueError("request too large")
            raw = self.rfile.read(n) if n else b"{}"
            return json.loads(raw or b"{}")

        def do_GET(self):
            if self.path == "/mcp":  # no server-sent stream: replies come back on the POST
                self.send_response(405)
                self.send_header("Allow", "POST")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if self.path in ("/", "/index.html"):
                with open(os.path.join(STATIC, "index.html"), "rb") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            if self.path == "/health":
                return self._send(200, {"ok": True})
            if not self._authed():
                return self._send(401 if token else 403, {"error": "token required" if token else "this page only answers itself"})
            d = rt.device
            if self.path == "/api/info":
                return self._send(200, {
                    "name": d.name, "model": rt.llm.model, "emergency": bool(d.emergency_function),
                    "simulated": _simulated(rt),
                    "sim": hasattr(rt.adapter, "inject"),
                    "sim_readings": rt.adapter.sim_readings() if hasattr(rt.adapter, "sim_readings") else [],
                    "autonomy": rt.supervisor is not None,
                    "baseline": rt.baseline is not None,
                    "emergency_phrases": d.emergency_phrases,
                    "mcp": {"tools": len(mcp.tools()), "actions": mcp_actions(rt), "token": bool(token),
                            "config": mcp_config(f"http://127.0.0.1:{self.server.server_address[1]}", bool(token))},
                    "functions": [{"name": f.name, "safety": f.safety, "description": f.description,
                                   "parameters": f.parameters} for f in d.functions.values()]})
            if self.path == "/api/status":
                extra = {"licence": licence.summary(rt.licence),
                         "fleet": rt.fleet.status() if rt.fleet else {"device_id": None, "last_checkin": None,
                                                                      "last_error": None}}
                try:
                    return self._send(200, {"status": rt.status(), **extra})
                except Exception as e:  # noqa: BLE001
                    return self._send(502, {"error": str(e), **extra})
            if self.path == "/api/setup":
                from . import setup
                return self._send(200, setup.checklist(rt))
            if self.path == "/api/connect":
                from . import connect
                return self._send(200, {**connect.state(rt), "ports": connect.serial_ports()})
            if self.path == "/api/log":
                return self._send(200, {"log": list(rt.recent)[-100:]})
            if self.path == "/api/pending":
                return self._send(200, {"pending": list(rt.pending.values())})
            if self.path == "/api/memory":
                notes = rt.memory.list() if rt.memory else []
                return self._send(200, {"notes": [{**n, "shown_as": rt.memory.describe(n)} for n in notes]})
            if self.path == "/api/baseline":
                if not rt.baseline:
                    return self._send(404, {"error": "not learning: no status_function, or \"baseline\": false"})
                return self._send(200, rt.baseline.state())
            if self.path == "/api/trace":
                if not rt.trace:
                    return self._send(404, {"error": "no trace: this is a simulated machine, or \"trace\": false"})
                rows = rt.trace.read()
                return self._send(200, "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows).encode(),
                                  "application/x-ndjson")
            if self.path == "/api/autonomy":
                if not rt.supervisor:
                    return self._send(200, {"enabled": False, "goals": [], "triggers": [], "mission": None, "episodes": []})
                return self._send(200, rt.supervisor.state())
            if self.path == "/api/policy" and getattr(rt, "shield", None):
                return self._send(200, rt.shield.state())
            if self.path == "/api/sim":
                if not hasattr(rt.adapter, "inject"):
                    return self._send(404, {"error": "this device is not simulated"})
                s = rt.adapter.sim
                return self._send(200, {"t": round(s.t, 2), "state": s.state, "timeline": s.timeline[-200:],
                                        "faults": [{"name": k, "label": f["label"]} for k, f in s.faults.items()]})
            return self._send(404, {"error": "not found"})

        def _mcp(self):
            try:
                msg = self._body()
            except ValueError:
                return self._send(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "not valid JSON"}})
            reply, sid = mcp.handle(msg, self.headers.get("Mcp-Session-Id"))
            if reply is None:
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = json.dumps(reply, default=str).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if sid:
                self.send_header("Mcp-Session-Id", sid)
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if self.path == "/api/stop" and self._same_site():
                try:
                    out = rt.emergency(source=f"stop button {self.client_address[0]}")
                except Exception as e:  # noqa: BLE001  the person pressing STOP always gets an answer
                    out = {"ok": False, "message": f"Emergency stop FAILED: {e}. Use the physical stop."}
                try:
                    from . import setup
                    setup.mark_stop(rt)
                except Exception:  # noqa: BLE001
                    pass
                return self._send(200 if out.get("ok") else 500, out)
            if not self._authed():
                return self._send(401 if token else 403, {"error": "token required" if token else "this page only answers itself"})
            if self.path == "/mcp":
                return self._mcp()
            try:
                b = self._body()
            except ValueError as e:
                return self._send(400, {"error": str(e)})
            try:
                if self.path == "/api/setup/tests":
                    from . import setup
                    started = setup.start_tests(rt)
                    return self._send(202 if started else 409, {"started": started, **setup.checklist(rt)})
                if self.path.startswith("/api/connect/"):
                    from . import connect
                    what = self.path[len("/api/connect/"):]
                    if what == "scan":
                        started = connect.start_scan(rt, b)
                        return self._send(202 if started else 409, {"started": started, "scan": connect.scan_state(rt)})
                    if what == "try":
                        ad = connect.build(rt, b)
                        try:
                            return self._send(200, {"readings": connect.try_read(rt, ad), "problems": connect.problems(rt, ad)})
                        except (connect.DeviceCallError, OSError) as e:
                            return self._send(200, {"error": str(e)[:300], "problems": connect.problems(rt, ad)})
                    if what == "use":
                        return self._send(200, connect.use(rt, connect.build(rt, b)))
                    if what == "manual":
                        return self._send(200, connect.from_manual(rt, b.get("text") or ""))
                    if what == "disconnect":
                        return self._send(200, connect.disconnect(rt))
                if self.path == "/api/chat":
                    msg = str(b.get("message", "")).strip()
                    if not msg:
                        return self._send(400, {"error": "message is empty"})
                    return self._send(200, rt.handle(msg[:4000]))
                if self.path == "/api/call":
                    peer = re.sub(r"[^A-Za-z0-9 _.-]", "", self.headers.get("X-Korvena-Peer", ""))[:40]
                    text, outcome = rt.execute(str(b.get("name", "")), b.get("args") or {},
                                               source=f"peer:{peer}" if peer else "playground")
                    return self._send(200, {"result": text, "outcome": outcome, "pending": list(rt.pending.values())})
                if self.path == "/api/policy/step" and getattr(rt, "shield", None):
                    return self._send(200, rt.shield.step(b.get("args")))
                if self.path == "/api/policy/reset" and getattr(rt, "shield", None):
                    return self._send(200, rt.shield.reset())
                if self.path.startswith("/api/approve/"):
                    return self._send(200, rt.approve(self.path.rsplit("/", 1)[1]))
                if self.path.startswith("/api/reject/"):
                    return self._send(200, rt.reject(self.path.rsplit("/", 1)[1]))
                if self.path == "/api/autonomy" and rt.supervisor:
                    return self._send(200, rt.supervisor.set_enabled(bool(b.get("enabled")), by="playground"))
                if self.path == "/api/memory/delete" and rt.memory:
                    ok = rt.memory.remove(b.get("id", 0))
                    if ok:
                        rt._log(source="playground", kind="operator_note", name="deleted", message=f"note #{b.get('id')} deleted")
                    return self._send(200, {"ok": ok})
                if self.path == "/api/baseline/accept" and rt.baseline:
                    done = rt.baseline.accept(b.get("name") or None, b.get("context") or None)
                    for d in done:
                        rt._log(source="playground", kind="baseline_accept", name=d["name"],
                                message=f"marked as normal while {d['context']}: learning it again")
                    return self._send(200, {"ok": True, "accepted": done})
                if self.path == "/api/baseline/reset" and rt.baseline:
                    rt.baseline.reset()
                    rt._log(source="playground", kind="baseline_reset", message="learned normal readings cleared")
                    return self._send(200, {"ok": True})
                if self.path == "/api/goal" and rt.supervisor:
                    return self._send(200, rt.supervisor.start_goal(str(b.get("name", "")), by="playground"))
                if self.path == "/api/goal/stop" and rt.supervisor:
                    rt.supervisor.halt("stopped from the playground")
                    return self._send(200, {"ok": True})
                if self.path == "/api/sim/reading" and hasattr(rt.adapter, "sim_readings"):
                    field = str(b.get("field", ""))
                    if field not in rt.adapter.sim_readings():
                        return self._send(400, {"error": f"{field} is not a reading you can set here"})
                    try:
                        value = float(b.get("value"))
                    except (TypeError, ValueError):
                        return self._send(400, {"error": "the value must be a number"})
                    try:
                        rt.adapter.sim_set({field: value})
                    except DeviceCallError as e:
                        return self._send(400, {"error": str(e)})
                    return self._send(200, {"ok": True})
                if self.path == "/api/sim/fault" and hasattr(rt.adapter, "inject"):
                    return self._send(200, {"ok": True, "label": rt.adapter.inject(str(b.get("fault", "")))})
                if self.path == "/api/sim/reset" and hasattr(rt.adapter, "inject"):
                    rt.adapter.reset(b.get("init") or {})
                    if rt.supervisor:
                        rt.supervisor.halt("simulator reset")
                    return self._send(200, {"ok": True})
                if self.path == "/api/reset":
                    rt.reset_conversation()
                    return self._send(200, {"ok": True})
            except (ValueError, KeyError) as e:
                return self._send(400, {"error": str(e)})
            except OSError as e:  # model server unreachable and similar
                return self._send(502, {"error": f"model or device unreachable: {e}"})
            return self._send(404, {"error": "not found"})

    return H


def start_baseline(rt):
    """Learn this machine's normal readings while it runs (off with "baseline": false)."""
    cfg = rt.device.spec.get("baseline", True)
    if cfg is False or not rt.device.status_function:
        return
    from . import licence
    from .baseline import Baseline, Sampler
    sim = type(rt.adapter).__name__ in ("SimAdapter", "SimulatedAdapter")
    path = os.path.join(licence.state_dir(os.path.join(rt.device.base_dir, "device.json")),
                        "baseline-sim.json" if sim else "baseline.json")
    if not sim and rt.device.spec.get("trace", True) is not False:
        from .calibrate import Trace
        rt.trace = Trace(os.path.join(os.path.dirname(path), "trace.jsonl"))  # for fitting the simulator
    rt.baseline = Baseline(cfg, path)
    rt.baseline_sampler = Sampler(rt, rt.baseline)
    rt.baseline_sampler.start()
    print(f"korvena-edge: learning normal readings every {rt.baseline.interval_s:g} s ({path})", flush=True)


def local_url():
    """Where tools on the board itself (voice, MCP bridge, doctor) reach serve: plain HTTP on 127.0.0.1. With
    HTTPS on, that is a second, loopback-only listener on KORVENA_EDGE_LOCAL_PORT (default port + 1)."""
    port = int(os.environ.get("KORVENA_EDGE_PORT", "8700"))
    if tls_files():
        port = int(os.environ.get("KORVENA_EDGE_LOCAL_PORT") or port + 1)
    return f"http://127.0.0.1:{port}"


def tls_files():
    """(cert, key) when HTTPS is set up (KORVENA_EDGE_TLS_CERT / _KEY, made by install.sh with KORVENA_EDGE_TLS=1)."""
    cert, key = os.environ.get("KORVENA_EDGE_TLS_CERT"), os.environ.get("KORVENA_EDGE_TLS_KEY")
    return (cert, key) if cert and key else None


def listen(rt, host, port, token):
    """The playground's listener(s): HTTPS on host:port when set up (plus plain HTTP on 127.0.0.1 for the board's
    own tools), else plain HTTP. Returns (server, tls)."""
    handler = make_handler(rt, token)
    srv = ThreadingHTTPServer((host, port), handler)
    tls = tls_files()
    if tls:
        # The access token and the machine's controls cross the local network: encrypt them. The handshake runs in
        # each request's thread (do_handshake_on_connect=False), so a slow client cannot hold up the others.
        import ssl
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(*tls)
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True, do_handshake_on_connect=False)
        if host not in ("127.0.0.1", "localhost", "::1"):
            local = ThreadingHTTPServer(("127.0.0.1", int(local_url().rsplit(":", 1)[1])), handler)
            local.daemon_threads = True
            threading.Thread(target=local.serve_forever, daemon=True).start()
    rt.playground = {"host": host, "port": port, "https": bool(tls)}  # reported at check-in so the dashboard can link to it
    return srv, tls


def serve(rt, host, port, token):
    if not token and host not in ("127.0.0.1", "localhost", "::1"):
        raise SystemExit("Refusing to listen on the network without a token. Set KORVENA_EDGE_TOKEN or use --host 127.0.0.1.")
    srv, tls = listen(rt, host, port, token)

    def warm():
        try:
            rt.llm.warm(rt.device.system_prompt(), rt.device.tools())
            print("korvena-edge: model loaded and prompt cached", flush=True)
        except Exception as e:  # noqa: BLE001  the playground still works; chat waits for the model
            print(f"korvena-edge: model warm-up failed ({e}); is Ollama running?", flush=True)
    threading.Thread(target=warm, daemon=True).start()
    start_baseline(rt)
    from . import licence
    from .memory import Memory
    rt.memory = Memory(os.path.join(licence.state_dir(os.path.join(rt.device.base_dir, "device.json")), "memory.jsonl"))
    if rt.device.goals or rt.device.triggers:
        from .missions import Supervisor
        rt.supervisor = Supervisor(rt)
        rt.supervisor.start()
        print(f"korvena-edge: autonomy {'on' if rt.supervisor.enabled else 'off'} "
              f"({len(rt.device.goals)} goals, {len(rt.device.triggers)} triggers)", flush=True)
    if rt.device.spec.get("policy"):
        from .shield import Shield
        rt.shield = Shield(rt, rt.device.spec["policy"])
        rt.shield.start()
        print(f"korvena-edge: policy shield on {rt.shield.fn.name} (deadman {rt.shield.timeout:g} s)", flush=True)
    if hasattr(rt.adapter, "start_realtime"):
        rt.adapter.start_realtime()
    srv.daemon_threads = True
    print(f"korvena-edge: {rt.device.name} on {'https' if tls else 'http'}://{host}:{port} (model {rt.llm.model})", flush=True)
    srv.serve_forever()
