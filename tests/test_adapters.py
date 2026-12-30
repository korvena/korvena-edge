"""Serial and Modbus adapters against small fake devices on localhost sockets.
python3 -m unittest discover -s tests   (from the edge/ folder)
"""
import os
import socket
import socketserver
import struct
import sys
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from korvena_edge.adapters import DeviceCallError, ModbusAdapter, ModbusRtuAdapter, SerialAdapter, _crc16  # noqa: E402


class PLC:
    coils = [False] * 10
    holding = [0] * 200
    inputs = [0] * 200


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def serve(handler):
    srv = _Server(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


class FakePrinter(socketserver.StreamRequestHandler):
    """Marlin-style replies: "ok" after each line, temperatures on M105, "Error:" on unknown commands."""
    seen = []

    def handle(self):
        for raw in self.rfile:
            line = raw.decode().strip()
            FakePrinter.seen.append(line)
            if line == "M105":
                self.wfile.write(b"ok T:21.5 /0.0 B:20.0 /0.0\n")
            elif line.startswith(("G", "M104")):
                self.wfile.write(b"echo:busy\nok\n")
            elif line == "SLOW":
                pass
            else:
                self.wfile.write(b"Error:Unknown command\n")


class FakePLC(socketserver.BaseRequestHandler):
    """Modbus TCP with 10 coils and 200 holding / input registers."""

    def handle(self):
        s = self.request
        while True:
            head = s.recv(7)
            if len(head) < 7:
                return
            tid, _, length, unit = struct.unpack(">HHHB", head)
            out = plc_reply(s.recv(length - 1))
            s.sendall(struct.pack(">HHHB", tid, 0, len(out) + 1, unit) + out)


def plc_reply(pdu):
    """The PLC's answer to one request PDU (shared by the TCP and RTU fakes)."""
    if True:
        if True:
            fc = pdu[0]
            if fc in (1, 3, 4):
                addr, n = struct.unpack(">HH", pdu[1:5])
                if addr + n > 200:
                    out = bytes([fc | 0x80, 2])
                elif fc == 1:
                    bits = sum(1 << i for i in range(n) if PLC.coils[addr + i])
                    out = bytes([fc, 1, bits])
                else:
                    regs = (PLC.holding if fc == 3 else PLC.inputs)[addr:addr + n]
                    out = bytes([fc, 2 * n]) + struct.pack(f">{n}H", *regs)
            elif fc == 5:
                addr, v = struct.unpack(">HH", pdu[1:5])
                PLC.coils[addr] = v == 0xFF00
                out = pdu
            elif fc == 6:
                addr, v = struct.unpack(">HH", pdu[1:5])
                PLC.holding[addr] = v
                out = pdu
            elif fc == 16:
                addr, n, _ = struct.unpack(">HHB", pdu[1:6])
                PLC.holding[addr:addr + n] = struct.unpack(f">{n}H", pdu[6:6 + 2 * n])
                out = pdu[:5]
            else:
                out = bytes([fc | 0x80, 1])
            return out


class FakeRtu(socketserver.BaseRequestHandler):
    """The same PLC as unit 1 with RTU framing (CRC), as a pass-through gateway would carry it.
    Unit 2 answers with a broken checksum; other units stay silent."""
    def handle(self):
        s, buf = self.request, b""
        while True:
            chunk = s.recv(256)
            if not chunk:
                return
            buf += chunk
            need = 9 + buf[6] if len(buf) >= 7 and buf[1] == 16 else 8
            if len(buf) < need:
                continue
            frame, buf = buf[:need], buf[need:]
            if struct.unpack("<H", frame[-2:])[0] != _crc16(frame[:-2]) or frame[0] not in (1, 2):
                continue
            body = bytes([frame[0]]) + plc_reply(frame[1:-2])
            crc = _crc16(body) ^ (0xFFFF if frame[0] == 2 else 0)
            s.sendall(body + struct.pack("<H", crc))


class SerialTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = serve(FakePrinter)
        cls.port = f"tcp://127.0.0.1:{cls.srv.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def adapter(self, **kw):
        a = SerialAdapter(self.port, commands={
            "home_axes": "G28",
            "set_hotend_temp": "M104 S{temp}",
            "move_to": ["G90", "G0 X{x} Y{y}"],
            "get_status": {"send": "M105", "parse": {"hotend": r"T:([-\d.]+)", "bed": r"B:([-\d.]+)", "fan": r"F:(\d+)"}},
            "bad": "M999",
            "slow": "SLOW",
            "named": "M104 S{temperature}",
        }, **kw)
        self.addCleanup(a.close)
        return a

    def test_commands_and_replies(self):
        a = self.adapter()
        FakePrinter.seen.clear()
        self.assertEqual(a.call("set_hotend_temp", {"temp": 210}), "echo:busy")
        a.call("move_to", {"x": 10, "y": 20.5})
        self.assertEqual(FakePrinter.seen, ["M104 S210", "G90", "G0 X10 Y20.5"])
        self.assertEqual(a.call("get_status", {}), {"hotend": 21.5, "bed": 20.0, "fan": None})

    def test_device_errors_reach_the_model(self):
        a = self.adapter(timeout_s=0.3)
        with self.assertRaisesRegex(DeviceCallError, "refused"):
            a.call("bad", {})
        with self.assertRaisesRegex(DeviceCallError, "no reply"):
            a.call("slow", {})
        with self.assertRaisesRegex(DeviceCallError, "needs"):
            a.call("named", {"temp": 200})
        with self.assertRaisesRegex(DeviceCallError, "no serial command"):
            a.call("unknown", {})

    def test_no_injected_lines(self):
        with self.assertRaisesRegex(DeviceCallError, "line breaks"):
            self.adapter().call("set_hotend_temp", {"temp": "200\nM112"})

    def test_unreachable_and_no_reset(self):
        a = SerialAdapter("tcp://127.0.0.1:1", commands={"home_axes": "G28"}, timeout_s=0.5)
        with self.assertRaisesRegex(DeviceCallError, "could not talk"):
            a.call("home_axes", {})
        with self.assertRaises(DeviceCallError):
            a.reset({})


class ModbusTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = serve(FakePLC)

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def adapter(self):
        a = ModbusAdapter("127.0.0.1", self.srv.server_address[1], functions={
            "start_pump": {"write": "coil", "address": 0, "value": True},
            "stop_pump": {"write": "coil", "address": 0, "value": False},
            "set_speed": {"write": "holding", "address": 100, "value": "rpm", "scale": 0.1},
            "set_target": {"writes": [{"write": "holding", "address": 110, "value": "count", "words": 2},
                                      {"write": "coil", "address": 1, "value": True}]},
            "get_status": {"read": {"running": {"table": "coil", "address": 0},
                                    "rpm": {"table": "holding", "address": 100, "scale": 0.1},
                                    "count": {"table": "holding", "address": 110, "words": 2},
                                    "temp_c": {"table": "input", "address": 3, "scale": 0.1, "signed": True}}},
            "bad_read": {"read": {"x": {"table": "holding", "address": 250}}},
        })
        self.addCleanup(a.close)
        return a

    def test_write_and_read(self):
        a = self.adapter()
        PLC.inputs[3] = (-125) & 0xFFFF
        self.assertEqual(a.call("start_pump", {}), "ok")
        a.call("set_speed", {"rpm": 12.5})
        self.assertEqual(PLC.holding[100], 125)
        a.call("set_target", {"count": 70000})
        self.assertEqual(PLC.holding[110:112], [1, 4464])
        self.assertTrue(PLC.coils[1])
        self.assertEqual(a.call("get_status", {}), {"running": True, "rpm": 12.5, "count": 70000, "temp_c": -12.5})
        a.call("stop_pump", {})
        self.assertFalse(a.call("get_status", {})["running"])

    def test_errors(self):
        a = self.adapter()
        with self.assertRaisesRegex(DeviceCallError, "illegal data address"):
            a.call("bad_read", {})
        with self.assertRaisesRegex(DeviceCallError, "needs the argument rpm"):
            a.call("set_speed", {})
        with self.assertRaisesRegex(DeviceCallError, "does not fit"):
            a.call("set_speed", {"rpm": 10000})
        with self.assertRaisesRegex(DeviceCallError, "no Modbus mapping"):
            a.call("nope", {})
        down = ModbusAdapter("127.0.0.1", 1, functions={"x": {"write": "coil", "address": 0, "value": True}}, timeout_s=0.5)
        with self.assertRaisesRegex(DeviceCallError, "could not talk"):
            down.call("x", {})


class ModbusRtuTest(unittest.TestCase):
    FUNCS = {"start_pump": {"write": "coil", "address": 0, "value": True},
             "set_target": {"write": "holding", "address": 110, "value": "count", "words": 2},
             "get_status": {"read": {"running": {"table": "coil", "address": 0},
                                     "count": {"table": "holding", "address": 110, "words": 2}}},
             "bad_read": {"read": {"x": {"table": "holding", "address": 250}}}}

    @classmethod
    def setUpClass(cls):
        cls.srv = serve(FakeRtu)
        cls.port = f"tcp://127.0.0.1:{cls.srv.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def adapter(self, unit=1):
        a = ModbusRtuAdapter(self.port, baud=19200, unit=unit, functions=self.FUNCS, timeout_s=0.4)
        self.addCleanup(a.close)
        return a

    def test_write_and_read(self):
        a = self.adapter()
        a.call("start_pump", {})
        a.call("set_target", {"count": 70000})
        self.assertEqual(a.call("get_status", {}), {"running": True, "count": 70000})
        with self.assertRaisesRegex(DeviceCallError, "illegal data address"):
            a.call("bad_read", {})

    def test_line_faults(self):
        with self.assertRaisesRegex(DeviceCallError, "checksum"):
            self.adapter(unit=2).call("get_status", {})
        with self.assertRaisesRegex(DeviceCallError, "no reply from unit 7"):
            self.adapter(unit=7).call("get_status", {})
        with self.assertRaises(ValueError):
            ModbusRtuAdapter("/dev/null", parity="X")

    def test_real_serial_port(self):
        """Through a pseudo-terminal, so the termios set-up (baud, parity) runs as on a real port."""
        import pty
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        a = ModbusRtuAdapter(os.ttyname(slave), baud=9600, parity="E", unit=1, functions=self.FUNCS, timeout_s=1)
        self.addCleanup(a.close)

        def device():
            for _ in range(2):  # get_status reads a coil, then two registers
                req = os.read(master, 8)
                self.assertEqual(struct.unpack("<H", req[-2:])[0], _crc16(req[:-2]))
                body = bytes([1]) + plc_reply(req[1:-2])
                os.write(master, body + struct.pack("<H", _crc16(body)))
        t = threading.Thread(target=device, daemon=True)
        t.start()
        PLC.coils[0], PLC.holding[110:112] = True, [0, 42]
        self.assertEqual(a.call("get_status", {}), {"running": True, "count": 42})
        t.join(2)


if __name__ == "__main__":
    unittest.main()
