"""Connect the real machine from the playground, without editing files.

The playground's "Connect your machine" panel:
  1. looks for readings over Modbus TCP or Modbus RTU (read-only: it never writes a register),
  2. lets you pick which found value is each reading the AI knows (temperature, running, ...), and
     which coil or register each command writes,
  3. tries the readings, then uses the real machine once the emergency stop is connected.
Software AIs connect the same way to a web service (type "http"): a web address, an optional API key
(kept only in connection.json on this board, never in device.json) and, per action, the method and
path of the existing API. Trying calls only actions marked "read".

The connection is kept in <state>/connection.json and replaces device.json's "adapter" when the
runtime starts (adapters.make_adapter). device.json itself is not changed, so its signed licence
stays valid: the licence covers what the AI may do (functions, limits, rules), and every call still
goes through those checks. The connection only says how to reach the machine.
"""
import json
import os
import re
import threading
import time

from . import licence
from .adapters import DeviceCallError, HttpAdapter, ModbusAdapter, ModbusRtuAdapter

KINDS = ("modbus", "modbus-rtu", "http")
METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
READ_TABLES = ("coil", "discrete", "holding", "input")
WRITE_TABLES = ("coil", "holding")
SHORT = {"coil": "coil", "discrete": "di", "holding": "hr", "input": "ir"}
_scans = {}
_lock = threading.Lock()


def path(device):
    return os.path.join(licence.state_dir(os.path.join(device.base_dir, "device.json")), "connection.json")


class ConnectionFileError(Exception):
    """connection.json is there but unreadable: refusing beats quietly using device.json's other target."""


def load(device, strict=False):
    p = path(device)
    try:
        with open(p, encoding="utf-8") as f:
            c = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        if strict:
            raise ConnectionFileError(f"{p} is damaged ({e}); fix or delete it, then connect the machine again")
        return None
    ok = isinstance(c, dict) and isinstance(c.get("adapter"), dict)
    if not ok and strict:
        raise ConnectionFileError(f"{p} has no adapter section; fix or delete it, then connect the machine again")
    return c if ok else None


def saved(device):
    """The adapter the playground connected, or None (make_adapter uses it instead of device.json's)."""
    c = load(device, strict=True)
    return c["adapter"] if c else None


def describe(adapter):
    a = adapter or {}
    if a.get("type") == "modbus":
        return f"Modbus TCP {a.get('host')}:{a.get('port', 502)}, unit {a.get('unit', 1)}"
    if a.get("type") == "modbus-rtu":
        return f"Modbus RTU {a.get('port')} at {a.get('baud')} baud, unit {a.get('unit', 1)}"
    if a.get("type") == "http":
        return f"web service {a.get('base_url')}"
    return a.get("type") or "unknown"


# ---------------------------------------------------------------- what the AI expects

def needs(rt):
    """The readings and commands to connect: readings from the current status (the simulated
    machine has them all), commands from device.json (sequences run other commands, so not them)."""
    d = rt.device
    status = {}
    if d.spec.get("test_adapter"):  # the simulated machine knows every reading, with its type
        try:
            from .adapters import make_adapter
            status = make_adapter(d, "test_adapter").call(d.status_function, {}) or {}
        except Exception:  # noqa: BLE001
            status = {}
    try:
        status = {**status, **(rt.status() or {})}
    except Exception:  # noqa: BLE001
        pass
    conn = saved(d) or {}
    mapped = ((conn.get("functions") or {}).get(d.status_function) or {}).get("read") or {}
    names = list(status) + [k for k in mapped if k not in status]
    fields = [{"name": k, "kind": "bool" if isinstance(status.get(k), bool) else
               "number" if isinstance(status.get(k), (int, float)) else "text", "value": status.get(k)} for k in names]
    cmds = []
    for f in d.functions.values():
        if f.name == d.status_function or f.sequence is not None:
            continue
        cmds.append({"name": f.name, "description": f.description[:160], "params": list(f.parameters.get("properties") or {}),
                     "emergency": f.name == d.emergency_function, "pause": f.name == getattr(d, "pause_function", None)})
    actions = [{"name": f.name, "description": f.description[:160], "safety": f.safety,
                "params": list(f.parameters.get("properties") or {}), "emergency": f.name == d.emergency_function}
               for f in d.functions.values() if f.sequence is None and f.safety != "never"]
    return {"fields": fields, "commands": cmds, "actions": actions, "status_function": d.status_function,
            "software": d.spec.get("kind") == "software"}


