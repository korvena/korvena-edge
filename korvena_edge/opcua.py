"""OPC UA in plain Python: a small binary-protocol client (read, write, browse) and an adapter.

"adapter": {"type": "opcua", "url": "opc.tcp://192.168.1.10:4840", "timeout_s": 5,
            "functions": {
              "get_status": {"read": {"temp_c": "ns=2;s=Boiler.Temp", "running": "ns=2;s=Boiler.Run"}},
              "set_temp":   {"write": "ns=2;s=Boiler.Setpoint", "value": "celsius"},
              "start":      {"write": "ns=2;s=Boiler.Run", "value": true},
              "stop_all":   {"writes": [{"write": "ns=2;s=Boiler.Run", "value": false},
                                        {"write": "ns=2;s=Boiler.Setpoint", "value": 0}]}}}

"value" is a call argument name or a constant. A write keeps the node's own data type (read first),
so a Double stays a Double and an Int16 an Int16.

Security: this client uses security policy None with an anonymous session, which needs the server
to allow it. Use it on an isolated machine network or behind a gateway; signed and encrypted
channels need X.509 certificates and crypto the standard library does not have.
`korvena_edge discover --opcua opc.tcp://...` browses a live server read-only into a draft device.json,
and nodeset_spec() turns an information-model file (NodeSet2 XML) into one.
"""
import base64
import itertools
import re
import socket
import struct
import threading
import time
import uuid
import xml.etree.ElementTree as ET

from .adapters import DeviceCallError

POLICY_NONE = "http://opcfoundation.org/UA/SecurityPolicy#None"
EPOCH_DIFF = 11644473600  # seconds from 1601 to 1970

# Variant type ids and their struct formats
SCALAR = {1: "<?", 2: "<b", 3: "<B", 4: "<h", 5: "<H", 6: "<i", 7: "<I", 8: "<q", 9: "<Q", 10: "<f", 11: "<d"}
INT_RANGE = {2: (-128, 127), 3: (0, 255), 4: (-32768, 32767), 5: (0, 65535), 6: (-2 ** 31, 2 ** 31 - 1),
             7: (0, 2 ** 32 - 1), 8: (-2 ** 63, 2 ** 63 - 1), 9: (0, 2 ** 64 - 1)}
TYPE_NAMES = {"Boolean": 1, "SByte": 2, "Byte": 3, "Int16": 4, "UInt16": 5, "Int32": 6, "UInt32": 7, "Int64": 8,
              "UInt64": 9, "Float": 10, "Double": 11, "String": 12}
BAD = {0x80340000: "BadNodeIdUnknown", 0x80740000: "BadTypeMismatch", 0x803B0000: "BadNotWritable",
       0x80350000: "BadAttributeIdInvalid", 0x801F0000: "BadUserAccessDenied", 0x80390000: "BadNotReadable",
       0x803C0000: "BadOutOfRange", 0x80250000: "BadSessionIdInvalid", 0x80220000: "BadSecureChannelClosed"}


class OpcUaError(Exception):
    pass


def status_text(code):
    return BAD.get(code & 0xFFFF0000, f"0x{code:08X}")


# ---- encoding ----
class W:
    def __init__(self):
        self.b = bytearray()

    def u8(self, v): self.b += struct.pack("<B", v); return self
    def u16(self, v): self.b += struct.pack("<H", v); return self
    def u32(self, v): self.b += struct.pack("<I", v); return self
    def i32(self, v): self.b += struct.pack("<i", v); return self
    def i64(self, v): self.b += struct.pack("<q", v); return self
    def f64(self, v): self.b += struct.pack("<d", v); return self
    def boolean(self, v): return self.u8(1 if v else 0)

    def string(self, s):
        if s is None:
            return self.i32(-1)
        raw = s.encode() if isinstance(s, str) else bytes(s)
        self.i32(len(raw))
        self.b += raw
        return self

    bytestring = string

    def now(self):
        return self.i64(int((time.time() + EPOCH_DIFF) * 1e7))

    def nodeid(self, n):
        ns, kind, ident = n
        if kind == "i":
            if ns == 0 and ident < 256:
                return self.u8(0).u8(ident)
            if ns < 256 and ident < 65536:
                return self.u8(1).u8(ns).u16(ident)
            return self.u8(2).u16(ns).u32(ident)
        if kind == "s":
            return self.u8(3).u16(ns).string(ident)
        if kind == "g":
            self.u8(4).u16(ns)
            self.b += ident.bytes_le
            return self
        return self.u8(5).u16(ns).bytestring(ident)

    def variant(self, vtype, v):
        self.u8(vtype)
        if vtype == 12:
            return self.string(v)
        self.b += struct.pack(SCALAR[vtype], v)
        return self


