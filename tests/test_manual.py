"""Register maps from manuals. python3 -m unittest discover -s tests"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

from korvena_edge.adapters import make_adapter  # noqa: E402
from korvena_edge.agent import Runtime  # noqa: E402
from korvena_edge.device import Device  # noqa: E402
from korvena_edge.manual import import_manual, parse_line, parse_manual  # noqa: E402
from test_adapters import PLC, FakePLC, serve  # noqa: E402

TEXT = open(os.path.join(HERE, "vfd_manual.txt")).read()


class ParseTest(unittest.TestCase):
    def test_sample_manual(self):
        regs = {(r["table"], r["address"]): r for r in parse_manual(TEXT)}
        self.assertEqual(len(regs), 14)                          # page numbers, years and baud rates are not registers
        f = regs[("holding", 1)]
        self.assertEqual((f["name"], f["unit"], f["scale"], f["access"], f["min"], f["max"]),
                         ("Frequency setpoint", "Hz", 0.01, "rw", 0, 60))
        self.assertEqual(regs[("holding", 19)]["name"], "Motor nameplate current")
        self.assertEqual(regs[("holding", 19)]["scale"], 0.1)
        self.assertNotIn("unit", regs[("holding", 9)])           # "W" there means write, not watts
        self.assertTrue(regs[("input", 4)]["signed"])
        self.assertEqual(regs[("input", 7)]["words"], 2)
        self.assertTrue(regs[("input", 11)]["float"])
        self.assertEqual(regs[("discrete", 2)]["name"], "Fault active")

    def test_short_coil_lines_are_registers_not_headings(self):
        regs = parse_manual("Coils\nCoil 1  Homed  RO\nCoil 0  Emergency stop  R/W\nHolding registers (FC 03)\n40001  Speed  rpm  R/W\n")
        self.assertEqual({(r["table"], r["address"], r["name"]) for r in regs},
                         {("coil", 1, "Homed"), ("coil", 0, "Emergency stop"), ("holding", 0, "Speed")})

    def test_other_layouts(self):
        r = parse_line("0x0010 | Tank level | % | x0.1 | RO", "holding")
        self.assertEqual((r["address"], r["name"], r["unit"], r["scale"], r["access"]), (16, "Tank level", "%", 0.1, "r"))
        r = parse_line("Coil 5  Start pump  R/W")
        self.assertEqual((r["table"], r["address"], r["name"]), ("coil", 5, "Start pump"))
        r = parse_line("400101 Set temperature °C /10 R/W -20 to 80")
        self.assertEqual((r["table"], r["address"], r["scale"], r["min"], r["signed"]), ("holding", 100, 0.1, -20, True))
        self.assertIsNone(parse_line("See page 40001 for details"))   # no table context, Modicon range though
        self.assertIsNone(parse_line("Firmware 1.02, released 2024."))


class SpecTest(unittest.TestCase):
    def test_commands_and_safety(self):
        spec = import_manual(TEXT)
        fns = {f["name"]: f for f in spec["functions"]}
        self.assertEqual(fns["set_frequency_setpoint"]["safety"], "act")
        self.assertEqual(fns["set_frequency_setpoint"]["parameters"]["properties"]["value"]["maximum"], 60)
        self.assertEqual(fns["set_fault_reset"]["safety"], "confirm")            # reset: asks first
        self.assertEqual(fns["set_emergency_stop_latch"]["safety"], "confirm")
        self.assertEqual(fns["set_motor_nameplate_current"]["safety"], "confirm")  # no range in the manual
        skipped = [u for u in spec["manual_import"]["used"] if u.get("skipped")]
        self.assertEqual([u["name"] for u in skipped], ["DC bus voltage"])
        Device(spec, HERE)

    def test_merge_with_discovery(self):
        draft = {"name": "VFD", "adapter": {"type": "modbus-rtu", "port": "/dev/ttyUSB0", "baud": 19200, "parity": "N", "unit": 3,
                                            "functions": {"get_status": {"read": {}}}},
                 "discovery": {"values": {"hr_1": {"table": "holding", "address": 1, "kind": "changing"},
                                          "hr_50": {"table": "holding", "address": 50, "kind": "changing"},
                                          "hr_60": {"table": "holding", "address": 60, "kind": "constant"}}}}
        spec = import_manual(TEXT, draft=draft)
        a = spec["adapter"]
        self.assertEqual((a["type"], a["baud"], a["unit"]), ("modbus-rtu", 19200, 3))
        read = a["functions"]["get_status"]["read"]
        self.assertIn("frequency_setpoint_hz", read)
        self.assertIn("hr_50", read)                     # moved while watched, not in the manual: kept
        self.assertNotIn("hr_60", read)                  # constant and unnamed: dropped
        self.assertNotIn("hr_1", read)                   # named by the manual instead
        self.assertEqual(spec["name"], "VFD")

    def test_runs_on_a_plc(self):
        srv = serve(FakePLC)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        text = "\n".join(l for l in TEXT.splitlines() if not l.startswith(("1000", "Discrete")))
        spec = import_manual(text, {"type": "modbus", "host": "127.0.0.1", "port": srv.server_address[1], "unit": 1})
        dev = Device(spec, HERE)
        ad = make_adapter(dev)
        self.addCleanup(ad.close)
        rt = Runtime(dev, ad, None)
        self.assertEqual(rt.execute("set_frequency_setpoint", {"value": 50})[1], "ok")
        self.assertEqual(PLC.holding[1], 5000)          # 50 Hz at 0.01 per count
        self.assertEqual(rt.execute("set_frequency_setpoint", {"value": 75})[1], "blocked")
        self.assertEqual(ad.call("get_status", {})["frequency_setpoint_hz"], 50)


if __name__ == "__main__":
    unittest.main()
