"""Firmware link: the generated controller firmware (C safety core + link), compiled with a simulated
machine, talks to the runtime's safety-core adapter over a pseudo serial line. The controller refuses
calls by itself, stops the machine when the supervisor goes quiet, and the runtime refuses a controller
built from another device.json."""
import copy
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from korvena_edge import safety_c, safety_link  # noqa: E402
from korvena_edge.adapters import DeviceCallError, make_adapter  # noqa: E402
from korvena_edge.agent import Runtime  # noqa: E402
from korvena_edge.device import Device, DeviceError  # noqa: E402

CC = shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")
FLAGS = ["-std=c99", "-O0", "-Wall", "-Wextra", "-Werror", "-pedantic", "-Wno-overlength-strings",
         "-Wno-missing-field-initializers"]

SPEC = {
    "name": "press", "model": "x", "status_function": "status", "emergency": {"function": "stop"},
    "safety_core": {"watchdog_s": 0.4},
    "adapter": {"type": "safety-core", "port": "/dev/null"},
    "functions": [
        {"name": "status", "safety": "read"},
        {"name": "stop", "safety": "act"},
        {"name": "set_pressure", "safety": "act",
         "parameters": {"type": "object", "required": ["bar"], "properties": {"bar": {"type": "number", "minimum": 0, "maximum": 200}}},
         "requires": [{"rule": "not door_open", "message": "close the door first"},
                      {"rule": "args.bar <= max_bar", "message": "above the rated pressure"}]},
        {"name": "set_mode", "safety": "confirm",
         "parameters": {"type": "object", "required": ["mode"], "properties": {"mode": {"type": "string", "enum": ["auto", "manual"]}}},
         "requires": [{"rule": "mode != args.mode"}]},
        {"name": "label", "safety": "act",
         "parameters": {"type": "object", "required": ["text"], "properties": {"text": {"type": "string", "maxLength": 40}}}},
    ],
}

HARNESS = r"""
#include <stdio.h>
#include <string.h>
#include <stdlib.h>
#include <time.h>
#include <unistd.h>
#include <sys/select.h>
#include "korvena_link.h"

static int door_open = 0;
static double max_bar = 150, pressure = 0;
static char mode[16] = "auto";
static FILE *act;

int kl_read_status(ks_status *st) {
    st->door_open = ks_boolean(door_open);
    st->max_bar = ks_number(max_bar);
    st->mode = ks_text(mode);
    return 1;
}
int kl_actuate(int fn, const ks_v *args) {
    if (fn == KL_STOP) { fprintf(act, "STOP\n"); fflush(act); pressure = 0; return 0; }
    if (fn == KS_FN_SET_PRESSURE) { pressure = args[KS_ARG_SET_PRESSURE_BAR].n; fprintf(act, "PRESSURE %g\n", pressure); }
    else if (fn == KS_FN_SET_MODE) { strncpy(mode, args[KS_ARG_SET_MODE_MODE].s, sizeof mode - 1); fprintf(act, "MODE %s\n", mode); }
    else if (fn == KS_FN_LABEL) fprintf(act, "LABEL [%s]\n", args[KS_ARG_LABEL_TEXT].s);
    fflush(act);
    return 0;
}
void kl_send(const char *line) { (void)!write(1, line, strlen(line)); }
double kl_now_s(void) { struct timespec t; clock_gettime(CLOCK_MONOTONIC, &t); return t.tv_sec + t.tv_nsec / 1e9; }

int main(int argc, char **argv) {
    kl_link l;
    char line[1024];
    int n = 0;
    act = fopen(argv[argc - 1], "w");
    kl_init(&l);
    for (;;) {
        fd_set r; struct timeval tv = {0, 10000}; char ch;
        FD_ZERO(&r); FD_SET(0, &r);
        if (select(1, &r, 0, 0, &tv) > 0) {
            if (read(0, &ch, 1) != 1) return 0;
            if (n < (int)sizeof line - 1) line[n++] = ch;
            if (ch == '\n') {
                int i;
                line[n] = 0;
                if (line[0] == '#') {  /* test controls: the machine's own sensors */
                    if (!strncmp(line, "#door ", 6)) door_open = atoi(line + 6);
                    if (!strncmp(line, "#max ", 5)) max_bar = atof(line + 5);
                    if (!strncmp(line, "#button", 7)) kl_button_reset(&l);
                } else for (i = 0; i < n; i++) kl_feed(&l, line[i]);
                n = 0;
            }
        }
        kl_poll(&l);
    }
}
"""