class R:
    def __init__(self, b, pos=0):
        self.b, self.p = b, pos

    def take(self, n):
        if self.p + n > len(self.b):
            raise OpcUaError("message ended early")
        v = self.b[self.p:self.p + n]
        self.p += n
        return v

    def fmt(self, f):
        return struct.unpack(f, self.take(struct.calcsize(f)))[0]

    def u8(self): return self.fmt("<B")
    def u16(self): return self.fmt("<H")
    def u32(self): return self.fmt("<I")
    def i32(self): return self.fmt("<i")
    def i64(self): return self.fmt("<q")
    def f64(self): return self.fmt("<d")

    def string(self):
        n = self.i32()
        return None if n < 0 else self.take(n).decode("utf-8", "replace")

    def bytestring(self):
        n = self.i32()
        return None if n < 0 else bytes(self.take(n))

    def nodeid(self):
        e = self.u8()
        kind = e & 0x3F
        if kind == 0:
            n = (0, "i", self.u8())
        elif kind == 1:
            n = (self.u8(), "i", self.u16())
        elif kind == 2:
            n = (self.u16(), "i", self.u32())
        elif kind == 3:
            n = (self.u16(), "s", self.string())
        elif kind == 4:
            n = (self.u16(), "g", uuid.UUID(bytes_le=bytes(self.take(16))))
        elif kind == 5:
            n = (self.u16(), "b", self.bytestring())
        else:
            raise OpcUaError(f"unknown NodeId encoding {e}")
        if e & 0x80:
            self.string()  # namespace uri of an ExpandedNodeId
        if e & 0x40:
            self.u32()
        return n

    def localized(self):
        m = self.u8()
        loc = self.string() if m & 1 else None
        text = self.string() if m & 2 else None
        return text if text is not None else loc

    def qualified(self):
        return self.u16(), self.string()

    def array(self, item):
        n = self.i32()
        return [] if n < 0 else [item() for _ in range(n)]

    def diag(self):
        m = self.u8()
        for bit, fn in ((1, self.i32), (2, self.i32), (4, self.i32), (8, self.i32), (16, self.string),
                        (32, self.u32), (64, self.diag)):
            if m & bit:
                fn()

    def extobj(self):
        self.nodeid()
        enc = self.u8()
        if enc in (1, 2):
            self.take(self.i32())

    def scalar(self, t):
        if t in SCALAR:
            return self.fmt(SCALAR[t])
        if t == 12:
            return self.string()
        if t == 13:
            v = self.i64()
            return v / 1e7 - EPOCH_DIFF if v else None
        if t == 15:
            b = self.bytestring()
            return base64.b64encode(b).decode() if b else b
        if t == 19:
            return self.u32()
        if t == 21:
            return self.localized()
        if t == 20:
            return self.qualified()[1]
        if t in (17, 18):
            return node_text(self.nodeid())
        if t == 14:
            return str(uuid.UUID(bytes_le=bytes(self.take(16))))
        if t == 22:
            self.extobj()
            return None  # structures are not decoded; rules see null and fail closed
        raise OpcUaError(f"variant type {t} is not supported")

    def variant(self):
        e = self.u8()
        t = e & 0x3F
        if t == 0:
            return None, 0
        if e & 0x80:
            vals = self.array(lambda: self.scalar(t))
            if e & 0x40:
                self.array(self.i32)
            return vals, t
        return self.scalar(t), t

    def datavalue(self):
        m = self.u8()
        v, t, status = None, 0, 0
        if m & 1:
            v, t = self.variant()
        if m & 2:
            status = self.u32()
        if m & 4:
            self.i64()
        if m & 16:
            self.u16()
        if m & 8:
            self.i64()
        if m & 32:
            self.u16()
        return v, t, status

    def response_header(self):
        self.i64()
        self.u32()
        result = self.u32()
        self.diag()
        self.array(self.string)
        self.extobj()
        return result


_NODE = re.compile(r"^(?:ns=(\d+);)?([isgb])=(.+)$")


