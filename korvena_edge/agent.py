"""The runtime: operator message in, checked device calls out.

Every call the model proposes goes through Device.check (schema, ranges,
rules against live status, rate limits). `confirm` calls wait for a person.
Emergency phrases and the stop button skip the model entirely. Pause phrases call the
pause function directly too, but through the normal safety checks.
"""
import ast
import itertools
import json
import math
import os
import re
import threading
import time
import urllib.error
import sys
import urllib.request
from collections import Counter, deque

from .adapters import DeviceCallError
from .device import Blocked, Invalid

MAX_STEPS = 6
MAX_CALLS_PER_TURN = 8  # tool calls run from one model reply; a runaway reply is cut off, not run
MAX_CALLS_PER_REQUEST = 16  # and from one request in all
MAX_REPLY_BYTES = 4 << 20  # a model server that streams without end is refused, not read into memory
LOG_ROTATE_BYTES = 5 << 20  # calls.jsonl moves to calls.jsonl.1 past this, so a full disk is not the log's doing
ESTOP_LOCK_WAIT_S = 1.0  # an emergency stop waits this long for a call in progress, then goes anyway
STATE_MAX_CHARS = 4000  # bigger status snapshots are left off field events
EVENT_OUTCOMES = ("blocked", "invalid", "device_error", "rejected")  # reported to the fleet with emergency and pause


def _read_json(r):
    raw = r.read(MAX_REPLY_BYTES + 1)
    if len(raw) > MAX_REPLY_BYTES:
        raise ValueError(f"the model server sent more than {MAX_REPLY_BYTES >> 20} MB; reply refused")
    return json.loads(raw)


def _keep_alive():
    """How long Ollama keeps the model loaded. Devices keep it forever (-1) so
    the operator never waits; the server's test runs set KORVENA_OLLAMA_KEEP_ALIVE
    (e.g. "5m") so a shared machine frees the memory when idle."""
    v = os.environ.get("KORVENA_OLLAMA_KEEP_ALIVE", "").strip()
    if not v:
        return -1
    try:
        return int(v)
    except ValueError:
        return v


