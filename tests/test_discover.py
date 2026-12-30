"""Machine discovery against fake machines: Modbus TCP and RTU, CAN, MQTT (with Home Assistant
discovery messages) and ROS 2 through rosbridge. python3 -m unittest discover -s tests
"""
import json
import os
import socket
import socketserver
import struct
import sys
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

from korvena_edge import discover  # noqa: E402
from korvena_edge.adapters import ModbusAdapter, ModbusRtuAdapter, make_adapter  # noqa: E402
from korvena_edge.device import Device  # noqa: E402
from test_adapters import FakeRtu, serve  # noqa: E402
from test_mqtt import FakeBroker  # noqa: E402
from test_ros2 import FakeRosbridge  # noqa: E402


class SparsePlc(socketserver.BaseRequestHandler):
    """Unit 1: coils 0-15, holding 0-9 and 100-104, inputs 0-3, no discrete inputs. Other units never answer.
    Input 0 counts up on every read, input 1 is a signed temperature, holding 2 flips when the operator acts."""
    state = {"count": 0, "hr2": 0}

    def handle(self):
        s = self.request
        while True:
            head = s.recv(7)
            if len(head) < 7:
                return
            tid, _, length, unit = struct.unpack(">HHHB", head)
            pdu = s.recv(length - 1)
            if unit != 1:
                continue
            fc = pdu[0]
            addr, n = struct.unpack(">HH", pdu[1:5])
            valid = {1: set(range(16)), 3: set(range(10)) | set(range(100, 105)), 4: set(range(4))}.get(fc)
            if valid is None:
                out = bytes([fc | 0x80, 1])
            elif not set(range(addr, addr + n)) <= valid:
                out = bytes([fc | 0x80, 2])
            elif fc == 1:
                bits = sum(1 << i for i in range(n) if (addr + i) in (0, 3))
                out = bytes([fc, (n + 7) // 8]) + bits.to_bytes((n + 7) // 8, "little")
            else:
                def reg(a):
                    if fc == 4 and a == 0:
                        self.state["count"] += 1
                        return self.state["count"]
                    if fc == 4 and a == 1:
                        return 0x10000 - 5
                    if fc == 3 and a == 2:
                        return self.state["hr2"]
                    return 1000 + a
                out = bytes([fc, 2 * n]) + struct.pack(f">{n}H", *[reg(a) for a in range(addr, addr + n)])
            s.sendall(struct.pack(">HHHB", tid, 0, len(out) + 1, unit) + out)


class ModbusDiscoverTest(unittest.TestCase):
    def setUp(self):
        self.srv = serve(SparsePlc)
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.port = self.srv.server_address[1]

    def test_scan_and_draft(self):
        ad = ModbusAdapter("127.0.0.1", self.port, timeout_s=0.3)
        self.addCleanup(ad.close)
        found = discover.scan_modbus(ad, [2, 1], 0, 200)
        self.assertEqual(list(found), [1])                                       # unit 2 is silent
        self.assertEqual(sorted(found[1]["holding"]), list(range(10)) + list(range(100, 105)))
        self.assertEqual(sorted(found[1]["coil"]), list(range(16)))
        self.assertNotIn("discrete", found[1])

        def operator():
            time.sleep(0.5)
            SparsePlc.state["hr2"] = 1
        threading.Thread(target=operator, daemon=True).start()
        spec = discover.modbus_draft(ad, {"type": "modbus", "host": "127.0.0.1", "port": self.port}, found,
                                     watch_s=1.2, every_s=0.2, say=lambda *_: None)
        vals = spec["discovery"]["values"]
        self.assertEqual(vals["ir_0"]["kind"], "counter")
        self.assertEqual(vals["hr_2"]["kind"], "flag")
        self.assertEqual(vals["ir_1"]["last"], -5)
        self.assertTrue(spec["adapter"]["functions"]["get_status"]["read"]["ir_1"]["signed"])
        self.assertEqual(vals["hr_5"]["kind"], "constant")
        self.assertCountEqual(spec["discovery"]["moving"], ["ir_0", "hr_2"])

        dev = Device(spec, HERE)                                                 # the draft is a valid device.json
        live = make_adapter(dev)
        self.addCleanup(live.close)
        st = live.call("get_status", {})
        self.assertEqual((st["ir_1"], st["hr_100"], st["coil_3"], st["coil_4"]), (-5, 1100, True, False))

    def test_rtu_settings_and_scan(self):
        srv = serve(FakeRtu)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        port = f"tcp://127.0.0.1:{srv.server_address[1]}"
        self.assertEqual(discover.find_rtu_settings(port, [1, 2], say=lambda *_: None), (9600, "E", 1))
        ad = ModbusRtuAdapter(port, timeout_s=0.3)
        self.addCleanup(ad.close)
        found = discover.scan_modbus(ad, [1, 2, 3], 0, 20, tables=("holding",))
        self.assertEqual(list(found), [1])                                       # 2 has a bad checksum, 3 is silent
        self.assertEqual(len(found[1]["holding"]), 20)


class CanDiscoverTest(unittest.TestCase):
    def test_listen_and_draft(self):
        mine, bus = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.addCleanup(mine.close)
        self.addCleanup(bus.close)
        frame = struct.Struct("=IB3x8s")

        def ecu():
            for i in range(60):
                rpm = 1000 + i * 7
                body = rpm.to_bytes(2, "little") + bytes([1 if i > 30 else 0, 42])
                bus.send(frame.pack(0x181, 4, body.ljust(8, b"\0")))
                if i == 10:
                    bus.send(frame.pack(0x300, 1, b"\x01".ljust(8, b"\0")))
                time.sleep(0.01)
        threading.Thread(target=ecu, daemon=True).start()
        seen = discover.listen_can(mine, 1.0)
        spec = discover.can_draft("vcan0", seen, 1.0)
        st = spec["adapter"]["status"]["0x181"]
        self.assertEqual(st["id181_b0"], {"byte": 0, "bytes": 2})
        self.assertEqual(st["id181_b2"], {"byte": 2})
        self.assertNotIn("id181_b3", st)                                         # byte 3 never changes
        ids = spec["discovery"]["ids"]
        self.assertEqual(ids["0x181"]["fields"]["id181_b2"]["kind"], "flag")
        self.assertIn("0x300", spec["discovery"]["rare_ids"])
        Device(spec, HERE)


class MqttDiscoverTest(unittest.TestCase):
    def test_listen_and_draft(self):
        b = FakeBroker()
        self.addCleanup(b.close)
        b.publish("garden/tank/level", "182.5")
        b.publish("garden/env", json.dumps({"temperature": 21.4, "humidity": 55, "note": "ok"}))
        b.publish("garden/pump/state", "OFF")
        b.publish("homeassistant/switch/pump1/config", json.dumps(
            {"name": "Pump", "command_topic": "garden/pump/set", "state_topic": "garden/pump/state",
             "payload_on": "ON", "payload_off": "OFF"}))
        ad = discover.MqttAdapter("127.0.0.1", b.port, timeout_s=2)
        self.addCleanup(ad.close)

        def machine():
            time.sleep(0.6)
            b.publish("garden/tank/level", "181.0")
        threading.Thread(target=machine, daemon=True).start()
        hist = discover.listen_mqtt(ad, 1.5, every_s=0.1)
        spec = discover.mqtt_draft({"type": "mqtt", "host": "127.0.0.1", "port": b.port}, hist, 1.5)
        fields = spec["adapter"]["status"]["fields"]
        self.assertEqual(fields["garden_tank_level"], {"topic": "garden/tank/level"})
        self.assertEqual(fields["env_temperature"], {"topic": "garden/env", "key": "temperature"})
        self.assertIn("garden_tank_level", spec["discovery"]["moving"])
        names = [f["name"] for f in spec["functions"]]
        self.assertEqual(names, ["get_status", "pump_on", "pump_off"])
        self.assertEqual(spec["adapter"]["functions"]["pump_on"]["confirm"]["topic"], "garden/pump/state")

        dev = Device(spec, HERE)
        live = make_adapter(dev)
        self.addCleanup(live.close)
        self.assertEqual(live.call("get_status", {})["env_humidity"], 55)


class Ros2DiscoverTest(unittest.TestCase):
    def test_draft_from_rosapi(self):
        r = FakeRosbridge()
        self.addCleanup(r.close)
        url = f"ws://127.0.0.1:{r.port}"
        spec = discover.ros2_draft(url, timeout_s=2)
        st = spec["adapter"]["status"]
        self.assertEqual(st["battery_pct"]["scale"], 100)
        self.assertEqual(st["x_m"]["path"], "pose.pose.position.x")
        self.assertEqual(st["range_m"]["type"], "sensor_msgs/msg/Range")
        fns = {f["name"]: f for f in spec["functions"]}
        self.assertEqual(fns["drive"]["parameters"]["properties"]["speed"]["maximum"], 0.2)
        self.assertEqual((fns["dock"]["safety"], fns["reset_odom"]["safety"]), ("confirm", "confirm"))
        self.assertFalse(any("parameters" in n for n in spec["adapter"]["functions"]))
        spec["adapter"]["status"].pop("range_m")                                 # the fake does not publish it
        dev = Device(spec, HERE)
        live = make_adapter(dev)
        self.addCleanup(live.close)
        self.assertEqual(live.call("get_status", {})["battery_pct"], 82.0)


class BehaviourTest(unittest.TestCase):
    def test_kinds(self):
        s = lambda vals: [(i, v) for i, v in enumerate(vals)]  # noqa: E731
        self.assertEqual(discover.behaviour(s([5, 5, 5]))["kind"], "constant")
        self.assertEqual(discover.behaviour(s([0, 1, 0]))["kind"], "flag")
        self.assertEqual(discover.behaviour(s([1, 2, 3, 3]))["kind"], "counter")
        b = discover.behaviour(s([3, 9, 4]))
        self.assertEqual((b["kind"], b["min"], b["max"], b["changed_at_s"]), ("changing", 3, 9, [1, 2]))


if __name__ == "__main__":
    unittest.main()