def parse_node(text):
    """'ns=2;s=Boiler.Temp' / 'i=2258' -> (ns, kind, ident)."""
    m = _NODE.match(str(text).strip())
    if not m:
        raise ValueError(f"not an OPC UA node id: {text!r}")
    ns, kind, ident = int(m.group(1) or 0), m.group(2), m.group(3)
    if kind == "i":
        return ns, kind, int(ident)
    if kind == "g":
        return ns, kind, uuid.UUID(ident)
    if kind == "b":
        return ns, kind, base64.b64decode(ident)
    return ns, kind, ident


def node_text(n):
    ns, kind, ident = n
    if kind == "b":
        ident = base64.b64encode(ident).decode()
    return (f"ns={ns};" if ns else "") + f"{kind}={ident}"


# ---- client ----
class Client:
    def __init__(self, url, timeout_s=5.0):
        m = re.match(r"^opc\.tcp://([^/:]+|\[[^\]]+\])(?::(\d+))?(/.*)?$", url)
        if not m:
            raise ValueError(f"OPC UA url must look like opc.tcp://host:4840, not {url!r}")
        self.url, self.host, self.port = url, m.group(1).strip("[]"), int(m.group(2) or 4840)
        self.timeout = float(timeout_s)
        self.sock, self.lock = None, threading.Lock()
        self.channel, self.token, self.auth = 0, 0, (0, "i", 0)
        self.seq, self.req = itertools.count(1), itertools.count(1)

    # transport
    def _recv(self, n):
        out = bytearray()
        while len(out) < n:
            chunk = self.sock.recv(n - len(out))
            if not chunk:
                raise OpcUaError("the server closed the connection")
            out += chunk
        return bytes(out)

    def _read_message(self):
        """One whole message (all chunks): (type, body after the message header)."""
        body, kind = bytearray(), None
        while True:
            head = self._recv(8)
            kind, chunk, size = head[:3].decode(), chr(head[3]), struct.unpack("<I", head[4:])[0]
            if size < 8 or size > 16 << 20:
                raise OpcUaError("bad message size")
            data = self._recv(size - 8)
            if kind == "ERR":
                r = R(data)
                code = r.u32()
                raise OpcUaError(f"server error {status_text(code)}: {r.string() or ''}")
            if kind == "MSG":
                if chunk == "A":
                    raise OpcUaError("the server aborted the message")
                body += data[16:] if body else data  # later chunks: drop channel, token and sequence headers
                if chunk == "F":
                    return kind, bytes(body)
                continue
            return kind, data

    def _send(self, kind, payload):
        self.sock.sendall(kind.encode() + b"F" + struct.pack("<I", len(payload) + 8) + payload)

    def _header(self, w, timeout_ms=None):
        w.nodeid(self.auth).now().u32(next(self.req)).u32(0).string(None).u32(timeout_ms or int(self.timeout * 1000))
        w.nodeid((0, "i", 0)).u8(0)
        return w

    def _service(self, type_id, body):
        msg = W().u32(self.channel).u32(self.token).u32(next(self.seq)).u32(next(self.req))
        msg.nodeid((0, "i", type_id))
        msg.b += body.b
        self._send("MSG", bytes(msg.b))
        kind, data = self._read_message()
        r = R(data, 16)  # channel, token, sequence number, request id
        r.nodeid()
        result = r.response_header()
        if result & 0x80000000:
            raise OpcUaError(f"service failed: {status_text(result)}")
        return r

    def connect(self):
        self.sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        hel = W().u32(0).u32(65536).u32(65536).u32(16 << 20).u32(0).string(self.url)
        self._send("HEL", bytes(hel.b))
        kind, _ = self._read_message()
        if kind != "ACK":
            raise OpcUaError(f"expected ACK, got {kind}")
        opn = W().u32(0).string(POLICY_NONE).bytestring(None).bytestring(None).u32(next(self.seq)).u32(next(self.req))
        opn.nodeid((0, "i", 446))
        self._header(opn).u32(0).u32(0).u32(1).bytestring(b"").u32(3600000)
        self._send("OPN", bytes(opn.b))
        kind, data = self._read_message()
        r = R(data)
        self.channel = r.u32()
        r.string()
        r.bytestring()
        r.bytestring()
        r.u32()
        r.u32()
        r.nodeid()
        res = r.response_header()
        if res & 0x80000000:
            raise OpcUaError(f"could not open a secure channel: {status_text(res)}")
        r.u32()
        self.channel, self.token = r.u32(), r.u32()
        # session
        cs = self._header(W())
        cs.string("urn:korvena:edge").string("urn:korvena").u8(2).string("Korvena Edge").u32(1)
        cs.string(None).string(None).i32(0)
        cs.string(None).string(self.url).string("korvena-edge").bytestring(uuid.uuid4().bytes * 2).bytestring(None)
        cs.f64(600000).u32(16 << 20)
        r = self._service(461, cs)
        r.nodeid()
        self.auth = r.nodeid()
        r.f64()
        r.bytestring()
        r.bytestring()
        policy = "anonymous"
        for _ in range(max(0, r.i32())):  # endpoints: find the anonymous token policy id
            r.string()
            r.string(); r.string(); r.localized(); r.u32(); r.string(); r.string(); r.array(r.string)
            r.bytestring()
            mode = r.u32()
            sec = r.string()
            for _ in range(max(0, r.i32())):
                pid, ttype = r.string(), r.u32()
                r.string(); r.string(); r.string()
                if ttype == 0 and mode == 1 and sec == POLICY_NONE and pid:
                    policy = pid
            r.string()
            r.u8()
        act = self._header(W())
        act.string(None).bytestring(None).i32(0).i32(0)
        tok = W().string(policy)
        act.nodeid((0, "i", 321)).u8(1).i32(len(tok.b))
        act.b += tok.b
        act.string(None).bytestring(None)
        self._service(467, act)
        return self

    def close(self):
        try:
            if self.sock is not None:
                clo = W().u32(self.channel).u32(self.token).u32(next(self.seq)).u32(next(self.req)).nodeid((0, "i", 452))
                self._header(clo)
                self._send("CLO", bytes(clo.b))
        except OSError:
            pass
        finally:
            if self.sock is not None:
                self.sock.close()
            self.sock = None

    def _ensure(self):
        if self.sock is None:
            self.connect()

    def _call(self, fn):
        with self.lock:
            for attempt in (1, 2):
                try:
                    self._ensure()
                    return fn()
                except (OSError, OpcUaError) as e:
                    self.close()
                    if attempt == 2 or (isinstance(e, OpcUaError) and "service failed" in str(e)
                                        and "Session" not in str(e) and "Channel" not in str(e)):
                        raise

    # services
    def read(self, nodes, attribute=13):
        """[(value, variant type, status code)] for each node id text."""
        def run():
            w = self._header(W()).f64(0).u32(3).i32(len(nodes))
            for n in nodes:
                w.nodeid(parse_node(n)).u32(attribute).string(None).u16(0).string(None)
            r = self._service(631, w)
            return r.array(r.datavalue)
        return self._call(run)

    def write(self, items):
        """items: [(node id text, variant type, value)] -> [status code]."""
        def run():
            w = self._header(W()).i32(len(items))
            for n, vtype, v in items:
                w.nodeid(parse_node(n)).u32(13).string(None).u8(1).variant(vtype, v)
            r = self._service(673, w)
            return r.array(r.u32)
        return self._call(run)

    def browse(self, node="i=85"):
        """Children of a node: [{"node", "name", "display", "class"}] (class 1 object, 2 variable, 4 method)."""
        def run():
            out, cp = [], None
            w = self._header(W()).nodeid((0, "i", 0)).i64(0).u32(0).u32(1000).i32(1)
            w.nodeid(parse_node(node)).u32(0).nodeid((0, "i", 33)).boolean(True).u32(0).u32(63)
            r = self._service(527, w)
            for _ in range(max(0, r.i32())):
                r.u32()
                cp = r.bytestring()
                for _ in range(max(0, r.i32())):
                    r.nodeid()
                    r.u8()
                    nid = r.nodeid()
                    _, name = r.qualified()
                    display = r.localized()
                    cls = r.u32()
                    r.nodeid()
                    out.append({"node": node_text(nid), "name": name, "display": display, "class": cls})
            _ = cp  # continuation points are not followed: 1000 children per node is plenty for a machine
            return out
        return self._call(run)


