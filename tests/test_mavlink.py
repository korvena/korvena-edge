"""MAVLink drone adapter against a small fake ArduCopter over TCP (no pymavlink, no SITL needed)."""
import os
import socket
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from korvena_edge import mavlink  # noqa: E402
from korvena_edge.adapters import DeviceCallError  # noqa: E402


class FakeCopter:
    """Streams position, battery and GPS; answers COMMAND_LONG like ArduCopter does."""
    def __init__(self, refuse_arm=False):
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(1)
        self.port = self.srv.getsockname()[1]
        self.mode, self.armed, self.alt, self.north, self.east = 0, False, 0.0, 0.0, 0.0
        self.fix, self.battery, self.quiet, self.no_position = 3, 80, False, False
        self.refuse_arm, self.commands, self.targets, self.seq = refuse_arm, [], [], 0
        self.stop = threading.Event()
        threading.Thread(target=self._serve, daemon=True).start()

    def _send(self, conn, name, **v):
        self.seq += 1
        conn.sendall(mavlink.encode(name, self.seq, 1, 1, **v))

    def _serve(self):
        conn, _ = self.srv.accept()
        conn.settimeout(0.05)
        parser = mavlink.Parser()
        while not self.stop.is_set():
            if not self.quiet:
                self._send(conn, "HEARTBEAT", type=2, autopilot=3, base_mode=(128 if self.armed else 0) | 1,
                           custom_mode=self.mode, system_status=4, mavlink_version=3)
                if not self.no_position:
                    self._send(conn, "GLOBAL_POSITION_INT", relative_alt=int(self.alt * 1000))
                    self._send(conn, "LOCAL_POSITION_NED", x=self.north, y=self.east, z=-self.alt)
                self._send(conn, "SYS_STATUS", health=mavlink.PREARM_OK, battery_remaining=self.battery)
                self._send(conn, "GPS_RAW_INT", fix_type=self.fix)
                self._send(conn, "WIND", speed=2.5)
            try:
                data = conn.recv(4096)
            except socket.timeout:
                data = b""
            except OSError:
                return
            for name, _s, _c, v in parser.feed(data):
                if name == "COMMAND_LONG":
                    self.commands.append((v["command"], v["param1"], v["param2"], v["param7"]))
                    result = 0
                    if v["command"] == mavlink.CMD_SET_MODE:
                        self.mode = int(v["param2"])
                    elif v["command"] == mavlink.CMD_ARM:
                        if self.refuse_arm and v["param1"] == 1:
                            self._send(conn, "STATUSTEXT", severity=2, text=b"PreArm: Need 3D Fix")
                            result = 4
                        else:
                            self.armed = v["param1"] == 1
                    elif v["command"] == mavlink.CMD_TAKEOFF:
                        self.alt = 1.0
                    self._send(conn, "COMMAND_ACK", command=v["command"], result=result)
                elif name == "SET_POSITION_TARGET_LOCAL_NED":
                    self.targets.append((round(v["x"], 1), round(v["y"], 1), round(-v["z"], 1)))
            time.sleep(0.05)


