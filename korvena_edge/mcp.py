"""MCP (Model Context Protocol) for outside agents.

Claude, Cursor, ChatGPT and other agents can call this device's functions as tools. Every call goes
through the same safety layer as the device's own AI: limits, rules, rate limits, and an operator's
approval for "confirm" and confirm_if calls. Approving stays with people (playground, voice):
agents can list what waits, never approve or reject it. Calls are logged as "agent:<client name>".

Software AIs show every function except "never" ones. Machines show only read functions and the
emergency stop unless the owner sets KORVENA_MCP_ACTIONS=1 where the runtime runs.

Two ways in, one implementation:
- POST /mcp on serve (Streamable HTTP, plain JSON replies), same token as the rest of the API;
- `korvena_edge mcp` (stdio, for Claude Desktop, Claude Code, Cursor), which forwards each line to
  a running serve's /mcp.
"""
import copy
import json
import os
import re
import secrets
import sys
import urllib.error
import urllib.request
from collections import OrderedDict

from . import __version__

VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
PENDING_TOOL = "korvena_pending"


def actions_allowed(rt):
    return rt.device.spec.get("kind") == "software" or os.environ.get("KORVENA_MCP_ACTIONS") == "1"


def visible(rt):
    d = rt.device
    allow = actions_allowed(rt)
    out = []
    for f in d.functions.values():
        if f.safety == "never":
            continue
        if not allow and f.safety != "read" and f.name != d.emergency_function:
            continue
        out.append(f)
    return out


def _tool(f, d):
    desc = f.description or f.name
    if f.name == d.emergency_function:
        desc += " Emergency stop: always runs, straight to the device."
    elif f.safety == "confirm":
        desc += f" An operator approves this on the device first: the call waits, and {PENDING_TOOL} shows it."
    elif f.confirm_if is not None:
        desc += f" When {f.confirm_if_text} an operator approves it on the device first ({PENDING_TOOL} shows waiting calls)."
    if f.requires:
        desc += " The device checks its rules before running it and says why when it refuses."
    read = f.safety == "read"
    return {"name": f.name, "title": f.name.replace("_", " ").capitalize(), "description": desc,
            "inputSchema": copy.deepcopy(f.parameters),
            "annotations": {"readOnlyHint": read, "destructiveHint": not read, "openWorldHint": not read}}