def coerce(vtype, v):
    """A call argument as the node's variant type; raises DeviceCallError when it cannot fit."""
    if vtype == 1:
        if not isinstance(v, bool):
            raise DeviceCallError("this node holds true or false")
        return v
    if vtype in (10, 11):
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise DeviceCallError("this node holds a number")
        return float(v)
    if vtype in INT_RANGE:
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v != int(v):
            raise DeviceCallError("this node holds a whole number")
        lo, hi = INT_RANGE[vtype]
        if not lo <= int(v) <= hi:
            raise DeviceCallError(f"{v} does not fit this node ({lo}..{hi})")
        return int(v)
    if vtype == 12:
        return str(v)
    raise DeviceCallError("writing this kind of node is not supported")


class OpcUaAdapter:
    def __init__(self, url, functions=None, timeout_s=5):
        self.client = Client(url, timeout_s)
        self.functions = dict(functions or {})
        self.types = {}

    def reset(self, *a):
        return None

    def _type(self, node):
        if node not in self.types:
            (v, t, st), = self.client.read([node])
            if st & 0x80000000 or not t:
                raise DeviceCallError(f"cannot read {node} to learn its type: {status_text(st)}")
            self.types[node] = t
        return self.types[node]

    def call(self, name, args):
        f = self.functions.get(name)
        if f is None:
            raise DeviceCallError(f"{name} has no OPC UA mapping in adapter.functions")
        try:
            if "read" in f:
                names, nodes = list(f["read"].keys()), list(f["read"].values())
                vals = self.client.read(nodes)
                return {k: (None if st & 0x80000000 else v) for k, (v, _t, st) in zip(names, vals)}
            writes = f.get("writes") or [f]
            items = []
            for w in writes:
                raw = w.get("value")
                v = args.get(raw) if isinstance(raw, str) and raw in args else raw
                if v is None:
                    raise DeviceCallError(f"{name}: no value for {w['write']}")
                t = self._type(w["write"])
                items.append((w["write"], t, coerce(t, v)))
            codes = self.client.write(items)
            bad = [f"{n}: {status_text(c)}" for (n, _, _), c in zip(items, codes) if c & 0x80000000]
            if bad:
                raise DeviceCallError("; ".join(bad))
            return "ok"
        except (OSError, OpcUaError) as e:
            raise DeviceCallError(f"OPC UA {self.client.url}: {e}")


