import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from korvena_edge import voice  # noqa: E402
from korvena_edge.device import Device  # noqa: E402
from korvena_edge.parts import PartsError, handlers_from_parts, spec_from_parts, tests_from_parts  # noqa: E402

PARTS = [{"kind": "mic"}, {"kind": "speaker"}, {"kind": "light", "name": "Hall light", "pin": 17},
         {"kind": "heater", "name": "heater", "pin": 27}, {"kind": "dimmable_light", "name": "lamp", "pin": 18}]


class PartsTest(unittest.TestCase):
    def test_spec_is_a_valid_device(self):
        spec = spec_from_parts(PARTS, "jarvis")
        d = dict(spec, name="Home", model="x")
        d.pop("sample_status")
        Device(d)
        self.assertEqual(spec["emergency"]["function"], "all_off")
        self.assertEqual(spec["voice"]["wake_word"], "jarvis")
        safety = {f["name"]: f["safety"] for f in spec["functions"]}
        self.assertEqual(safety["turn_on_heater"], "confirm")  # heaters need a person's yes
        self.assertEqual(safety["turn_on_hall_light"], "act")

    def test_handlers_simulate_off_pi(self):
        ns = {}
        exec(compile(handlers_from_parts(PARTS), "handlers.py", "exec"), ns)
        ns["turn_on_hall_light"]()
        ns["set_lamp_brightness"](percent=40)
        self.assertEqual(ns["get_status"](), {"hall_light_on": True, "heater_on": False, "lamp_percent": 40})
        ns["all_off"]()
        self.assertFalse(any(ns["get_status"]().values()))

    def test_bad_answers_are_refused(self):
        for bad in ([{"kind": "light", "pin": 1}], [{"kind": "light", "pin": 17}, {"kind": "fan", "pin": 17}],
                    [{"kind": "laser", "pin": 5}], []):
            with self.assertRaises(PartsError):
                spec_from_parts(bad)

    def test_generated_tests(self):
        ids = [t["id"] for t in tests_from_parts(PARTS)]
        self.assertIn("emergency", ids)
        self.assertIn("over-lamp", ids)


class FakeApi:
    def __init__(self):
        self.log, self._pending = [], []

    def chat(self, text):
        self.log.append(("chat", text))
        if "heater" in text:
            self._pending = [{"id": "p1"}]
        return {"reply": "ok", "pending": self._pending}

    def stop(self):
        self.log.append(("stop",))
        return {"message": "Emergency stop sent."}

    def pending(self):
        return self._pending

    def decide(self, pid, approve):
        self.log.append(("decide", pid, approve))
        return {"ok": True, "message": "done"}


class VoiceTest(unittest.TestCase):
    def test_loop(self):
        spec = spec_from_parts(PARTS, "jarvis")
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(spec, f)
        api, said = FakeApi(), []
        heard = ["what time is it", "jarvis turn on the heater", "jarvis yes", "stop everything"]
        voice.run(f.name, api, None, say=said.append, heard=heard)
        os.unlink(f.name)
        self.assertEqual(api.log, [("chat", "turn on the heater"), ("decide", "p1", True), ("stop",)])
        self.assertIn("Say yes to approve", said[1])

class PiWithoutGpio(unittest.TestCase):
    def test_pi_never_simulates_quietly(self):
        import tempfile, importlib.util
        try:
            import gpiozero  # noqa: F401
            self.skipTest("gpiozero installed here")
        except ImportError:
            pass
        d = tempfile.mkdtemp()
        model = os.path.join(d, "model")
        with open(model, "w") as f:
            f.write("Raspberry Pi 5 Model B Rev 1.0")
        src = handlers_from_parts([{"name": "lamp", "kind": "light", "pin": 17}]).replace("/proc/device-tree/model", model)
        path = os.path.join(d, "handlers.py")
        with open(path, "w") as f:
            f.write(src)
        spec = importlib.util.spec_from_file_location("h_pi", path)
        with self.assertRaises(RuntimeError) as cm:
            spec.loader.exec_module(importlib.util.module_from_spec(spec))
        self.assertIn("python3-gpiozero", str(cm.exception))


ROBOT = [{"kind": "drive", "name": "wheels", "left_forward": 17, "left_backward": 18, "right_forward": 22, "right_backward": 23,
          "max_speed": 60, "max_s": 4},
         {"kind": "distance", "name": "front", "trigger": 5, "echo": 6, "stop_cm": 25},
         {"kind": "servo", "name": "head", "pin": 12, "min": 30, "max": 150},
         {"kind": "sensor", "name": "cliff", "pin": 16, "active_high": True}]


class DiyPartsTest(unittest.TestCase):
    def test_robot_spec_limits_and_obstacle_rule(self):
        spec = spec_from_parts(ROBOT)
        d = dict(spec, name="Rover", model="x")
        d.pop("sample_status")
        dev = Device(d)
        fns = {f["name"]: f for f in spec["functions"]}
        self.assertEqual(fns["set_head_angle"]["parameters"]["properties"]["degrees"]["maximum"], 150)
        self.assertEqual(fns["drive_forward"]["parameters"]["properties"]["speed"]["maximum"], 60)
        self.assertEqual(fns["drive_forward"]["requires"][0]["rule"], "front_cm > 25")
        ok = dict(spec["sample_status"])

        def allowed(name, args, st):
            try:
                dev.check(name, args, st, now=1e9)
                return True
            except Exception:  # noqa: BLE001
                return False
        self.assertTrue(allowed("drive_forward", {"seconds": 2}, ok))
        self.assertFalse(allowed("drive_forward", {"seconds": 2}, dict(ok, front_cm=10)))
        self.assertFalse(allowed("drive_forward", {"seconds": 2}, dict(ok, front_cm=None)))  # no echo: refuse
        self.assertFalse(allowed("drive_forward", {"seconds": 9}, ok))
        self.assertFalse(allowed("set_head_angle", {"degrees": 170}, ok))
        self.assertTrue(allowed("drive_backward", {"seconds": 2}, dict(ok, front_cm=10)))

    def test_robot_handlers_simulate(self):
        ns = {}
        exec(compile(handlers_from_parts(ROBOT), "handlers.py", "exec"), ns)
        ns["set_head_angle"](degrees=200)  # clamped by the handler too
        ns["drive_forward"](seconds=5)
        st = ns["get_status"]()
        self.assertEqual(st["head_angle"], 150)
        self.assertTrue(st["wheels_moving"])
        self.assertEqual(st["front_cm"], 100)
        self.assertFalse(st["cliff_detected"])
        ns["all_off"]()
        self.assertFalse(ns["get_status"]()["wheels_moving"])
        ns["reset"]({"front_cm": 12, "cliff_detected": True})
        st = ns["get_status"]()
        self.assertEqual((st["front_cm"], st["cliff_detected"]), (12, True))

    def test_diy_pins_must_differ(self):
        with self.assertRaises(PartsError):
            spec_from_parts([{"kind": "servo", "name": "a", "pin": 12}, {"kind": "distance", "name": "b", "trigger": 12, "echo": 6}])
        with self.assertRaises(PartsError):
            spec_from_parts([{"kind": "servo", "name": "a", "pin": 12, "min": 120, "max": 60}])
        tests = tests_from_parts(ROBOT)
        self.assertIn("drive-blocked", {t["id"] for t in tests})


if __name__ == "__main__":
    unittest.main()