class Mcp:
    def __init__(self, rt):
        self.rt = rt
        self.sessions = OrderedDict()  # session id -> client name, for the log

    def tools(self):
        d = self.rt.device
        out = [_tool(f, d) for f in visible(self.rt)]
        if PENDING_TOOL not in d.functions:
            out.append({"name": PENDING_TOOL, "title": "Waiting for approval",
                        "description": "Calls waiting for an operator's approval on the device (id, function, arguments, age).",
                        "inputSchema": {"type": "object", "properties": {}},
                        "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False}})
        return out

    def _client(self, session):
        return self.sessions.get(session or "", "agent")

    def _call(self, params, session):
        name = str(params.get("name", ""))
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            raise _Err(-32602, "arguments must be an object")
        d = self.rt.device
        source = f"agent:{self._client(session)}"
        if name == PENDING_TOOL and PENDING_TOOL not in d.functions:
            import time
            now = time.time()
            rows = [{"id": p["id"], "function": p["name"], "args": p["args"], "waiting_s": round(now - p["ts"])}
                    for p in list(self.rt.pending.values())]
            return _text(json.dumps(rows) if rows else "Nothing is waiting for approval.")
        if name not in {f.name for f in visible(self.rt)}:
            hidden = name in d.functions and d.functions[name].safety != "never"
            raise _Err(-32602, f"unknown tool {name!r}" + (
                " (this machine only lets agents read it and stop it; the owner can allow actions with KORVENA_MCP_ACTIONS=1)"
                if hidden else ""))
        if name == d.emergency_function:
            out = self.rt.emergency(source=source)
            return _text(out["message"], error=not out["ok"])
        text, outcome = self.rt.execute(name, args, source=source)
        return _text(text, error=outcome not in ("ok", "queued"))

    def handle(self, msg, session=None):
        """One JSON-RPC message (or a batch) -> (reply or None, new session id or None)."""
        if isinstance(msg, list):
            replies, new = [], None
            for m in msg[:50]:
                r, s = self.handle(m, session)
                new = new or s
                if r is not None:
                    replies.append(r)
            return (replies or None), new
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
            return _error(msg.get("id") if isinstance(msg, dict) else None, -32600, "not a JSON-RPC 2.0 request"), None
        mid, method, params = msg.get("id"), msg["method"], msg.get("params") or {}
        if "id" not in msg:  # a notification: nothing to answer
            return None, None
        if not isinstance(params, dict):
            return _error(mid, -32602, "params must be an object"), None
        try:
            if method == "initialize":
                asked = params.get("protocolVersion")
                client = (params.get("clientInfo") or {}).get("name") or "agent"
                sid = secrets.token_hex(16)
                self.sessions[sid] = re.sub(r"[^A-Za-z0-9 _.-]", "", str(client))[:40] or "agent"
                while len(self.sessions) > 200:
                    self.sessions.popitem(last=False)
                d = self.rt.device
                note = ("Calls go through the device's safety layer: limits and rules are checked first, refused calls say why, "
                        "and some calls wait for an operator's approval on the device.")
                if not actions_allowed(self.rt):
                    note += " This machine lets agents read it and stop it, not act on it."
                return _result(mid, {
                    "protocolVersion": asked if asked in VERSIONS else VERSIONS[0],
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "korvena-edge", "title": d.name, "version": __version__},
                    "instructions": f"{(d.objective or '').strip()[:600]}\n\n{note}".strip()}), sid
            if method == "ping":
                return _result(mid, {}), None
            if method == "tools/list":
                return _result(mid, {"tools": self.tools()}), None
            if method == "tools/call":
                return _result(mid, self._call(params, session)), None
            return _error(mid, -32601, f"method not found: {method}"), None
        except _Err as e:
            return _error(mid, e.code, str(e)), None


class _Err(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _text(text, error=False):
    return {"content": [{"type": "text", "text": text}], "isError": bool(error)}


def _result(mid, result):
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _error(mid, code, message):
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


# ---- stdio bridge: `korvena_edge mcp` ----
def bridge(url, token, stdin=None, stdout=None, timeout=900):
    """Forward newline-delimited JSON-RPC from stdin to a running serve's /mcp. Only JSON-RPC goes to stdout."""
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    endpoint = url.rstrip("/") + "/mcp"
    session = None

    def write(obj):
        stdout.write(json.dumps(obj) + "\n")
        stdout.flush()

    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            write(_error(None, -32700, "not valid JSON"))
            continue
        mid = msg.get("id") if isinstance(msg, dict) else None
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if session:
            headers["Mcp-Session-Id"] = session
        req = urllib.request.Request(endpoint, line.encode(), headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                session = r.headers.get("Mcp-Session-Id") or session
                body = r.read()
        except urllib.error.HTTPError as e:
            if mid is not None:
                why = "a token is needed: set KORVENA_EDGE_TOKEN to the runtime's token" if e.code in (401, 403) \
                    else f"the runtime answered {e.code}"
                write(_error(mid, -32000, f"Korvena runtime at {url}: {why}"))
            continue
        except (urllib.error.URLError, OSError) as e:
            if mid is not None:
                write(_error(mid, -32000, f"The Korvena runtime is not running at {url} ({getattr(e, 'reason', e)}). "
                                          "Start it with: python3 -m korvena_edge run"))
            continue
        if body.strip():
            stdout.write(body.decode().strip() + "\n")
            stdout.flush()


def installed_token(path="/etc/korvena-edge/env"):
    """The token install.sh saved (readable by root only, so this needs sudo), else ""."""
    try:
        with open(path) as f:
            for line in f:
                if line.startswith("KORVENA_EDGE_TOKEN="):
                    return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return ""


def client_config(url, token=False):
    """The mcpServers entry for Claude Desktop, Claude Code (.mcp.json) and Cursor.
    token: the token itself (shown to the owner, like install.sh does), True for a placeholder, or nothing."""
    env = {"PYTHONPATH": os.path.dirname(os.path.dirname(os.path.abspath(__file__)))}
    if token:
        env["KORVENA_EDGE_TOKEN"] = token if isinstance(token, str) else "<the runtime's token>"
    return {"mcpServers": {"korvena": {"command": sys.executable or "python3",
                                       "args": ["-m", "korvena_edge", "mcp", "--url", url], "env": env}}}