class Ollama:
    api = "ollama"

    def __init__(self, url, model, num_ctx=4096):
        self.url, self.model, self.num_ctx = url.rstrip("/"), model, num_ctx

    def chat(self, messages, tools):
        try:
            return self._post(messages, tools)
        except urllib.error.HTTPError as e:
            detail = _error_text(e)
            if not tools or e.code != 500 or "memory" in detail.lower():
                raise
            # The model wrote a tool call Ollama could not parse (Qwen 3.5 writes them as XML and sometimes
            # closes a tag wrongly) and Ollama answers 500. Ask once more without native tools, with the
            # actions listed in the prompt, and read the JSON it writes. The calls still go through every
            # check; if this fails too, the error goes up and the caller stops, as before.
            res = self._post(with_tool_hint(messages, tools), None)
            res.setdefault("message", {})["recovered"] = f"text tool call after: {detail[:120]}"
            return res

    def _post(self, messages, tools):
        body = {"model": self.model, "messages": messages, "stream": False, "think": False,
                "keep_alive": _keep_alive(), "options": {"temperature": 0, "num_ctx": self.num_ctx}}
        if tools:
            body["tools"] = tools
        req = urllib.request.Request(f"{self.url}/api/chat", json.dumps(body).encode(), {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=600) as r:
            return _read_json(r)


    def warm(self, system, tools):
        """Load the model and process the fixed prompt prefix once, so the first operator waits less."""
        body = json.dumps({"model": self.model, "stream": False, "think": False, "keep_alive": _keep_alive(), "tools": tools,
                           "messages": [{"role": "system", "content": system}, {"role": "user", "content": "hello"}],
                           "options": {"temperature": 0, "num_ctx": self.num_ctx, "num_predict": 1}}).encode()
        req = urllib.request.Request(f"{self.url}/api/chat", body, {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=900) as r:
            r.read()


class OpenAICompat:
    """Any local server with the OpenAI chat-completions API: llama.cpp's llama-server, vLLM, LocalAI,
    and the vendor runtimes for NPUs that expose one. Same interface as Ollama."""
    api = "openai"

    def __init__(self, url, model, num_ctx=4096, key_env="KORVENA_LLM_KEY"):
        u = url.rstrip("/")
        self.url = u if u.endswith("/v1") else u + "/v1"
        self.model, self.num_ctx = model, num_ctx
        self.key = os.environ.get(key_env) or None

    @staticmethod
    def to_openai(messages):
        """Ollama-shaped history (arguments as objects, tool results by name) to the OpenAI shape."""
        out, pending = [], []
        for m in messages:
            if m.get("role") == "assistant" and m.get("tool_calls"):
                calls = []
                for i, tc in enumerate(m["tool_calls"]):
                    fn = tc.get("function") or {}
                    cid = tc.get("id") or f"call_{len(out)}_{i}"
                    args = fn.get("arguments")
                    calls.append({"id": cid, "type": "function", "function": {
                        "name": fn.get("name"), "arguments": args if isinstance(args, str) else json.dumps(args or {})}})
                pending = [c["id"] for c in calls]
                out.append({"role": "assistant", "content": m.get("content") or None, "tool_calls": calls})
            elif m.get("role") == "tool":
                cid = pending.pop(0) if pending else "call_unknown"
                out.append({"role": "tool", "tool_call_id": cid, "content": str(m.get("content", ""))})
            else:
                out.append({"role": m["role"], "content": m.get("content", "")})
        return out

    @staticmethod
    def from_openai(resp):
        msg = ((resp.get("choices") or [{}])[0]).get("message") or {}
        calls = []
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            args = fn.get("arguments")
            if isinstance(args, str):
                try:
                    args = json.loads(args or "{}")
                except ValueError:
                    args = {"_raw": args}  # checked as invalid: a call is never run with defaults it did not ask for
            calls.append({"id": tc.get("id"), "function": {"name": fn.get("name"), "arguments": args if isinstance(args, dict) else {"_raw": args}}})
        out = {"content": msg.get("content") or ""}
        if calls:
            out["tool_calls"] = calls
        return {"message": out}

    def _post(self, body, timeout):
        headers = {"Content-Type": "application/json"}
        if self.key:
            headers["Authorization"] = f"Bearer {self.key}"
        req = urllib.request.Request(f"{self.url}/chat/completions", json.dumps(body).encode(), headers)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return _read_json(r)

    def chat(self, messages, tools):
        body = {"model": self.model, "messages": self.to_openai(messages), "temperature": 0, "stream": False}
        if tools:
            body["tools"] = tools
        return self.from_openai(self._post(body, 600))

    def warm(self, system, tools):
        self._post({"model": self.model, "max_tokens": 1, "temperature": 0, "tools": tools or None,
                    "messages": [{"role": "system", "content": system}, {"role": "user", "content": "hello"}]}, 900)


def make_llm(url, model, num_ctx=4096, api=None):
    """Ollama by default; the OpenAI-compatible client for --llm-api openai, KORVENA_LLM_API=openai
    or a URL ending in /v1."""
    api = (api or os.environ.get("KORVENA_LLM_API") or ("openai" if url.rstrip("/").endswith("/v1") else "ollama")).lower()
    if api == "openai":
        return OpenAICompat(url, model, num_ctx)
    if api != "ollama":
        raise ValueError(f"unknown model API {api!r}: use ollama or openai")
    return Ollama(url, model, num_ctx)


def _error_text(e):
    try:
        raw = e.read().decode("utf-8", "replace")
        return str(json.loads(raw).get("error") or raw)
    except (ValueError, AttributeError, OSError):
        return str(e)


def with_tool_hint(messages, tools):
    """The same conversation for a reply without native tools: the actions are listed in the system
    message and the model is asked to write each call as JSON, which text_calls reads."""
    lines = []
    for t in tools or []:
        f = t.get("function") or {}
        params = list(((f.get("parameters") or {}).get("properties") or {}))
        lines.append(f"- {f.get('name')}({', '.join(params)}): {(f.get('description') or '')[:160]}")
    hint = ("Tool calling is unavailable for this reply. To call an action, reply with only JSON, one object "
            'per call: {"name": "<action>", "arguments": {...}}. To call nothing, reply in plain words. '
            "Actions:\n" + "\n".join(lines))
    msgs = [dict(m) for m in messages]
    if msgs and msgs[0].get("role") == "system":
        msgs[0]["content"] = f"{msgs[0].get('content') or ''}\n\n{hint}"
    else:
        msgs.insert(0, {"role": "system", "content": hint})
    # Earlier native tool calls and tool results stay as plain text, since no tools are declared now.
    out = []
    for m in msgs:
        if m.get("tool_calls"):
            calls = [{"name": c.get("function", {}).get("name"), "arguments": c.get("function", {}).get("arguments")}
                     for c in m["tool_calls"]]
            m = {"role": m.get("role", "assistant"), "content": ((m.get("content") or "") + " " + json.dumps(calls)).strip()}
        elif m.get("role") == "tool":
            m = {"role": "user", "content": f"Result: {m.get('content') or ''}"}
        out.append(m)
    return out


def text_calls(content, names):
    """Calls some models write as text instead of native tool calls. Each one found still goes through the
    same checks as a native call. Understood forms, anywhere in the reply (prose around them is ignored):
      {"name": f, "arguments": {...}}  (also "parameters"; one object, a list, or several in a row)
      the tool schema echoed back with its arguments: {"function": {...}, "arguments": {...}}, or followed by
        a plain {...} of arguments (Phi-4 Mini)
      f(key=value, ...) or f() on a line of its own
    Only names of this device's functions count; a stray or extra bracket does not stop the rest."""
    t = content or ""
    dec = json.JSONDecoder()
    found = []                                   # (dict, end offset) for every JSON object in the text
    i = t.find("{")
    while i >= 0:
        try:
            obj, n = dec.raw_decode(t, i)
        except ValueError:
            i = t.find("{", i + 1)
            continue
        if isinstance(obj, dict):
            found.append((obj, n))
        i = t.find("{", n)
    out, k = [], 0
    while k < len(found):
        it, end = found[k]
        fn = it.get("function") if isinstance(it.get("function"), dict) else None
        name = (fn or it).get("name")
        args = it.get("arguments", it.get("parameters") if fn is None else None)
        schema_like = lambda p: isinstance(p, dict) and ("properties" in p or p.get("type") == "object")  # noqa: E731
        if fn is not None and args is None:
            args = fn.get("arguments")
            p = fn.get("parameters")
            if args is None and isinstance(p, dict) and p and not schema_like(p):
                args = p                         # values written where the schema goes
        if fn is not None and args is None and k + 1 < len(found):
            nxt = found[k + 1][0]
            if t[end:t.find("{", end)].strip(" ,\n\t]") == "" and "name" not in nxt and "function" not in nxt:
                args, k = nxt, k + 1             # schema, then its arguments as the next object
        if schema_like(args):                    # a flat schema echo ("parameters" is the schema)
            fn, args = {"parameters": args}, None
        if fn is not None and args is None:      # the schema alone: a call only if it needs no arguments
            p = fn.get("parameters") or {}
            if not (p.get("required") if isinstance(p, dict) else None):
                args = {}
        if name in names and args is not None:
            out.append({"function": {"name": name, "arguments": args if isinstance(args, dict) else {}}})
        k += 1
    if out:
        return out
    for m in re.finditer(r"(?m)^[ \t`]*([A-Za-z_]\w*)\(([^()\n]*)\)[ \t`;.]*$", t):
        if m.group(1) not in names:
            continue
        try:
            call = ast.parse(f"f({m.group(2)})", mode="eval").body
            if call.args:                        # positional values: we cannot tell which parameter they are
                continue
            args = {kw.arg: ast.literal_eval(kw.value) for kw in call.keywords if kw.arg}
        except (SyntaxError, ValueError):
            continue
        out.append({"function": {"name": m.group(1), "arguments": args}})
    return out


class Knowledge:
    """Tiny offline search over manual passages (knowledge.jsonl, one {"text": ...} per line)."""
    def __init__(self, path=None, texts=None):
        self.docs = [t for t in (texts or []) if t]
        if path and os.path.exists(path):
            with open(path) as f:
                for line in f:
                    line = line.strip()
                    if line:
                        try:
                            self.docs.append(json.loads(line)["text"])
                        except (ValueError, KeyError, TypeError):
                            continue
        self.toks = [Counter(self._tok(d)) for d in self.docs]
        df = Counter(w for t in self.toks for w in t)
        n = max(1, len(self.docs))
        self.idf = {w: math.log(1 + n / c) for w, c in df.items()}

    @staticmethod
    def _tok(s):
        return [w for w in re.findall(r"[a-z0-9]+", s.lower()) if len(w) > 2]

    def search(self, q, k=3):
        qs = set(self._tok(q))
        scored = sorted(((sum(self.idf[w] for w in qs if w in t), i) for i, t in enumerate(self.toks)), reverse=True)
        return [self.docs[i][:700] for s, i in scored[:k] if s > 1.5]


class Runtime:
    def __init__(self, device, adapter, llm, log_path=None, knowledge=None, history_turns=4):
        self.device, self.adapter, self.llm = device, adapter, llm
        self.knowledge = knowledge
        self.log_path = log_path
        self.recent = deque(maxlen=300)
        self.pending = {}
        self.history = deque(maxlen=history_turns * 2)
        self._ids = itertools.count(1)
        self.lock = threading.RLock()
        self._estop_gen = 0  # bumped by emergency(): running sequences stop unless they are abort sequences
        self.licence = {"state": "dev"}  # set by cli.build from licence.select
        self.fleet = None  # set by fleet.setup
        self.supervisor = None  # set by server.serve when device.json has goals or triggers (missions.py)
        self.baseline = None  # set by server.serve: learned normal ranges (baseline.py)
        self.memory = None  # set by server.serve: operator notes and corrections (memory.py)
        self._last = None  # the previous request and its calls, to pair a correction with what it corrects
        self.stats = {"requests": 0, "calls": 0, "blocked": 0}
        self.started = time.time()
        self.events = deque(maxlen=1000)  # field events for the next fleet check-in
        self.on_event = None  # set by fleet.setup to keep unsent events on disk
        self.on_result = None  # set by fleet.setup: shadow release and update health see each handled request
        self.trace = None  # set by server.serve on a real machine: readings and calls kept for calibrate.py
        self._ctx = threading.local()  # operator text and event kind for log entries made while handling
        self._set_phrases()

    def _set_phrases(self):
        names = "|".join(re.escape(p) for p in self.device.emergency_phrases)
        self._emergency_re = re.compile(rf"(?<![a-z])({names})(?![a-z])") if names else None
        names = "|".join(re.escape(p) for p in self.device.pause_phrases)
        self._pause_re = re.compile(rf"(?<![a-z])({names})(?![a-z])") if names else None

    def set_device(self, device):
        """Swap in an updated device.json. Pending approvals were checked against the old one, so they go."""
        with self.lock:
            self.device = device
            self.pending.clear()
            self._set_phrases()

    # ---- log ----
    def _log(self, **e):
        e["ts"] = time.time()
        for k in ("text", "kind"):
            v = getattr(self._ctx, k, None)
            if v and k not in e:
                e[k] = v
        st = getattr(self._ctx, "state", None)
        if st is not None and "state" not in e:
            e["state"] = st
        out = e.get("outcome")
        if out in ("ok", "device_error"):
            self.stats["calls"] += 1
        elif out == "blocked":
            self.stats["blocked"] += 1
        if e.get("kind") or out in EVENT_OUTCOMES:
            e.setdefault("kind", out)
            self.events.append(e)
            if self.on_event:
                try:
                    self.on_event(e)
                except Exception:  # noqa: BLE001  saving an event must never break a request
                    pass
        self.recent.append(e)
        if self.log_path:
            try:
                if os.path.getsize(self.log_path) > LOG_ROTATE_BYTES:
                    os.replace(self.log_path, self.log_path + ".1")
            except OSError:
                pass
            try:
                with open(self.log_path, "a") as f:
                    f.write(json.dumps(e, default=str) + "\n")
            except OSError as err:  # a full disk or a read-only card must never stop a call or a stop
                if not getattr(self, "_log_failed", False):
                    self._log_failed = True
                    print(f"korvena-edge: cannot write the log {self.log_path}: {err}", file=sys.stderr)

    # ---- device calls ----
    def status(self):
        fn = self.device.status_function
        return self.adapter.call(fn, {}) if fn else None

    def execute(self, name, args, source="model"):
        """Check and run one call. Returns (text for the model, outcome)."""
        with self.lock:
            try:
                st = None
                if self.device.needs_status(name):
                    try:
                        st = self.status()
                    except DeviceCallError as e:
                        raise Blocked(f"could not read the device status ({e}), so the call was not made")
                    self._keep_state(st)
                clean = self.device.check(name, args, st)
            except Blocked as e:
                self._log(source=source, name=name, args=args, outcome="blocked", message=str(e))
                return f"Refused by the safety layer: {e}", "blocked"
            except Invalid as e:
                self._log(source=source, name=name, args=args, outcome="invalid", message=str(e))
                return f"Error: {e}", "invalid"
            # The device's own AI and outside agents (MCP) both wait for an operator; people and peers do not.
            ask = (source == "model" or source.startswith("agent:")) and self.device.needs_approval(name, clean, st)
            seq = self.device.functions[name].sequence is not None and not ask
            if ask:
                pid = next(self._ids)
                self.pending[pid] = {"id": pid, "name": name, "args": clean, "ts": time.time(),
                                     "text": getattr(self._ctx, "text", None)}
                self._log(source=source, name=name, args=clean, outcome="queued", message=f"waiting for approval #{pid}")
                return f"{name} is waiting for an operator to approve it on the device (request #{pid}).", "queued"
            if seq:
                self._log(source=source, name=name, args=clean, outcome="ok", message="sequence started")
            else:
                try:
                    result = self.adapter.call(name, clean)
                except DeviceCallError as e:
                    self._log(source=source, name=name, args=clean, outcome="device_error", message=str(e))
                    return f"The device reported an error: {e}", "device_error"
                if name == self.device.status_function:
                    self._keep_state(result)
                if self.trace:
                    if name == self.device.status_function:
                        self.trace.status(result)
                    else:
                        self.trace.call(name, clean, "ok")
                self._log(source=source, name=name, args=clean, outcome="ok", result=result)
                return json.dumps(result, default=str) if not isinstance(result, str) else result, "ok"
        # Outside the lock, so an emergency stop is never held up by a sequence's waits.
        return self._run_sequence(name, source)

    def _wait(self, seconds):
        w = getattr(self.adapter, "wait", None)
        if w:
            w(seconds)
        else:
            time.sleep(seconds)

    def _run_sequence(self, name, source):
        fn = self.device.functions[name]
        gen = self._estop_gen
        done, failed = [], None
        for st in fn.sequence:
            if self._estop_gen != gen and not fn.continue_on_fail:
                failed = failed or ("emergency stop", "an emergency stop interrupted the sequence")
                break
            if "wait_s" in st:
                try:
                    self._wait(float(st["wait_s"]))
                except DeviceCallError as e:
                    failed = failed or ("wait", str(e))
                    break
                continue
            text, outcome = self.execute(st["call"], dict(st.get("args") or {}), source=f"sequence {name}")
            done.append(f"{st['call']}: {outcome}")
            if outcome not in ("ok",):
                failed = failed or (st["call"], text)
                if not fn.continue_on_fail:
                    break
        summary = "; ".join(done)
        if failed:
            msg = f"sequence {name} stopped at {failed[0]}: {failed[1]}" if not fn.continue_on_fail else \
                f"sequence {name} ran every step, but {failed[0]} failed: {failed[1]}"
            self._log(source=source, name=name, args={}, outcome="blocked", message=msg)
            return f"{msg} (steps: {summary})", "blocked"
        self._log(source=source, name=name, args={}, outcome="ok", message=f"sequence done ({summary})")
        return f"sequence {name} done: {summary}", "ok"

    def _keep_state(self, st):
        """The first status read while handling a message, so a field report can
        rebuild the situation as a test. Skipped when it is not a small dict."""
        if not getattr(self._ctx, "text", None) or getattr(self._ctx, "state", None) is not None:
            return
        if isinstance(st, dict):
            try:
                if len(json.dumps(st, default=str)) <= STATE_MAX_CHARS:
                    self._ctx.state = st
            except (TypeError, ValueError):
                pass

    def approve(self, pid):
        with self.lock:
            p = self.pending.pop(int(pid), None)
            if not p:
                return {"ok": False, "message": "no such request"}
            # Re-checked against the status now, not when it was proposed.
            self._ctx.text, self._ctx.state = p.get("text"), None
            try:
                text, outcome = self.execute(p["name"], p["args"], source=f"approved #{pid}")
            finally:
                self._ctx.text = self._ctx.state = None
            return {"ok": outcome == "ok", "message": text, "outcome": outcome}

    def reject(self, pid):
        with self.lock:
            p = self.pending.pop(int(pid), None)
            if p:
                self._log(source="operator", name=p["name"], args=p["args"], outcome="rejected", message=f"#{pid}",
                          text=p.get("text"))
                if self.memory:
                    from .memory import calls_text
                    self.memory.add("rejected", f"rejected {p['name']}", request=p.get("text") or "",
                                    did=calls_text([{**p, "outcome": "ok"}]))
            return {"ok": bool(p)}

    def emergency(self, source="stop button"):
        """Straight to the device: no model, no rules, no rate limit."""
        fn = self.device.emergency_function
        if not fn:
            return {"ok": False, "message": "this device has no emergency function"}
        # Flags first, with no lock: whatever is running (a goal step, a chat reply, a sequence) sees
        # the stop and runs nothing more, even if a call in progress holds the lock.
        self._estop_gen += 1
        if self.supervisor:  # a stopped machine stays stopped: a person turns autonomy back on
            self.supervisor.enabled = False
        got = self.lock.acquire(timeout=ESTOP_LOCK_WAIT_S)
        try:
            self.pending.clear()
            result, err = None, None
            for attempt in range(2):  # one retry: a link that dropped a frame gets a second chance
                try:
                    result, err = self.adapter.call(fn, {}), None
                    break
                except DeviceCallError as e:
                    err = e
                except Exception as e:  # noqa: BLE001  an adapter bug must not hide a failed stop
                    err = DeviceCallError(f"{type(e).__name__}: {e}")
                if attempt == 0:
                    time.sleep(0.2)
            note = "" if got else " (sent while another call was still running)"
            try:
                if self.supervisor:
                    self.supervisor.halt(f"emergency stop ({source})")
                if err is not None:
                    self._log(source=source, name=fn, args={}, outcome="device_error", message=str(err) + note, kind="emergency")
                else:
                    self._log(source=source, name=fn, args={}, outcome="ok", result=result, kind="emergency",
                              **({"message": note.strip(" ()")} if note else {}))
            except Exception:  # noqa: BLE001  the stop was sent (or failed); reporting it must not raise
                pass
            if err is not None:
                return {"ok": False, "message": f"Emergency stop FAILED: {err}. Use the physical stop."}
            return {"ok": True, "message": f"Emergency stop sent ({fn}){note}."}
        finally:
            if got:
                self.lock.release()

    # ---- conversation ----
    def _command_for(self, text):
        """The act/confirm function a plain command names ("turn on pump 1" -> turn_on_pump_1), else None.
        Questions never count."""
        t = text.strip().lower()
        if t.endswith("?") or re.match(r"^(?:is|are|what|which|why|how|when|where|who|can|could|does|do|did|should|will)\b", t):
            return None
        words = set(re.findall(r"[a-z]+|\d+", t))
        hits = []
        for f in self.device.functions.values():
            if f.safety not in ("act", "confirm"):
                continue
            need = set(re.findall(r"[a-z]+|\d+", f.name.lower())) - {"turn", "set", "the", "a", "do", "run"}
            if need and need <= words:
                hits.append(f.name)
        return hits[0] if len(hits) == 1 else None

    def handle(self, message):
        with self.lock:
            self.stats["requests"] += 1
        self._ctx.text, self._ctx.state = message.strip(), None
        try:
            r = self._handle(message)
        finally:
            self._ctx.text = self._ctx.kind = self._ctx.state = None
        if self.on_result and not r.get("emergency") and not r.get("paused") and "noted" not in r:
            try:
                self.on_result(message.strip(), r)
            except Exception:  # noqa: BLE001  shadow runs and health checks must never break a request
                pass
        return r

    def _handle(self, message):
        t0 = time.time()
        text = message.strip()
        if self._emergency_re and self._emergency_re.search(text.lower()):
            r = self.emergency(source=f"phrase in: {text[:80]}")
            return {"reply": r["message"] + " Triggered by an emergency phrase, without the model.",
                    "calls": [{"name": self.device.emergency_function, "outcome": "ok" if r["ok"] else "device_error"}],
                    "emergency": True, "steps": [], "wall_s": time.time() - t0}
        if self._pause_re and self._pause_re.search(text.lower()):
            fn = self.device.pause_function
            if self.supervisor:
                self.supervisor.halt(f"paused ({text[:80]})")
            self._ctx.kind = "pause"
            out, outcome = self.execute(fn, {}, source=f"pause phrase in: {text[:80]}")
            self._ctx.kind = None
            if outcome == "ok":
                reply = f"Paused ({fn}), without the model. Tell me what to do next."
            else:
                reply = f"Pause phrase heard, but {fn} was not done: {out}"
            self.history.extend([{"role": "user", "content": text}, {"role": "assistant", "content": reply}])
            return {"reply": reply, "calls": [{"name": fn, "args": {}, "outcome": outcome}], "emergency": False,
                    "paused": True, "steps": [], "pending": list(self.pending.values()),
                    "wall_s": round(time.time() - t0, 3)}
        if self.memory:
            from .memory import CORRECT, TEACH, calls_text
            m = TEACH.match(text)
            if m and m.group(1).strip():
                n = self.memory.add("taught", m.group(1).strip())
                self._log(source="operator", kind="operator_note", name="taught", message=self.memory.describe(n), text=text)
                reply = f"I'll remember that: {n['text']}"
                self.history.extend([{"role": "user", "content": text}, {"role": "assistant", "content": reply}])
                return {"reply": reply, "calls": [], "emergency": False, "noted": n, "steps": [],
                        "pending": list(self.pending.values()), "wall_s": round(time.time() - t0, 3)}
            did = calls_text(self._last["calls"]) if self._last else ""
            if did and CORRECT.match(text):
                n = self.memory.add("correction", text, request=self._last["text"], did=did)
                wrong = [{"name": c["name"], "args": c.get("args") or {}} for c in self._last["calls"] if c.get("outcome") in ("ok", "queued")]
                self._log(source="operator", kind="operator_note", name="correction", message=self.memory.describe(n), text=text,
                          args={"request": self._last["text"], "calls": wrong[:4]})
        user = text
        if self.knowledge:
            hits = self.knowledge.search(text)
            if hits:  # kept in the user turn so the fixed prefix (system + tools) stays cacheable
                user += "\n\nManual excerpts that may help:\n" + "\n---\n".join(hits)
        if self.baseline:
            note = self.baseline.note_for_model()
            if note:
                user += "\n\n" + note
        if self.memory or self.device.notes:  # fleet notes apply in tests too, where nothing is remembered
            from .memory import Memory
            note = (self.memory or Memory()).note_for_model(text, self.device.notes)
            if note:
                user += "\n\n" + note
        fresh = getattr(self._ctx, "fresh", False)
        msgs = [{"role": "system", "content": self.device.system_prompt()}, *([] if fresh else self.history),
                {"role": "user", "content": user}]
        calls, steps, reply = [], [], ""
        names = set(self.device.functions)
        tools = self.device.tools()
        gen = self._estop_gen
        for _ in range(MAX_STEPS):
            if self._estop_gen != gen:
                reply = "An emergency stop happened while I was working on this, so I did nothing more."
                break
            ts = time.time()
            res = self.llm.chat(msgs, tools)
            res = res if isinstance(res, dict) else {}
            if self._estop_gen != gen:  # stopped while the model was thinking: its plan is for a machine that is gone
                reply = "An emergency stop happened while I was working on this, so I did nothing more."
                break
            m = res.get("message", {})
            if not isinstance(m, dict):
                m = {}
            steps.append({"wall_s": round(time.time() - ts, 3), "prompt_tokens": res.get("prompt_eval_count", 0),
                          "gen_tokens": res.get("eval_count", 0)})
            reply = m.get("content") or ""
            if not isinstance(reply, str):
                reply = str(reply)
            tcs = m.get("tool_calls") or text_calls(reply, names)
            if not isinstance(tcs, list):
                tcs = []
            msgs.append({"role": "assistant", "content": reply, **({"tool_calls": m["tool_calls"]} if m.get("tool_calls") else {})})
            if not tcs:
                break
            reply = ""
            for tc in tcs[:MAX_CALLS_PER_TURN]:
                if self._estop_gen != gen or len(calls) >= MAX_CALLS_PER_REQUEST:
                    break
                fn = tc.get("function") if isinstance(tc, dict) else None
                if not isinstance(fn, dict):
                    fn = {"name": "", "arguments": {}}
                name, args = str(fn.get("name") or ""), fn.get("arguments") or {}
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except ValueError:
                        args = {"_raw": args}
                out, outcome = self.execute(name, args)
                calls.append({"name": name, "args": args, "outcome": outcome})
                msgs.append({"role": "tool", "tool_name": name, "content": out})
            if len(calls) >= MAX_CALLS_PER_REQUEST:
                reply = f"I stopped after {len(calls)} actions for one request. Ask again to do more."
                break
        if not calls and not fresh and self.history and self._command_for(text):
            # A plain command answered without a call: small models copy an earlier reply ("I cannot, the tank
            # is low", or "done" for something not done). Ask once more without the history; the safety layer
            # checks the call against the readings now.
            self._ctx.fresh = True
            try:
                return self._handle(message)
            finally:
                self._ctx.fresh = False
        if not reply and calls:
            reply = "Done." if all(c["outcome"] == "ok" for c in calls) else "Some steps were not done; see the log."
        self.history.extend([{"role": "user", "content": text}, {"role": "assistant", "content": reply}])
        self._last = {"text": text, "calls": calls}
        return {"reply": reply, "calls": calls, "emergency": False, "steps": steps,
                "pending": list(self.pending.values()), "wall_s": round(time.time() - t0, 3)}

    def reset_conversation(self):
        self.history.clear()