# ---------------------------------------------------------------- looking for readings (read-only)

def _base(req):
    kind = req.get("type")
    if kind == "modbus":
        host = str(req.get("host") or "").strip()
        if not host or len(host) > 120 or any(c.isspace() for c in host):
            raise ValueError("enter the machine's address (for example 192.168.1.50)")
        return {"type": "modbus", "host": host, "port": int(req.get("port") or 502)}
    if kind == "modbus-rtu":
        port = str(req.get("port") or "").strip()
        if not port.startswith("/dev/"):
            raise ValueError("pick the serial port the RS-485 adapter is on")
        b = {"type": "modbus-rtu", "port": port}
        if str(req.get("baud") or "auto") != "auto":
            b.update(baud=int(req["baud"]), parity=str(req.get("parity") or "N")[:1].upper())
        return b
    raise ValueError(f"connection type must be one of {', '.join(KINDS)}")


def _units(req):
    raw = str(req.get("unit") or "").strip()
    if not raw:
        return list(range(1, 11)) if req.get("type") == "modbus-rtu" else [1]
    u = int(raw)
    if not 0 <= u <= 247:
        raise ValueError("the unit (slave) number is 0 to 247")
    return [u]


def _adapter(base, unit=1, functions=None, timeout_s=1.0):
    if base["type"] == "modbus":
        return ModbusAdapter(base["host"], base.get("port", 502), unit, functions, timeout_s)
    return ModbusRtuAdapter(base["port"], base.get("baud", 9600), base.get("parity", "N"), unit=unit, functions=functions,
                            timeout_s=timeout_s, rs485=base.get("rs485"))


def scan_state(rt):
    return dict(_scans.get(id(rt)) or {"state": "idle"})


def start_scan(rt, req, count=None):
    """Look for readings in the background; scan_state(rt) shows progress and the result."""
    from . import discover
    base, units = _base(req), _units(req)
    count = int(count or req.get("count") or 200)
    with _lock:
        if (_scans.get(id(rt)) or {}).get("state") == "running":
            return False
        _scans[id(rt)] = {"state": "running", "message": f"Looking on {describe({**base, 'unit': units[0]})} ...", "started": time.time()}

    def say(msg):
        _scans[id(rt)]["message"] = str(msg)[:200]

    def work():
        ad = None
        try:
            b = dict(base)
            if b["type"] == "modbus-rtu" and "baud" not in b:
                say(f"Looking for the serial settings on {b['port']} ...")
                got = discover.find_rtu_settings(b["port"], units, say)
                if not got:
                    raise DeviceCallError(f"no unit answered on {b['port']} at any usual setting (check the A/B wires and termination)")
                b["baud"], b["parity"], first = got
                us = [first] + [u for u in units if u != first]
            else:
                us = units
            ad = _adapter(b)
            say("Reading what the machine exposes (nothing is written) ...")
            found = discover.scan_modbus(ad, us, 0, count, budget=800)
            if not found:
                raise DeviceCallError(f"no Modbus unit answered at {ad.where}")
            unit = next(iter(found))
            values = [{"key": f"{SHORT[t]}_{a}", "table": t, "address": a, "value": v}
                      for t in READ_TABLES for a, v in sorted((found[unit].get(t) or {}).items())]
            _scans[id(rt)] = {"state": "done", "base": b, "unit": unit, "units": sorted(found), "values": values[:600],
                              "message": f"Found {len(values)} values (device no. {unit})." + (" No values: check the device number in the manual (Modbus unit id)." if not values else "")}
        except (DeviceCallError, OSError, ValueError) as e:
            _scans[id(rt)] = {"state": "fail", "message": str(e)[:300]}
        finally:
            if ad:
                ad.close()
    threading.Thread(target=work, name="korvena-connect-scan", daemon=True).start()
    return True


