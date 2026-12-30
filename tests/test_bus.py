"""CAN bus adapter and RS-485 direction control, without hardware.
CAN frames go over a local socket pair (same 16-byte frames as SocketCAN); RS-485 uses a pty with
the modem-line calls recorded. python3 -m unittest discover -s tests   (from the edge/ folder)
"""
import os
import pty
import socket
import struct
import sys
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from korvena_edge import adapters  # noqa: E402
from korvena_edge.adapters import CAN_EFF_FLAG, CanAdapter, DeviceCallError, _LineIO  # noqa: E402

FRAME = struct.Struct("=IB3x8s")


class FakeEcu:
    """A motor controller on the bus: status frame 0x181 every 20 ms, commands on 0x200/0x201."""
    def __init__(self, sock):
        self.sock, self.running, self.rpm, self.temp = sock, False, 0, -5
        self.seen = []
        self.quiet = False
        self._stop = threading.Event()
        sock.settimeout(0.02)
        threading.Thread(target=self._run, daemon=True).start()

    def stop(self):
        self._stop.set()

    def _run(self):
        while not self._stop.is_set():
            try:
                cid, dlc, data = FRAME.unpack(self.sock.recv(16))
                self.seen.append((cid, data[:dlc]))
                if cid == 0x200:
                    self.running = bool(data[0])
                elif cid == 0x201:
                    self.rpm = int.from_bytes(data[:2], "little")
            except socket.timeout:
                pass
            except OSError:
                return
            if not self.quiet:
                body = self.rpm.to_bytes(2, "little") + bytes([1 if self.running else 0]) + self.temp.to_bytes(1, "little", signed=True)
                try:
                    self.sock.send(FRAME.pack(0x181, 4, body.ljust(8, b"\x00")))
                except OSError:
                    return


STATUS = {"0x181": {"rpm": {"byte": 0, "bytes": 2, "scale": 0.1}, "running": {"byte": 2, "bit": 0},
                    "temp_c": {"byte": 3, "signed": True}}}
FUNCS = {"set_speed": {"id": "0x201", "data": [{"value": "rpm", "bytes": 2, "scale": 0.1}, 1]},
         "start": {"id": "0x200", "data": [1], "confirm": {"id": "0x181", "field": "running", "equals": True, "timeout_s": 0.5}},
         "stop": {"id": "0x200", "data": [0]},
         "wake_j1939": {"id": "0x18FF0102", "data": [7]},
         "deaf": {"id": "0x300", "data": [1], "confirm": {"id": "0x181", "field": "temp_c", "equals": 99, "timeout_s": 0.3}}}


class CanTest(unittest.TestCase):
    def setUp(self):
        mine, bus = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.ecu = FakeEcu(bus)
        self.a = CanAdapter("vcan-test", STATUS, FUNCS, "get_status", timeout_s=1, stale_s=0.3, sock=mine)
        self.addCleanup(self.a.close)
        self.addCleanup(self.ecu.stop)
        self.addCleanup(bus.close)

    def test_status_decodes_fields(self):
        self.assertEqual(self.a.call("get_status", {}), {"rpm": 0.0, "running": False, "temp_c": -5})

    def test_commands_and_confirmation(self):
        self.assertEqual(self.a.call("start", {}), "ok")
        self.a.call("set_speed", {"rpm": 1500})
        time.sleep(0.1)
        st = self.a.call("get_status", {})
        self.assertEqual((st["running"], st["rpm"]), (True, 1500.0))
        self.assertIn((0x201, bytes([0x98, 0x3A, 1])), self.ecu.seen)          # 15000 little-endian, then 1
        with self.assertRaisesRegex(DeviceCallError, "did not confirm"):
            self.a.call("deaf", {})
        with self.assertRaisesRegex(DeviceCallError, "does not fit"):
            self.a.call("set_speed", {"rpm": 99999})

    def test_extended_ids(self):
        self.a.call("wake_j1939", {})
        time.sleep(0.05)
        self.assertIn((0x18FF0102 | CAN_EFF_FLAG, bytes([7])), self.ecu.seen)

    def test_silent_controller_is_reported(self):
        self.a.call("get_status", {})
        self.ecu.quiet = True
        time.sleep(0.5)
        with self.assertRaisesRegex(DeviceCallError, "no CAN frame for over"):
            self.a.call("get_status", {})

    def test_needs_socketcan(self):
        if hasattr(socket, "AF_CAN"):
            self.skipTest("this machine has SocketCAN")
        with self.assertRaisesRegex(ValueError, "SocketCAN"):
            CanAdapter("can0")


class Rs485Test(unittest.TestCase):
    def setUp(self):
        self.master, slave = pty.openpty()
        self.path = os.ttyname(slave)
        self.addCleanup(os.close, self.master)
        self.addCleanup(os.close, slave)

    def test_rts_raised_only_while_sending(self):
        calls = []
        io = _LineIO(self.path, 9600, 1, rs485="rts")
        with mock.patch("fcntl.ioctl", side_effect=lambda fd, req, arg: calls.append(req)), \
                mock.patch("termios.tcdrain", side_effect=lambda fd: calls.append("drain")):
            io.open()
            io.write(b"\x01\x03")
        io.close()
        import termios
        bis, bic = getattr(termios, "TIOCMBIS", 0x5416), getattr(termios, "TIOCMBIC", 0x5417)
        self.assertEqual(calls, [bic, bis, "drain", bic])  # listen, transmit, wait for the last bit, listen
        self.assertEqual(os.read(self.master, 2), b"\x01\x03")

    def test_inverted_transceiver(self):
        calls = []
        io = _LineIO(self.path, 9600, 1, rs485={"mode": "rts", "invert": True})
        with mock.patch("fcntl.ioctl", side_effect=lambda fd, req, arg: calls.append(req)), \
                mock.patch("termios.tcdrain"):
            io.open()
            io.write(b"x")
        io.close()
        import termios
        bis, bic = getattr(termios, "TIOCMBIS", 0x5416), getattr(termios, "TIOCMBIC", 0x5417)
        self.assertEqual(calls, [bis, bic, bis])

    def test_kernel_mode(self):
        got = []
        io = _LineIO(self.path, 9600, 1, rs485="kernel")
        with mock.patch("fcntl.ioctl", side_effect=lambda fd, req, arg: got.append((req, struct.unpack("=8I", arg)[0]))):
            io.open()
        io.close()
        self.assertEqual(got, [(adapters.TIOCSRS485, adapters.SER_RS485_ENABLED | adapters.SER_RS485_RTS_ON_SEND)])
        io = _LineIO(self.path, 9600, 1, rs485="kernel")
        with mock.patch("fcntl.ioctl", side_effect=OSError(25, "Inappropriate ioctl for device")):
            with self.assertRaisesRegex(DeviceCallError, "no kernel RS-485 mode"):
                io.open()
        with self.assertRaisesRegex(ValueError, "rs485"):
            _LineIO(self.path, 9600, 1, rs485="gpio")


if __name__ == "__main__":
    unittest.main()
