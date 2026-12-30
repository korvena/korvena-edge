"""ROS 2 adapter against a small in-process rosbridge (WebSocket + rosbridge JSON protocol).
python3 -m unittest discover -s tests   (from the edge/ folder)
"""
import base64
import hashlib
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

from korvena_edge.adapters import DeviceCallError, Ros2Adapter, make_adapter  # noqa: E402
from korvena_edge.agent import Runtime  # noqa: E402
from korvena_edge.device import Device  # noqa: E402


class FakeRosbridge:
    """A robot behind rosbridge: /odom moves with /cmd_vel, /battery_state, services /dock and /lift."""
    def __init__(self):
        self.srv = socket.create_server(("127.0.0.1", 0))
        self.port = self.srv.getsockname()[1]
        self.x, self.battery, self.pub = 0.0, 0.82, []
        self.quiet = False
        self.conns = []
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self):
        self.srv.close()
        for c in self.conns:
            try:
                c.close()
            except OSError:
                pass

    def _accept(self):
        while True:
            try:
                c, _ = self.srv.accept()
            except OSError:
                return
            self.conns.append(c)
            threading.Thread(target=self._client, args=(c,), daemon=True).start()

    @staticmethod
    def _send(c, obj, ping=False):
        data = json.dumps(obj).encode()
        n = len(data)
        head = bytes([0x81]) + (bytes([n]) if n < 126 else bytes([126]) + struct.pack(">H", n))
        if ping:
            c.sendall(b"\x89\x02hi")
        c.sendall(head + data)

    def _client(self, c):
        buf = b""
        try:
            while b"\r\n\r\n" not in buf:
                buf += c.recv(1024)
            head, buf = buf.split(b"\r\n\r\n", 1)
            key = [ln.split(b":", 1)[1].strip() for ln in head.split(b"\r\n") if ln.lower().startswith(b"sec-websocket-key")][0]
            acc = base64.b64encode(hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest())
            c.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: " + acc + b"\r\n\r\n")
            subs = set()

            def recv(n):
                nonlocal buf
                while len(buf) < n:
                    x = c.recv(65536)
                    if not x:
                        raise OSError("closed")
                    buf += x
                d, buf = buf[:n], buf[n:]
                return d

            def tick():
                while True:
                    time.sleep(0.05)
                    if self.quiet:
                        continue
                    try:
                        if "/odom" in subs:
                            self._send(c, {"op": "publish", "topic": "/odom", "msg": {"pose": {"pose": {"position": {"x": self.x, "y": 0}}}}})
                        if "/battery_state" in subs:
                            self._send(c, {"op": "publish", "topic": "/battery_state", "msg": {"percentage": self.battery}})
                    except OSError:
                        return
            threading.Thread(target=tick, daemon=True).start()
            first = True
            while True:
                b0, b1 = recv(2)
                n = b1 & 0x7F
                if n == 126:
                    n = struct.unpack(">H", recv(2))[0]
                mask = recv(4)
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(recv(n)))
                if b0 & 0x0F == 8:
                    return
                if b0 & 0x0F == 10:
                    continue
                m = json.loads(data)
                op = m["op"]
                if op == "subscribe":
                    subs.add(m["topic"])
                elif op == "publish":
                    self.pub.append((m["topic"], m["msg"]))
                    if m["topic"] == "/cmd_vel":
                        self.x += m["msg"]["linear"]["x"]
                elif op == "call_service":
                    if m["service"] == "/dock":
                        vals, ok = {"success": True, "message": "docked"}, True
                    elif m["service"] == "/rosapi/topics":
                        vals, ok = {"topics": ["/odom", "/battery_state", "/cmd_vel", "/rosout", "/front/range"],
                                    "types": ["nav_msgs/msg/Odometry", "sensor_msgs/msg/BatteryState",
                                              "geometry_msgs/msg/Twist", "rcl_interfaces/msg/Log", "sensor_msgs/Range"]}, True
                    elif m["service"] == "/rosapi/services":
                        vals, ok = {"services": ["/dock", "/rosapi/topics", "/nav/get_parameters", "/reset_odom"]}, True
                    elif m["service"] == "/rosapi/service_type":
                        vals, ok = {"type": {"/dock": "std_srvs/srv/Trigger", "/reset_odom": "std_srvs/srv/Empty"}.get(m["args"]["service"], "x/srv/Y")}, True
                    elif m["service"] == "/lift":
                        vals, ok = {"success": False, "message": "load too heavy"}, True
                    else:
                        vals, ok = "Service does not exist", False
                    self._send(c, {"op": "service_response", "id": m["id"], "service": m["service"], "values": vals, "result": ok}, ping=first)
                    first = False
        except OSError:
            return