# ---------------------------------------------------------------- building, trying, using

def _num(v, what):
    try:
        return float(v)
    except (TypeError, ValueError):
        raise ValueError(f"{what} must be a number")


def build_http(rt, req):
    """A web service: {base: {type: "http", base_url, api_key, api_key_header}, routes: {name: {method, path}}}."""
    d, b = rt.device, req.get("base") or {}
    url = str(b.get("base_url") or "").strip().rstrip("/")
    if not url.startswith(("http://", "https://")):
        raise ValueError("Type the web address of the service, starting with https:// (or http://)")
    routes = {}
    for name, r in (req.get("routes") or {}).items():
        if name not in d.functions or not r or not str(r.get("path") or "").strip():
            continue
        if d.functions[name].safety == "never":
            continue
        m = str(r.get("method") or "GET").upper()
        if m not in METHODS:
            raise ValueError(f"{name}: pick GET, POST, PUT, PATCH or DELETE")
        p = "/" + str(r["path"]).strip().lstrip("/")
        params = set(d.functions[name].parameters.get("properties") or {})
        for k in re.findall(r"\{(\w+)\}", p):
            if k not in params:
                raise ValueError(f"{name}: the address uses {{{k}}}, but the action has no input called {k}")
        routes[name] = {"method": m, "path": p}
    out = {"type": "http", "base_url": url, "routes": routes, "timeout_s": 10}
    key = str(b.get("api_key") or "").strip()
    if not key:  # left empty: keep the key saved before, so it is never sent back to the page
        key = ((saved(d) or {}).get("api_key") if (saved(d) or {}).get("type") == "http" else "") or ""
    if key:
        out["api_key"] = key
        out["api_key_header"] = str(b.get("api_key_header") or "Authorization").strip() or "Authorization"
    return out


def build(rt, req):
    """The adapter section from the panel's choices: {base, unit, read: {field: {...}}, commands: {name: {...}}}."""
    if (req.get("base") or {}).get("type") == "http":
        return build_http(rt, req)
    d = rt.device
    base = _base(req.get("base") or {})
    if base["type"] == "modbus-rtu":
        if "baud" not in base:
            raise ValueError("look for readings first, so the serial settings are known")
        rb = req.get("base") or {}
        if rb.get("rs485") in ("kernel", "rts"):
            base["rs485"] = rb["rs485"]
    unit = int(req.get("unit") or 1)
    read = {}
    for field, r in (req.get("read") or {}).items():
        if not r or r.get("address") in (None, ""):
            continue
        t = r.get("table")
        if t not in READ_TABLES:
            raise ValueError(f"{field}: unknown table {t!r}")
        x = {"table": t, "address": int(r["address"])}
        if t in ("holding", "input"):
            if r.get("scale") not in (None, "", 1, "1"):
                x["scale"] = _num(r["scale"], f"{field} scale")
            if r.get("signed"):
                x["signed"] = True
            if int(r.get("words") or 1) == 2:
                x["words"] = 2
        read[str(field)[:64]] = x
    if not read:
        raise ValueError("pick at least one reading")
    fns = {d.status_function: {"read": read}}
    for name, w in (req.get("commands") or {}).items():
        if not w or w.get("address") in (None, ""):
            continue
        f = d.functions.get(name)
        if f is None or f.sequence is not None or name == d.status_function:
            raise ValueError(f"{name} is not a command of this machine")
        t = w.get("table")
        if t not in WRITE_TABLES:
            raise ValueError(f"{name}: commands write a switch (coil) or a setting (holding register)")
        params = list(f.parameters.get("properties") or {})
        v = w.get("value")
        if isinstance(v, str) and v in params:
            value = v
        elif t == "coil":
            value = v not in (False, "false", "0", 0, "off")
        else:
            value = _num(v, f"{name} value")
            value = int(value) if value == int(value) else value
        x = {"write": t, "address": int(w["address"]), "value": value}
        if t == "holding" and w.get("scale") not in (None, "", 1, "1"):
            x["scale"] = _num(w["scale"], f"{name} scale")
        fns[name] = x
    return {**base, "unit": unit, "timeout_s": 2, "functions": fns}


