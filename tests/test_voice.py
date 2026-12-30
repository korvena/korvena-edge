"""Voice (English): parsing what was heard, approvals, emergency stop and language validation.
python3 -m unittest discover -s tests
"""
import json
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from korvena_edge import voice  # noqa: E402
from korvena_edge.device import Device, DeviceError  # noqa: E402

EN = voice.LANGS["en"]


class FakeApi:
    def __init__(self):
        self.asked, self.decided, self.stopped = [], [], 0
        self.waiting = []

    def chat(self, text):
        self.asked.append(text)
        return {"reply": "Fan is on.", "pending": bool(self.waiting)}

    def stop(self):
        self.stopped += 1
        return {"message": "Emergency stop sent."}

    def pending(self):
        return self.waiting

    def decide(self, pid, approve):
        self.decided.append((pid, approve))
        return {"ok": True}


class VoiceTest(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(voice.parse("Korvena, turn on the light!", "korvena", ["emergency"]), ("ask", "turn on the light"))
        self.assertEqual(voice.parse("korvena yes", "korvena", []), ("yes", "yes"))
        self.assertEqual(voice.parse("korvena cancel", "korvena", []), ("no", "cancel"))
        self.assertEqual(voice.parse("it's an EMERGENCY", "korvena", ["emergency"])[0], "stop")
        self.assertEqual(voice.parse("emergencyroom", "korvena", ["emergency"])[0], None)
        self.assertEqual(voice.parse("turn it on", "korvena", []), (None, "turn it on"))

    def test_run(self):
        d = tempfile.mkdtemp()
        p = os.path.join(d, "device.json")
        json.dump({"voice": {"enabled": True}, "emergency": {"phrases": ["fire"]}}, open(p, "w"))
        api, said = FakeApi(), []
        voice.run(p, api, None, say=said.append, heard=["korvena yes", "korvena turn the fan on", "fire"])
        self.assertIn("korvena", said[0])
        self.assertEqual(said[1], EN["say"]["nothing"])
        self.assertEqual(api.asked, ["turn the fan on"])
        self.assertEqual((said[-1], api.stopped), ("Emergency stop sent.", 1))
        api.waiting = [{"id": "a1"}]
        voice.run(p, api, None, say=said.append, heard=["korvena yes"])
        self.assertEqual((api.decided, said[-1]), ([("a1", True)], EN["say"]["done"]))

    def test_language_validation(self):
        spec = {"name": "fan", "model": "x", "functions": [{"name": "fan_on", "safety": "act", "description": "fan on"}],
                "voice": {"enabled": True, "language": "en-in"}}
        Device(spec, HERE)
        for bad in ("hi", "ta", "xx"):
            spec["voice"]["language"] = bad
            with self.assertRaisesRegex(DeviceError, "voice.language"):
                Device(spec, HERE)


if __name__ == "__main__":
    unittest.main()