class MavlinkTest(unittest.TestCase):
    def setUp(self):
        self.fc = FakeCopter()

    def tearDown(self):
        self.fc.stop.set()
        if hasattr(self, "ad"):
            self.ad.close()

    def adapter(self, **kw):
        self.ad = mavlink.MavlinkAdapter(f"tcp:127.0.0.1:{self.fc.port}", status_function="read_status", timeout_s=2,
                                         stale_s=1, **kw)
        return self.ad

    def test_encode_matches_reference_frame(self):
        # COMMAND_LONG arm, seq 4, from 255/190 to 1/1, as pymavlink packs it
        ref = "fd20000004ffbe4c00000000803f00000000000000000000000000000000000000000000000090010101376d"
        got = mavlink.encode("COMMAND_LONG", 4, 255, 190, command=400, param1=1.0, target_system=1, target_component=1)
        self.assertEqual(got.hex(), ref)
        self.assertEqual(mavlink.Parser().feed(b"\x00junk" + got)[0][3]["command"], 400)

    def test_bad_checksum_is_skipped(self):
        f = bytearray(mavlink.encode("HEARTBEAT", 1, 1, 1, type=2, autopilot=3))
        f[-1] ^= 0xFF
        good = mavlink.encode("WIND", 2, 1, 1, speed=3.0)
        out = mavlink.Parser().feed(bytes(f) + good)
        self.assertEqual([m[0] for m in out], ["WIND"])

    def test_status_and_mission(self):
        ad = self.adapter(mission={"x_m": 10, "y_m": 5, "hover_s": 0})
        st = ad.call("read_status", {})
        self.assertFalse(st["armed"])
        self.assertFalse(st["flying"])
        self.assertTrue(st["gps_ok"])
        self.assertTrue(st["ready"])
        self.assertEqual(st["battery_pct"], 80)
        self.assertEqual(st["wind_ms"], 2.5)
        self.assertEqual((st["mission_x"], st["mission_y"], st["at_mission"]), (10, 5, False))
        self.fc.armed, self.fc.mode, self.fc.alt, self.fc.east, self.fc.north = True, 4, 30.0, 10.0, 5.0
        time.sleep(0.4)
        st = ad.status()
        self.assertTrue(st["flying"])
        self.assertEqual((st["x_m"], st["y_m"], st["altitude_m"]), (10.0, 5.0, 30.0))
        self.assertTrue(st["at_mission"])
        self.assertTrue(ad.status()["visited"])

    def test_arm_takeoff_goto(self):
        ad = self.adapter()
        ad.call("arm", {})
        self.assertEqual(self.fc.mode, 4)
        self.assertTrue(self.fc.armed)
        ad.call("takeoff", {"altitude_m": 30})
        self.assertIn((22, 0.0, 0.0, 30.0), self.fc.commands)
        self.fc.alt = 30.0
        time.sleep(0.3)
        ad.call("goto", {"x_m": 40, "y_m": -20})
        time.sleep(0.3)
        self.assertEqual(self.fc.targets[-1], (-20.0, 40.0, 30.0))  # north, east, altitude
        self.assertTrue(ad.status()["moving"])  # far from the target
        ad.call("return_home", {})
        time.sleep(0.3)
        self.assertEqual(self.fc.targets[-1], (0.0, 0.0, 30.0))

    def test_refusal_carries_the_autopilot_reason(self):
        self.fc.refuse_arm = True
        ad = self.adapter()
        with self.assertRaises(DeviceCallError) as e:
            ad.call("arm", {})
        self.assertIn("Need 3D Fix", str(e.exception))

    def test_pilot_or_failsafe_mode_is_not_overridden(self):
        ad = self.adapter()
        ad.call("arm", {})
        self.fc.alt = 20.0
        self.fc.mode = 9  # the autopilot landed on its own (e.g. GPS failsafe)
        time.sleep(0.3)
        with self.assertRaises(DeviceCallError) as e:
            ad.call("goto", {"x_m": 5, "y_m": 5})
        self.assertIn("does not take control back", str(e.exception))
        self.assertNotEqual(self.fc.mode, 4)
        ad.call("land", {})  # making it safer is always allowed
        self.assertEqual(self.fc.mode, 9)

    def test_emergency_stop_lands_never_disarms_in_the_air(self):
        ad = self.adapter()
        ad.call("arm", {})
        self.fc.alt = 20.0
        time.sleep(0.3)
        ad.call("emergency_stop", {})
        self.assertEqual(self.fc.mode, 9)
        self.assertTrue(self.fc.armed)
        self.assertTrue(ad.status()["estop"])

    def test_no_position_is_unknown_not_a_lost_link(self):
        ad = self.adapter()
        ad.call("arm", {})
        self.fc.alt = 20.0
        time.sleep(0.3)
        self.fc.fix, self.fc.no_position = 0, True
        time.sleep(1.3)
        st = ad.status()
        self.assertFalse(st["gps_ok"])
        self.assertIsNone(st["x_m"])
        self.assertTrue(st["flying"])
        self.assertTrue(st["moving"])  # unknown motion counts as moving
        with self.assertRaises(DeviceCallError) as e:
            ad.call("goto", {"x_m": 1, "y_m": 1})
        self.assertIn("no position estimate", str(e.exception))
        ad.call("land", {})
        self.assertEqual(self.fc.mode, 9)

    def test_lost_link_fails_the_status(self):
        ad = self.adapter()
        ad.status()
        self.fc.quiet = True
        time.sleep(1.3)
        with self.assertRaises(DeviceCallError):
            ad.status()

    def test_function_mapping(self):
        with self.assertRaises(ValueError):
            mavlink.MavlinkAdapter("tcp:127.0.0.1:1", functions={"fly": "teleport"}).close()
        with self.assertRaises(ValueError):
            mavlink.MavlinkAdapter("ws://x").close()


if __name__ == "__main__":
    unittest.main()
