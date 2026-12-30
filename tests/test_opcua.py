"""OPC UA: the stdlib client against a small in-process server, the adapter under device.json checks,
and drafts from NodeSet2 XML and an Asset Administration Shell. (Checked by hand against asyncua too.)"""
import os
import socket
import struct
import sys
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from korvena_edge import opcua  # noqa: E402
from korvena_edge.agent import Runtime  # noqa: E402
from korvena_edge.device import Device  # noqa: E402
from korvena_edge.opcua import R, W  # noqa: E402


def resp_header(w):
    return w.i64(0).u32(1).u32(0).u8(0).i32(-1).nodeid((0, "i", 0)).u8(0)


class FakeServer:
    """Enough of an OPC UA server (security None, anonymous) for the client's services."""
    def __init__(self, values, writable, children):
        self.values, self.writable, self.children = values, writable, children
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(4)
        self.url = f"opc.tcp://127.0.0.1:{self.sock.getsockname()[1]}/fake"
        self.writes = []
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self.handle, args=(conn,), daemon=True).start()

    def send(self, conn, kind, w):
        conn.sendall(kind.encode() + b"F" + struct.pack("<I", len(w.b) + 8) + bytes(w.b))

    def recv(self, conn, n):
        out = b""
        while len(out) < n:
            c = conn.recv(n - len(out))
            if not c:
                raise OSError("closed")
            out += c
        return out

    def handle(self, conn):
        try:
            while True:
                head = self.recv(conn, 8)
                kind, size = head[:3].decode(), struct.unpack("<I", head[4:])[0]
                body = self.recv(conn, size - 8)
                if kind == "HEL":
                    self.send(conn, "ACK", W().u32(0).u32(65536).u32(65536).u32(1 << 24).u32(0))
                elif kind == "OPN":
                    w = W().u32(7).string(opcua.POLICY_NONE).bytestring(None).bytestring(None).u32(1).u32(1)
                    resp_header(w.nodeid((0, "i", 449))).u32(0).u32(7).u32(3).i64(0).u32(3600000).bytestring(b"")
                    self.send(conn, "OPN", w)
                elif kind == "MSG":
                    self.service(conn, R(body, 16))
                else:
                    return
        except OSError:
            pass
        finally:
            conn.close()

    def service(self, conn, r):
        t = r.nodeid()[2]
        r.nodeid(); r.i64(); r.u32(); r.u32(); r.string(); r.u32(); r.extobj()
        w = W().u32(7).u32(3).u32(1).u32(1)
        if t == 461:
            resp_header(w.nodeid((0, "i", 464))).nodeid((1, "i", 5)).nodeid((1, "i", 6)).f64(60000).bytestring(b"").bytestring(None)
            w.i32(1).string(self.url).string("urn:fake").string(None).u8(2).string("Fake").u32(0)
            w.string(None).string(None).i32(0).bytestring(None).u32(1).string(opcua.POLICY_NONE)
            w.i32(1).string("anon-policy").u32(0).string(None).string(None).string(None).string(None).u8(0)
            w.i32(0).string(None).bytestring(None).u32(0)
        elif t == 467:
            resp_header(w.nodeid((0, "i", 470))).bytestring(b"").i32(0).i32(0)
        elif t == 631:
            r.f64(); r.u32()
            nodes = []
            for _ in range(r.i32()):
                nodes.append((opcua.node_text(r.nodeid()), r.u32())); r.string(); r.u16(); r.string()
            resp_header(w.nodeid((0, "i", 634))).i32(len(nodes))
            for n, attr in nodes:
                if attr == 17 and n in self.values:
                    w.u8(1).variant(3, 3 if n in self.writable else 1)
                elif n in self.values:
                    vt, v = self.values[n]
                    w.u8(1).variant(vt, v)
                else:
                    w.u8(2).u32(0x80340000)
            w.i32(0)
        elif t == 673:
            codes = []
            for _ in range(r.i32()):
                n = opcua.node_text(r.nodeid()); r.u32(); r.string()
                v, vt, _ = r.datavalue()
                if n not in self.writable:
                    codes.append(0x803B0000)
                elif vt != self.values[n][0]:
                    codes.append(0x80740000)
                else:
                    self.values[n] = (vt, v)
                    self.writes.append((n, v))
                    codes.append(0)
            resp_header(w.nodeid((0, "i", 676))).i32(len(codes))
            for c in codes:
                w.u32(c)
            w.i32(0)
        elif t == 527:
            r.nodeid(); r.i64(); r.u32(); r.u32(); r.i32()
            node = opcua.node_text(r.nodeid())
            kids = self.children.get(node, [])
            resp_header(w.nodeid((0, "i", 530))).i32(1).u32(0).bytestring(None).i32(len(kids))
            for nid, name, cls in kids:
                w.nodeid((0, "i", 47)).u8(1).nodeid(opcua.parse_node(nid)).u16(2).string(name).u8(2).string(name)
                w.u32(cls).nodeid((0, "i", 0))
            w.i32(0)
        self.send(conn, "MSG", w)


