"""MQTT adapter against a small in-process broker (no Mosquitto needed).
python3 -m unittest discover -s tests   (from the edge/ folder)
"""
import json
import os
import socket
import struct
import sys
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from korvena_edge.adapters import DeviceCallError, MqttAdapter, make_adapter  # noqa: E402
from korvena_edge.agent import Runtime  # noqa: E402
from korvena_edge.device import Device  # noqa: E402


def _rl(n):
    out = b""
    while True:
        b, n = n % 128, n // 128
        out += bytes([b | (0x80 if n else 0)])
        if not n:
            return out


def _s(v):
    v = v.encode() if isinstance(v, str) else v
    return struct.pack(">H", len(v)) + v


class FakeBroker:
    """Enough of MQTT 3.1.1 for the adapter: connect, subscribe, publish (QoS 0/1, retained), ping.
    A fake garden controller answers valve commands; valve 4 is stuck and never reports."""
    def __init__(self, password=None):
        self.srv = socket.create_server(("127.0.0.1", 0))
        self.port = self.srv.getsockname()[1]
        self.password = password
        self.retained, self.subs, self.got = {}, {}, []
        self.lock = threading.Lock()
        self.clients = []
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self):
        self.srv.close()
        for c in list(self.clients):
            try:
                c.close()
            except OSError:
                pass

    def drop_clients(self):
        for c in list(self.clients):
            try:
                c.shutdown(socket.SHUT_RDWR)
                c.close()
            except OSError:
                pass

    def _accept(self):
        while True:
            try:
                c, _ = self.srv.accept()
            except OSError:
                return
            self.clients.append(c)
            threading.Thread(target=self._client, args=(c,), daemon=True).start()

    @staticmethod
    def _recv(c, n):
        d = b""
        while len(d) < n:
            x = c.recv(n - len(d))
            if not x:
                raise OSError("closed")
            d += x
        return d

    def _client(self, c):
        try:
            while True:
                head = self._recv(c, 1)[0]
                n, mult = 0, 1
                while True:
                    b = self._recv(c, 1)[0]
                    n += (b & 0x7F) * mult
                    mult *= 128
                    if not b & 0x80:
                        break
                data = self._recv(c, n) if n else b""
                kind = head >> 4
                if kind == 1:
                    flags = data[7]
                    rest = data[10:]
                    fields = []
                    while rest:
                        ln = struct.unpack(">H", rest[:2])[0]
                        fields.append(rest[2:2 + ln])
                        rest = rest[2 + ln:]
                    pw = fields[2].decode() if flags & 0x40 and len(fields) > 2 else None
                    ok = self.password is None or pw == self.password
                    c.sendall(bytes([0x20, 2, 0, 0 if ok else 4]))
                    if not ok:
                        c.close()
                        return
                elif kind == 8:
                    pid, rest, topics = data[:2], data[2:], []
                    while rest:
                        ln = struct.unpack(">H", rest[:2])[0]
                        topics.append(rest[2:2 + ln].decode())
                        rest = rest[3 + ln:]
                    c.sendall(bytes([0x90, 2 + len(topics)]) + pid + b"\x00" * len(topics))
                    with self.lock:
                        for t in topics:
                            self.subs.setdefault(t, []).append(c)
                        ret = [(t, self.retained[t]) for t in topics if t in self.retained]
                        if "#" in topics:
                            ret = list(self.retained.items())
                    for t, p in ret:
                        self._deliver_to(c, t, p, retain=True)
                elif kind == 3:
                    tl = struct.unpack(">H", data[:2])[0]
                    topic, rest = data[2:2 + tl].decode(), data[2 + tl:]
                    qos = (head >> 1) & 3
                    if qos:
                        c.sendall(b"\x40\x02" + rest[:2])
                        rest = rest[2:]
                    self.got.append((topic, rest))
                    self.publish(topic, rest, retain=bool(head & 1))
                    self.machine(topic, rest)
                elif kind == 12:
                    c.sendall(b"\xd0\x00")
                elif kind == 14:
                    c.close()
                    return
        except OSError:
            return

    def _deliver_to(self, c, topic, payload, retain=False):
        body = _s(topic) + payload
        try:
            c.sendall(bytes([0x30 | (1 if retain else 0)]) + _rl(len(body)) + body)
        except OSError:
            pass

    def publish(self, topic, payload, retain=True):
        payload = payload.encode() if isinstance(payload, str) else payload
        with self.lock:
            if retain:
                self.retained[topic] = payload
            subs = list(self.subs.get(topic, [])) + list(self.subs.get("#", []))
        for c in subs:
            self._deliver_to(c, topic, payload)

    def machine(self, topic, payload):
        parts = topic.split("/")
        if len(parts) == 4 and parts[:2] == ["garden", "valve"] and parts[3] == "set" and parts[2] != "4":
            self.publish(f"garden/valve/{parts[2]}/state", payload)
            self.publish("garden/pump/state", "ON" if payload == b"ON" else "OFF")
        if topic == "drive/speed/set":
            self.publish("drive/status", json.dumps({"rpm": json.loads(payload)["rpm"], "fault": None}))