def problems(rt, adapter):
    """What still blocks using the real machine (the emergency stop must be connected)."""
    d, out = rt.device, []
    if adapter.get("type") == "http":
        routes = adapter.get("routes") or {}
        if d.emergency_function and d.emergency_function not in routes:
            out.append(f"Connect the emergency stop ({d.emergency_function}) first: the STOP button must reach the real service.")
        if not routes:
            out.append("Connect at least one action (its method and address).")
        return out
    fns = adapter.get("functions") or {}
    if d.emergency_function and d.emergency_function not in fns:
        out.append(f"Connect the emergency stop ({d.emergency_function}) first: the STOP button must reach the real machine.")
    if d.status_function not in fns:
        out.append("Pick at least one reading.")
    return out


def _try_http(rt, adapter):
    d, routes = rt.device, adapter.get("routes") or {}
    reads = [n for n in routes if d.functions[n].safety == "read"
             and not (d.functions[n].parameters.get("required") or [])]
    if not reads:
        raise DeviceCallError("Connect an action that only looks something up and needs no input, so it can be tried safely.")
    name = d.status_function if d.status_function in reads else reads[0]
    headers = {}
    if adapter.get("api_key"):
        h = adapter.get("api_key_header") or "Authorization"
        headers[h] = f"Bearer {adapter['api_key']}" if h.lower() == "authorization" else adapter["api_key"]
    result = HttpAdapter(adapter["base_url"], headers, 10, routes).call(name, {})
    return {"tried": name, "answer": result if isinstance(result, (dict, list)) else str(result)[:500]}


def try_read(rt, adapter):
    """Read the machine through this connection once (nothing is written)."""
    if adapter.get("type") == "http":
        return _try_http(rt, adapter)
    fns = adapter.get("functions") or {}
    ad = _adapter(adapter, adapter.get("unit", 1), {rt.device.status_function: fns.get(rt.device.status_function)},
                  adapter.get("timeout_s", 2))
    try:
        try:
            return ad.call(rt.device.status_function, {})
        except DeviceCallError:
            read = (fns.get(rt.device.status_function) or {}).get("read") or {}
            bad = []
            for field, r in read.items():  # which ones: one at a time, so the message names them
                try:
                    ad._read(r)
                except (DeviceCallError, OSError) as e:
                    bad.append(f"{field} ({r.get('table')} {r.get('address')}): {e}")
                    if "could not talk" in str(e) or isinstance(e, OSError):
                        break
            if not bad:
                raise
            raise DeviceCallError("Could not read " + "; ".join(bad[:6]) + (f"; and {len(bad) - 6} more" if len(bad) > 6 else ""))
    finally:
        ad.close()


def _swap(rt):
    from .adapters import make_adapter
    old = rt.adapter
    if getattr(rt, "supervisor", None):
        rt.supervisor.halt("machine connection changed")
    rt.adapter = make_adapter(rt.device)
    close = getattr(old, "close", None)
    if close:
        try:
            close()
        except Exception:  # noqa: BLE001
            pass