@unittest.skipUnless(CC and hasattr(os, "openpty"), "needs a C compiler and a pseudo terminal")
class FirmwareLink(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp()
        cls.dev = Device(copy.deepcopy(SPEC), HERE)
        h, c, uncovered = safety_c.build(cls.dev)
        lh, lc, ino, readme = safety_link.build_link(cls.dev)
        cls.ino, cls.readme = ino, readme
        for n, t in (("korvena_safety.h", h), ("korvena_safety.c", c), ("korvena_link.h", lh), ("korvena_link.c", lc),
                     ("harness.c", HARNESS)):
            with open(os.path.join(cls.dir, n), "w") as f:
                f.write(t)
        d = cls.dir
        # the core and the link must be plain C99; only the test harness uses POSIX
        for src in ("korvena_safety.c", "korvena_link.c"):
            subprocess.run([CC, *FLAGS, "-c", src, "-o", src[:-2] + ".o"], cwd=d, check=True)
        subprocess.run([CC, "-std=c99", "-D_POSIX_C_SOURCE=200809L", "-O0", "-Wall", "-Werror", "harness.c",
                        "korvena_safety.o", "korvena_link.o", "-lm", "-o", "mcu"], cwd=d, check=True)

    def setUp(self):
        self.master, self.slave = os.openpty()
        self.log = os.path.join(self.dir, f"act-{time.time_ns()}.log")
        self.proc = subprocess.Popen([os.path.join(self.dir, "mcu"), self.log], stdin=self.master, stdout=self.master)
        self.ad = safety_link.SafetyCoreAdapter(self.dev, os.ttyname(self.slave), timeout_s=2, heartbeat=False)
        self.ad.io.open()

    def tearDown(self):
        self.ad.close()
        self.proc.kill()
        self.proc.wait()
        os.close(self.master)
        os.close(self.slave)

    def sensor(self, line):
        self.ad.io.write((line + "\n").encode())
        time.sleep(0.05)

    def acts(self):
        with open(self.log) as f:
            return f.read().splitlines()

    def test_status_and_allowed_calls(self):
        self.ad._ask("H")
        self.assertEqual(self.ad.call("status", {}), {"door_open": False, "max_bar": 150, "mode": "auto"})
        self.assertEqual(self.ad.call("set_pressure", {"bar": 120.5}), "ok")
        self.assertEqual(self.ad.call("label", {"text": "batch 7 = 100% ok"}), "ok")
        self.assertEqual(self.ad.call("set_mode", {"mode": "manual"}), "ok")  # sent as approved (A)
        # The controller starts stopped (no supervisor yet), then acts once the heartbeat arrives.
        self.assertEqual(self.acts(), ["STOP", "PRESSURE 120.5", "LABEL [batch 7 = 100% ok]", "MODE manual"])

    def test_controller_refuses_without_the_runtime(self):
        self.ad._ask("H")
        for args, why in (({"bar": 180}, "rated pressure"), ({"bar": 500}, "bar"), ({}, "bar")):
            with self.assertRaisesRegex(DeviceCallError, "refused"):
                self.ad.call("set_pressure", args)
        self.sensor("#door 1")  # the controller's own sensor, not something the supervisor said
        with self.assertRaisesRegex(DeviceCallError, "close the door"):
            self.ad.call("set_pressure", {"bar": 10})
        self.assertNotIn("PRESSURE", " ".join(self.acts()))

    def test_watchdog_stops_when_supervisor_is_quiet(self):
        self.ad._ask("H")
        self.assertEqual(self.ad.call("set_pressure", {"bar": 50}), "ok")
        time.sleep(0.7)  # no heartbeat for longer than watchdog_s
        self.assertEqual(self.acts()[-1], "STOP")
        with self.assertRaisesRegex(DeviceCallError, "supervisor went quiet"):
            self.ad.call("set_pressure", {"bar": 50})
        self.ad._ask("H")
        self.assertEqual(self.ad.call("set_pressure", {"bar": 50}), "ok")

    def test_emergency_latches_until_the_button(self):
        self.ad._ask("H")
        self.assertEqual(self.ad.call("stop", {}), "ok")
        with self.assertRaisesRegex(DeviceCallError, "stopped"):
            self.ad.call("set_pressure", {"bar": 5})
        self.assertIn("button", self.ad._ask("R"))
        self.sensor("#button")
        self.ad._ask("H")
        self.assertEqual(self.ad.call("set_pressure", {"bar": 5}), "ok")

    def test_garbage_and_long_lines(self):
        for line in ("", "Z", "C", "C nope", "C set_pressure bar", "C set_pressure bar=n:abc", "C set_pressure x=n:1",
                     "C label text=s:%zz%", "C set_pressure bar=" + "9" * 400):
            r = self.ad._ask(line) if line else "NO"
            self.assertTrue(r.startswith("NO"), (line, r))
        self.assertEqual(self.ad._ask("H"), "OK")  # still alive

    def test_runtime_end_to_end_and_firmware_hash(self):
        rt = Runtime(self.dev, self.ad, type("L", (), {"model": "none"})())
        self.ad._ask("H")
        self.assertEqual(rt.execute("set_pressure", {"bar": 20})[1], "ok")
        self.assertEqual(rt.execute("set_pressure", {"bar": 199})[1], "blocked")  # the runtime's own check first
        other = copy.deepcopy(SPEC)
        other["functions"][2]["parameters"]["properties"]["bar"]["maximum"] = 300
        stale = safety_link.SafetyCoreAdapter(Device(other, HERE), os.ttyname(self.slave), heartbeat=False)
        stale.io = self.ad.io
        with self.assertRaisesRegex(DeviceCallError, "another device.json"):
            stale.call("status", {})

    @unittest.skipUnless(shutil.which("c++"), "no C++ compiler")
    def test_sketch_compiles(self):
        d = self.dir
        with open(os.path.join(d, "korvena_firmware.ino"), "w") as f:
            f.write(self.ino)
        with open(os.path.join(d, "sketch.cpp"), "w") as f:
            f.write("struct SerialT { void begin(long) {} int available() { return 0; } int read() { return -1; }\n"
                    "  void print(const char *) {} } Serial;\nunsigned long millis() { return 0; }\n"
                    '#include "korvena_firmware.ino"\nint main() { setup(); loop(); return 0; }\n')
        subprocess.run(["c++", "-std=c++11", "-Wall", "-Wextra", "-Werror", "-x", "c++", "sketch.cpp", "-x", "none",
                        "korvena_safety.o", "korvena_link.o", "-lm", "-o", "sketch"], cwd=d, check=True)
        self.assertEqual(subprocess.run([os.path.join(d, "sketch")]).returncode, 0)

    def test_finds_the_controller_by_itself(self):
        from unittest import mock
        quiet_m, quiet_s = os.openpty()  # a USB serial port with something else on it: never answers
        try:
            ports = [os.ttyname(quiet_s), os.ttyname(self.slave)]
            with mock.patch.object(safety_link, "serial_ports", return_value=ports):
                ad = safety_link.SafetyCoreAdapter(self.dev, "auto", heartbeat=False, boot_s=0.5)
                self.assertEqual(ad.call("status", {})["max_bar"], 150)
                self.assertEqual(ad.link_state()["port"], os.ttyname(self.slave))
                self.assertTrue(ad.link_state()["verified"])
                ad._ask("H")
                with self.assertRaises(DeviceCallError):
                    ad.call("set_pressure", {"bar": 190})
                self.assertEqual(ad.link_state()["refused"], 1)
                ad.close()
            with mock.patch.object(safety_link, "serial_ports", return_value=[]):
                with self.assertRaisesRegex(DeviceCallError, "plug it in"):
                    safety_link.SafetyCoreAdapter(self.dev, "auto", heartbeat=False).call("status", {})
        finally:
            os.close(quiet_m)
            os.close(quiet_s)

    def test_diagnose_in_plain_words(self):
        from unittest import mock
        self.ad.close()  # diagnose opens its own connection
        auto = Device({**copy.deepcopy(SPEC), "adapter": {"type": "safety-core"}}, HERE)
        with mock.patch.object(safety_link, "serial_ports", return_value=[os.ttyname(self.slave)]):
            items = safety_link.diagnose(auto, say=lambda *a: None)
        self.assertEqual([lvl for lvl, _ in items], ["OK"] * 4)
        text = " ".join(m for _, m in items)
        self.assertIn("built from this device.json", text)
        self.assertIn("max_bar=150", text)
        self.assertIn("0.4 s", text)
        moved = {**copy.deepcopy(SPEC), "adapter": {"type": "safety-core", "port": "/dev/other"}, "notes": ["new note"]}
        moved["functions"][2]["description"] = "Set the press pressure"
        self.assertEqual(safety_link.spec_sha256(moved), safety_link.spec_sha256(SPEC))  # no reflash needed
        other = copy.deepcopy(SPEC)
        other["adapter"] = {"type": "python", "module": "x.py"}
        del other["safety_core"]
        self.assertIn("does not use a safety controller", safety_link.diagnose(Device(other, HERE))[0][1])
        stale = copy.deepcopy(SPEC)
        stale["functions"][2]["parameters"]["properties"]["bar"]["maximum"] = 300
        stale["adapter"] = {"type": "safety-core"}
        with mock.patch.object(safety_link, "serial_ports", return_value=[os.ttyname(self.slave)]):
            (lvl, msg), = safety_link.diagnose(Device(stale, HERE), say=lambda *a: None)
        self.assertEqual(lvl, "FAIL")
        self.assertIn("flash safety-core/korvena_firmware", msg)

    def test_sketch_and_config(self):
        self.assertIn("case KS_FN_SET_PRESSURE:", self.ino)
        self.assertNotIn("case KS_FN_STATUS:", self.ino)
        self.assertIn('"type": "safety-core"', self.readme)
        self.assertTrue(Device({**copy.deepcopy(SPEC), "adapter": {"type": "safety-core"}}, HERE))  # no port needed
        bad = copy.deepcopy(SPEC)
        del bad["safety_core"]
        with self.assertRaisesRegex(DeviceError, "watchdog_s"):
            Device(bad, HERE)
        ad = make_adapter(self.dev)
        self.assertIsInstance(ad, safety_link.SafetyCoreAdapter)
        with self.assertRaisesRegex(DeviceCallError, "/dev/null"):  # not a serial device: a clear error, no crash
            ad.call("status", {})
        self.assertEqual(ad.link_state()["errors"], 1)
        ad.close()


class Encoding(unittest.TestCase):
    def test_round_trip(self):
        for v in (0, 7, -3, 2.5, 1e-9, True, False, None, "a b=c%", "ünï"):
            self.assertEqual(safety_link.dec(safety_link.enc(v)), v)
        with self.assertRaises(DeviceCallError):
            safety_link.enc([1, 2])


if __name__ == "__main__":
    unittest.main()