STATUS = {"x_m": {"topic": "/odom", "type": "nav_msgs/msg/Odometry", "path": "pose.pose.position.x"},
          "battery_pct": {"topic": "/battery_state", "type": "sensor_msgs/msg/BatteryState", "path": "percentage", "scale": 100}}
FUNCS = {"drive": {"topic": "/cmd_vel", "type": "geometry_msgs/msg/Twist",
                   "msg": {"linear": {"x": "{speed}", "y": 0, "z": 0}, "angular": {"x": 0, "y": 0, "z": "{turn}"}}},
         "dock": {"service": "/dock", "type": "std_srvs/srv/Trigger"},
         "lift": {"service": "/lift", "type": "std_srvs/srv/Trigger"},
         "ghost": {"service": "/ghost", "timeout_s": 1}}


class Ros2Test(unittest.TestCase):
    def setUp(self):
        self.r = FakeRosbridge()
        self.addCleanup(self.r.close)
        self.a = Ros2Adapter(f"ws://127.0.0.1:{self.r.port}", STATUS, FUNCS, "get_status", timeout_s=2, stale_s=0.4, throttle_ms=0)
        self.addCleanup(self.a.close)

    def test_status_topics(self):
        self.assertEqual(self.a.call("get_status", {}), {"x_m": 0.0, "battery_pct": 82.0})

    def test_publish_and_services(self):
        self.assertEqual(self.a.call("drive", {"speed": 0.5, "turn": -0.1}), "ok")
        time.sleep(0.2)
        self.assertEqual(self.r.pub[-1], ("/cmd_vel", {"linear": {"x": 0.5, "y": 0, "z": 0}, "angular": {"x": 0, "y": 0, "z": -0.1}}))
        self.assertEqual(self.a.call("get_status", {})["x_m"], 0.5)
        self.assertEqual(self.a.call("dock", {}), {"success": True, "message": "docked"})
        with self.assertRaisesRegex(DeviceCallError, "load too heavy"):
            self.a.call("lift", {})
        with self.assertRaisesRegex(DeviceCallError, "failed"):
            self.a.call("ghost", {})
        with self.assertRaisesRegex(DeviceCallError, "needs the argument speed"):
            self.a.call("drive", {"turn": 0})

    def test_stale_topic_fails(self):
        self.a.call("get_status", {})
        self.r.quiet = True
        time.sleep(0.6)
        with self.assertRaisesRegex(DeviceCallError, "no message for over"):
            self.a.call("get_status", {})

    def test_unreachable(self):
        a = Ros2Adapter("ws://127.0.0.1:1", STATUS, FUNCS, "get_status", timeout_s=0.5)
        self.addCleanup(a.close)
        with self.assertRaisesRegex(DeviceCallError, "could not reach rosbridge"):
            a.call("get_status", {})
        with self.assertRaisesRegex(ValueError, "ws://"):
            Ros2Adapter("http://x", {}, {})

    def test_through_the_runtime(self):
        spec = {"name": "rover", "model": "x", "status_function": "get_status",
                "functions": [{"name": "get_status", "safety": "read", "description": "status"},
                              {"name": "drive", "safety": "act", "description": "drive",
                               "parameters": {"type": "object", "required": ["speed", "turn"],
                                              "properties": {"speed": {"type": "number", "minimum": -0.5, "maximum": 0.5},
                                                             "turn": {"type": "number", "minimum": -1, "maximum": 1}}}}],
                "adapter": {"type": "ros2", "url": f"ws://127.0.0.1:{self.r.port}", "timeout_s": 2,
                            "status": STATUS, "functions": FUNCS}}
        dev = Device(spec, HERE)
        ad = make_adapter(dev)
        self.addCleanup(ad.close)
        rt = Runtime(dev, ad, None)
        self.assertEqual(rt.execute("drive", {"speed": 0.3, "turn": 0})[1], "ok")
        self.assertEqual(rt.execute("drive", {"speed": 3, "turn": 0})[1], "blocked")   # over the limit: never sent
        time.sleep(0.1)
        self.assertNotIn(3, [m["linear"]["x"] for t, m in self.r.pub if t == "/cmd_vel"])


if __name__ == "__main__":
    unittest.main()