def boiler():
    values = {"ns=2;s=Temp": (11, 81.5), "ns=2;s=Setpoint": (11, 80.0), "ns=2;s=Run": (1, False),
              "ns=2;s=Fan": (4, 1200), "ns=2;s=Label": (12, "Boiler 1")}
    children = {"i=85": [("i=2253", "Server", 1), ("ns=2;i=1", "Boiler", 1)],
                "ns=2;i=1": [("ns=2;s=Temp", "Temp", 2), ("ns=2;s=Setpoint", "Setpoint", 2), ("ns=2;s=Run", "Run", 2),
                             ("ns=2;s=Fan", "FanRpm", 2), ("ns=2;s=Label", "Label", 2)]}
    return FakeServer(values, {"ns=2;s=Setpoint", "ns=2;s=Run", "ns=2;s=Fan"}, children)


class LLM:
    model = "none"


class OpcUaTest(unittest.TestCase):
    def test_node_ids(self):
        for t in ("i=2258", "ns=2;s=Boiler.Temp", "ns=3;i=70000", "ns=1;g=09087e75-8e5e-499b-954f-f2a9603db28a"):
            n = opcua.parse_node(t)
            self.assertEqual(opcua.node_text(n), t)
            self.assertEqual(R(bytes(W().nodeid(n).b)).nodeid(), n)
        with self.assertRaises(ValueError):
            opcua.parse_node("Boiler.Temp")

    def test_client_read_write(self):
        srv = boiler()
        c = opcua.Client(srv.url, 3).connect()
        got = c.read(["ns=2;s=Temp", "ns=2;s=Run", "ns=2;s=Missing"])
        self.assertEqual([(v, t) for v, t, _ in got[:2]], [(81.5, 11), (False, 1)])
        self.assertEqual(opcua.status_text(got[2][2]), "BadNodeIdUnknown")
        self.assertEqual(c.write([("ns=2;s=Setpoint", 11, 70.0), ("ns=2;s=Temp", 11, 1.0)]), [0, 0x803B0000])
        c.close()

    def test_adapter_under_device_checks(self):
        srv = boiler()
        spec = {"name": "boiler", "model": "x", "status_function": "status",
                "functions": [{"name": "status", "safety": "read"},
                              {"name": "set_temp", "safety": "act",
                               "parameters": {"type": "object", "required": ["celsius"],
                                              "properties": {"celsius": {"type": "number", "minimum": 20, "maximum": 90}}},
                               "requires": [{"rule": "temp_c < 95"}]},
                              {"name": "fan", "safety": "act", "parameters": {"type": "object", "properties": {"rpm": {"type": "number"}}}},
                              {"name": "label", "safety": "act"}],
                "adapter": {"type": "opcua", "url": srv.url, "functions": {
                    "status": {"read": {"temp_c": "ns=2;s=Temp", "running": "ns=2;s=Run", "gone": "ns=2;s=Missing"}},
                    "set_temp": {"writes": [{"write": "ns=2;s=Setpoint", "value": "celsius"}, {"write": "ns=2;s=Run", "value": True}]},
                    "fan": {"write": "ns=2;s=Fan", "value": "rpm"},
                    "label": {"write": "ns=2;s=Label", "value": "x"}}}}
        from korvena_edge.adapters import make_adapter
        dev = Device(spec, HERE)
        rt = Runtime(dev, make_adapter(dev), LLM())
        self.assertEqual(rt.status(), {"temp_c": 81.5, "running": False, "gone": None})
        self.assertEqual(rt.execute("set_temp", {"celsius": 75})[1], "ok")
        self.assertEqual(srv.writes, [("ns=2;s=Setpoint", 75.0), ("ns=2;s=Run", True)])
        self.assertEqual(rt.execute("set_temp", {"celsius": 99})[1], "blocked")  # out of range
        self.assertEqual(len(srv.writes), 2)
        srv.values["ns=2;s=Temp"] = (11, 97.0)
        self.assertEqual(rt.execute("set_temp", {"celsius": 50})[1], "blocked")
        self.assertEqual(rt.execute("fan", {"rpm": 900})[1], "ok")          # Int16 keeps its type
        self.assertEqual(srv.values["ns=2;s=Fan"], (4, 900))
        text, outcome = rt.execute("fan", {"rpm": 40000})                  # does not fit an Int16
        self.assertEqual(outcome, "device_error")
        self.assertIn("does not fit", text)
        self.assertIn("BadNotWritable", rt.execute("label", {})[0])

    def test_browse_draft(self):
        srv = boiler()
        c = opcua.Client(srv.url, 3).connect()
        spec = opcua.browse_spec(c)
        c.close()
        self.assertEqual(sorted(spec["adapter"]["functions"]["get_status"]["read"]),
                         ["fanrpm", "label", "run", "setpoint", "temp"])
        safety = {f["name"]: f["safety"] for f in spec["functions"]}
        self.assertEqual(safety, {"get_status": "read", "set_setpoint": "confirm", "set_run": "confirm",
                                  "set_fanrpm": "confirm"})
        Device(spec, HERE)  # the draft is a valid device.json

    def test_nodeset_and_aas(self):
        xml = """<UANodeSet xmlns="http://opcfoundation.org/UA/2011/03/UANodeSet.xsd">
          <Aliases><Alias Alias="Double">i=11</Alias></Aliases>
          <UAObject NodeId="ns=1;i=1" BrowseName="1:Press"/>
          <UAVariable NodeId="ns=1;i=2" BrowseName="1:Pressure" DataType="Double" AccessLevel="1"/>
          <UAVariable NodeId="ns=1;i=3" BrowseName="1:Target Pressure" DataType="Double" AccessLevel="3">
            <Description>Pressure setpoint in bar</Description></UAVariable>
          <UAVariable NodeId="ns=1;i=4" BrowseName="EURange" ParentNodeId="ns=1;i=3" DataType="i=884">
            <Value><ExtensionObject><Body><Range><Low>0</Low><High>250</High></Range></Body></ExtensionObject></Value>
          </UAVariable>
          <UAVariable NodeId="ns=1;i=5" BrowseName="1:Mode" DataType="i=6" AccessLevel="3"/>
        </UANodeSet>"""
        spec = opcua.nodeset_spec(xml, "opc.tcp://press:4840")
        fns = {f["name"]: f for f in spec["functions"]}
        self.assertEqual(fns["set_target_pressure"]["safety"], "act")
        self.assertEqual(fns["set_target_pressure"]["parameters"]["properties"]["value"],
                         {"type": "number", "minimum": 0.0, "maximum": 250.0})
        self.assertEqual(fns["set_mode"]["safety"], "confirm")
        self.assertEqual(spec["adapter"]["functions"]["get_status"]["read"],
                         {"pressure": "ns=1;i=2", "target_pressure": "ns=1;i=3", "mode": "ns=1;i=5"})
        Device(spec, HERE)
        aas = {"submodels": [{"idShort": "Nameplate", "submodelElements": [
            {"modelType": "MultiLanguageProperty", "idShort": "ManufacturerProductDesignation",
             "value": [{"language": "de", "text": "Presse"}, {"language": "en", "text": "Hydraulic press HP-200"}]},
            {"modelType": "Property", "idShort": "SerialNumber", "value": "SN-42"},
            {"modelType": "SubmodelElementCollection", "idShort": "Limits", "value": [
                {"modelType": "Property", "idShort": "MaxPressure_bar", "value": "250"}]}]}]}
        got = opcua.aas_notes(aas)
        self.assertEqual(got["name"], "Hydraulic press HP-200")
        self.assertIn("Nameplate / Limits / MaxPressure_bar: 250", got["notes"])

    def test_discover_cli(self):
        srv = boiler()
        out = os.path.join(tempfile.mkdtemp(), "device.json")
        from korvena_edge import discover
        import argparse
        spec = discover.run(argparse.Namespace(protocol="opcua", url=srv.url, file=None, aas=None, timeout=1.0),
                            say=lambda *a: None)
        self.assertEqual(spec["adapter"]["url"], srv.url)
        self.assertIn("5 values", discover.summary(spec))
        _ = out


if __name__ == "__main__":
    unittest.main()