# ---- information models ----
UA_NS = "{http://opcfoundation.org/UA/2011/03/UANodeSet.xsd}"


def _slug(text):
    s = re.sub(r"[^a-z0-9]+", "_", str(text).lower()).strip("_")
    return (s if s and not s[0].isdigit() else f"n_{s}")[:48] or "value"


def nodeset_spec(xml_text, url="opc.tcp://MACHINE:4840", name=None):
    """A draft device.json from an OPC UA NodeSet2 XML file: readable variables become the status,
    writable ones set_ functions with the EURange as their limits. Review every limit before use."""
    root = ET.fromstring(xml_text)
    aliases = {a.get("Alias"): (a.text or "").strip() for a in root.iter(f"{UA_NS}Alias")}
    nodes = {n.get("NodeId"): n for n in root if n.tag.endswith(("UAVariable", "UAObject", "UAMethod"))}
    ranges = {}
    for n in root.iter(f"{UA_NS}UAVariable"):
        if (n.get("BrowseName") or "").split(":")[-1] == "EURange" and n.get("ParentNodeId"):
            low = next((e.text for e in n.iter() if e.tag.endswith("Low")), None)
            high = next((e.text for e in n.iter() if e.tag.endswith("High")), None)
            try:
                ranges[n.get("ParentNodeId")] = (float(low), float(high))
            except (TypeError, ValueError):
                pass
    status, fns, used = {}, [], set()
    for nid, n in nodes.items():
        if not n.tag.endswith("UAVariable"):
            continue
        bname = (n.get("BrowseName") or "").split(":")[-1]
        if bname in ("EURange", "EngineeringUnits", "InstrumentRange", "Definition", "ValuePrecision"):
            continue
        dtype = aliases.get(n.get("DataType"), n.get("DataType") or "")
        tname = next((k for k, v in {**TYPE_NAMES}.items() if dtype in (k, f"i={v}")), None)
        if tname is None:
            continue
        key = _slug(bname)
        while key in used:
            key += "_2"
        used.add(key)
        status[key] = nid
        access = int(n.get("AccessLevel") or n.get("UserAccessLevel") or 1)
        if access & 2:
            desc = next((d.text for d in n if d.tag.endswith("Description")), None) or f"Set {bname}"
            if tname == "Boolean":
                param = {"type": "boolean"}
            elif tname == "String":
                param = {"type": "string", "maxLength": 200}
            else:
                param = {"type": "integer" if tname not in ("Float", "Double") else "number"}
                lo, hi = ranges.get(nid, INT_RANGE.get(TYPE_NAMES[tname], (None, None)))
                if lo is not None:
                    param["minimum"], param["maximum"] = lo, hi
            fns.append({"name": f"set_{key}"[:64], "safety": "act" if nid in ranges else "confirm",
                        "description": desc.strip()[:200], "parameters": {"type": "object", "required": ["value"],
                                                                          "properties": {"value": param}},
                        "_write": nid})
    functions = [{"name": "get_status", "safety": "read",
                  "description": f"{len(status)} values from the OPC UA server ({len(fns)} writable)"}]
    mapping = {"get_status": {"read": status}}
    for f in fns:
        mapping[f["name"]] = {"write": f.pop("_write"), "value": "value"}
        functions.append(f)
    return {
        "name": name or "Machine (from an OPC UA information model)", "model": "",
        "objective": "Operate this machine through its OPC UA server. Review every limit before use.",
        "status_function": "get_status", "functions": functions,
        "adapter": {"type": "opcua", "url": url, "functions": mapping},
        "discovery": {"protocol": "opcua", "source": "nodeset", "variables": len(status), "writable": len(fns),
                      "note": "Writable values without an engineering range need approval (confirm) until you set limits. "
                              "Review every limit and add rules before use."},
    }