FUNCS = {
    "water_zone": {"topic": "garden/valve/{zone}/set", "payload": "ON",
                   "confirm": {"topic": "garden/valve/{zone}/state", "equals": True, "timeout_s": 0.6}},
    "set_speed": {"topic": "drive/speed/set", "payload": {"rpm": "{rpm}", "ramp": "slow"}},
    "read_env": {"read": "garden/env", "key": "temperature"},
}
STATUS = {"topic": "drive/status",
          "fields": {"tank_l": "garden/tank/level", "pump_on": "garden/pump/state",
                     "temp_c": {"topic": "garden/env", "key": "temperature", "scale": 1}}}


class MqttTest(unittest.TestCase):
    def setUp(self):
        self.b = FakeBroker()
        self.addCleanup(self.b.close)
        self.b.publish("garden/tank/level", "182.5")
        self.b.publish("garden/pump/state", "OFF")
        self.b.publish("garden/env", json.dumps({"temperature": 21.4, "humidity": 55}))
        self.b.publish("drive/status", json.dumps({"rpm": 0, "fault": None}))

    def adapter(self, **kw):
        a = MqttAdapter("127.0.0.1", self.b.port, status=STATUS, functions=FUNCS, status_function="get_status",
                        timeout_s=2, **kw)
        self.addCleanup(a.close)
        return a

    def test_status_from_retained_topics(self):
        a = self.adapter()
        self.assertEqual(a.call("get_status", {}),
                         {"rpm": 0, "fault": None, "tank_l": 182.5, "pump_on": False, "temp_c": 21.4})
        self.assertEqual(a.call("read_env", {}), 21.4)

    def test_act_waits_for_the_machine_to_confirm(self):
        a = self.adapter()
        self.assertEqual(a.call("water_zone", {"zone": 2}), "ok")
        self.assertIn(("garden/valve/2/set", b"ON"), self.b.got)
        time.sleep(0.1)
        self.assertTrue(a.call("get_status", {})["pump_on"])
        with self.assertRaisesRegex(DeviceCallError, "did not confirm"):
            a.call("water_zone", {"zone": 4})          # the stuck valve: the AI is told it failed

    def test_typed_payload_and_topic_injection(self):
        a = self.adapter()
        a.call("set_speed", {"rpm": 1200})
        self.assertEqual(json.loads(self.b.got[-1][1]), {"rpm": 1200, "ramp": "slow"})
        with self.assertRaisesRegex(DeviceCallError, "cannot go into an MQTT topic"):
            a.call("water_zone", {"zone": "1/#"})
        with self.assertRaisesRegex(DeviceCallError, "no MQTT mapping"):
            a.call("drain_everything", {})

    def test_password_from_environment(self):
        self.b.password = "s3cret"
        os.environ["KVN_TEST_MQTT_PW"] = "wrong"
        self.addCleanup(os.environ.pop, "KVN_TEST_MQTT_PW", None)
        a = MqttAdapter("127.0.0.1", self.b.port, status=STATUS, status_function="get_status",
                        username="korvena", password_env="KVN_TEST_MQTT_PW", timeout_s=1)
        self.addCleanup(a.close)
        with self.assertRaisesRegex(DeviceCallError, "wrong username or password"):
            a.call("get_status", {})
        os.environ["KVN_TEST_MQTT_PW"] = "s3cret"
        ok = MqttAdapter("127.0.0.1", self.b.port, status=STATUS, status_function="get_status",
                         username="korvena", password_env="KVN_TEST_MQTT_PW", timeout_s=2)
        self.addCleanup(ok.close)
        self.assertEqual(ok.call("get_status", {})["tank_l"], 182.5)
        with self.assertRaisesRegex(ValueError, "environment variable"):
            MqttAdapter("127.0.0.1", self.b.port, password_env="KVN_NOT_SET_ANYWHERE")

    def test_stale_status_fails(self):
        a = self.adapter(stale_s=0.3)
        a.call("get_status", {})
        time.sleep(0.5)
        with self.assertRaisesRegex(DeviceCallError, "no fresh status"):
            a.call("get_status", {})

    def test_reconnects_after_the_broker_drops_it(self):
        a = self.adapter()
        a.call("get_status", {})
        self.b.drop_clients()
        time.sleep(0.2)
        self.b.publish("garden/tank/level", "150")
        deadline = time.time() + 6
        while time.time() < deadline:
            try:
                if a.call("get_status", {})["tank_l"] == 150:
                    break
            except DeviceCallError:
                pass
            time.sleep(0.2)
        self.assertEqual(a.call("get_status", {})["tank_l"], 150)

    def test_through_the_runtime(self):
        spec = {"name": "garden", "model": "x", "status_function": "get_status",
                "functions": [{"name": "get_status", "safety": "read", "description": "status"},
                              {"name": "water_zone", "safety": "act", "description": "water",
                               "parameters": {"type": "object", "required": ["zone"],
                                              "properties": {"zone": {"type": "integer", "minimum": 1, "maximum": 3}}}}],
                "adapter": {"type": "mqtt", "host": "127.0.0.1", "port": self.b.port, "timeout_s": 2,
                            "status": STATUS, "functions": FUNCS}}
        dev = Device(spec, HERE)
        ad = make_adapter(dev)
        self.addCleanup(ad.close)
        rt = Runtime(dev, ad, None)
        self.assertEqual(rt.execute("water_zone", {"zone": 3})[1], "ok")
        self.assertEqual(rt.execute("water_zone", {"zone": 9})[1], "blocked")   # safety layer first
        self.assertNotIn(("garden/valve/9/set", b"ON"), self.b.got)


if __name__ == "__main__":
    unittest.main()