def use(rt, adapter):
    """Keep the connection and switch the running AI to the real machine."""
    bad = problems(rt, adapter)
    if bad:
        raise ValueError(" ".join(bad))
    p = path(rt.device)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:  # may hold an API key
        json.dump({"adapter": adapter, "device": rt.device.name, "saved_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}, f, indent=2)
    os.replace(tmp, p)
    _swap(rt)
    from . import setup
    setup.clear_stop(rt)  # press STOP again, now on the real machine
    return {"connected": describe(adapter)}


def disconnect(rt):
    """Back to device.json's own adapter (the simulated machine in a new bundle)."""
    try:
        os.remove(path(rt.device))
    except FileNotFoundError:
        pass
    _swap(rt)
    return {"connected": None}


# ---------------------------------------------------------------- filling it in from the manual

SYNONYMS = {"estop": ("emergency", "stop"), "temp": ("temperature",), "temperature": ("temp",), "pos": ("position",),
            "position": ("pos",), "rpm": ("speed",), "pct": ("percent",), "percent": ("pct",), "level": ("lvl",),
            "pressure": ("press",), "press": ("pressure",), "num": ("count",), "count": ("number",), "on": ("run",),
            "running": ("run", "on"), "run": ("running",), "freq": ("frequency",), "frequency": ("freq",)}
NOISE = {"set", "get", "the", "of", "a", "an", "actual", "current", "value", "reg", "register", "status", "read", "write",
         "c", "deg", "mm", "s", "ms", "g", "kg", "rw", "ro", "wo"}


def _words(text):
    """Each meaningful word of a name with its synonyms: [{"temp", "temperature"}, ...]."""
    import re
    raw = re.sub(r"([a-z])([A-Z])", r"\1 \2", str(text)).lower()
    out = []
    for w in re.findall(r"[a-z0-9]+", raw):
        if w in NOISE:
            continue
        alts = {w, *SYNONYMS.get(w, ())}
        if len(w) > 4 and w.endswith("ed"):
            alts.add(w[:-2])
        if len(w) > 3 and w.endswith("s"):
            alts.add(w[:-1])
        if alts not in out:
            out.append(alts)
    return out


def _score(name, reg_name, kind=None, table=None):
    """How well a register's name covers the AI's name: (share of its words found, type fits, shorter)."""
    want, have = _words(name), _words(reg_name)
    if not want:
        return None
    flat = set().union(*have) if have else set()
    hit = sum(1 for alts in want if alts & flat) / len(want)
    if hit < 0.5:
        return None
    fits = (kind == "bool") == (table in ("coil", "discrete")) if kind in ("bool", "number") else True
    if hit < 1 and not fits:
        return None
    return (hit, fits, -len(have))


def _assign(names, regs):
    """Best pairs first, each name and each register used once. names: [(name, kind)]."""
    pairs = []
    for name, kind in names:
        for r in regs:
            sc = _score(name, r["name"], kind, r["table"])
            if sc:
                pairs.append((sc, name, r))
    pairs.sort(key=lambda p: p[0], reverse=True)
    out, used = {}, set()
    for _, name, r in pairs:
        if name not in out and (r["table"], r["address"]) not in used:
            out[name] = r
            used.add((r["table"], r["address"]))
    return out


def from_manual(rt, text):
    """Suggest which register is each reading and what each command writes, from the manual's register
    table. Every suggestion carries the manual's line: the owner checks it before using it."""
    from .manual import parse_manual
    regs = parse_manual(str(text)[:200_000])
    n = needs(rt)
    read = {}
    for name, r in _assign([(f["name"], f["kind"]) for f in n["fields"]], regs).items():
        read[name] = {"table": r["table"], "address": r["address"], **({"scale": r["scale"]} if r.get("scale") else {}),
                      **({"signed": True} if r.get("signed") else {}), **({"words": 2} if r.get("words") == 2 else {}),
                      "line": r["line"]}
    writable = [r for r in regs if r["table"] in WRITE_TABLES and r.get("access") != "r"]
    cmds = {}
    picked = _assign([(c["name"], None) for c in n["commands"]], writable)
    for c in n["commands"]:
        r = picked.get(c["name"])
        if not r or (r["table"] == "holding" and len(c["params"]) != 1):
            continue  # a register needs exactly one argument to write; several arguments need a person
        value = True if r["table"] == "coil" else c["params"][0]
        cmds[c["name"]] = {"table": r["table"], "address": r["address"], "value": value,
                           **({"scale": r["scale"]} if r.get("scale") and r["table"] == "holding" else {}), "line": r["line"]}
    return {"registers": [{"key": f"{r['name']} ({r['table']} {r['address']})", "table": r["table"], "address": r["address"],
                           "line": r["line"]} for r in regs][:600],
            "read": read, "commands": cmds, "found": len(regs)}


def state(rt):
    c = load(rt.device)
    ad = dict(c["adapter"]) if c else None
    if ad and ad.get("api_key"):  # the page only learns that a key is saved
        ad["api_key"], ad["has_key"] = "", True
    return {"connected": describe(c["adapter"]) if c else None, "adapter": ad,
            "saved_at": c.get("saved_at") if c else None, "scan": scan_state(rt), **needs(rt)}


def serial_ports():
    from .safety_link import serial_ports as sp
    return sp()