def browse_spec(client, root="i=85", max_nodes=400, name=None):
    """Walk a live server read-only from Objects and build a draft device.json like nodeset_spec."""
    seen, queue, variables = set(), [root], []
    while queue and len(seen) < max_nodes:
        n = queue.pop(0)
        if n in seen:
            continue
        seen.add(n)
        for ch in client.browse(n):
            if ch["node"].startswith("i=") and ch["class"] == 1:
                continue  # the standard namespace's objects (Server, Aliases and so on), not the machine
            if ch["class"] == 1:
                queue.append(ch["node"])
            elif ch["class"] == 2:
                variables.append(ch)
    vals = client.read([v["node"] for v in variables]) if variables else []
    access = client.read([v["node"] for v in variables], attribute=17) if variables else []  # UserAccessLevel
    xml = ['<UANodeSet xmlns="http://opcfoundation.org/UA/2011/03/UANodeSet.xsd">']
    rev = {v: k for k, v in TYPE_NAMES.items()}
    for v, (val, t, st), (acc, _, _) in zip(variables, vals, access):
        if t not in rev or st & 0x80000000:
            continue
        nid = v["node"].replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")
        bn = str(v["name"]).replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")
        xml.append(f'<UAVariable NodeId="{nid}" BrowseName="{bn}" DataType="{rev[t]}" AccessLevel="{acc if isinstance(acc, int) else 1}"/>')
    xml.append("</UANodeSet>")
    spec = nodeset_spec("".join(xml), client.url, name or "Machine (discovered over OPC UA)")
    spec["discovery"]["source"] = "browse"
    return spec


def aas_notes(aas_json):
    """Nameplate and technical data from an Asset Administration Shell (AAS v3 JSON) as notes and a name."""
    out, name = [], None

    def walk(elems, path):
        for e in elems or []:
            label = e.get("idShort", "")
            if e.get("modelType") in ("SubmodelElementCollection", "SubmodelElementList"):
                walk(e.get("value"), path + [label])
            elif e.get("modelType") == "MultiLanguageProperty":
                vals = e.get("value") or []
                txt = next((v.get("text") for v in vals if str(v.get("language", "")).startswith("en")), None)
                txt = txt or (vals[0].get("text") if vals else None)
                if txt:
                    out.append(f"{' / '.join(path + [label])}: {txt}")
            elif e.get("modelType") == "Property" and e.get("value") not in (None, ""):
                out.append(f"{' / '.join(path + [label])}: {e['value']}")
    for sm in aas_json.get("submodels", []):
        walk(sm.get("submodelElements"), [sm.get("idShort", "")])
    for line in out:
        low = line.lower()
        if name is None and ("manufacturerproductdesignation" in low.replace(" ", "") or "producttype" in low):
            name = line.split(": ", 1)[1]
    return {"name": name, "notes": out[:200]}
