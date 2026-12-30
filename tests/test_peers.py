"""Two machines working together: a belt that waits for an arm and asks it to pick.
python3 -m unittest discover -s tests
"""
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from korvena_edge.adapters import make_adapter  # noqa: E402
from korvena_edge.agent import Runtime  # noqa: E402
from korvena_edge.device import Device, DeviceError  # noqa: E402
from korvena_edge.server import make_handler  # noqa: E402

ARM = '''state = {"state": "idle", "picks": 0}
def get_status():
    return dict(state)
def pick():
    if state["state"] != "idle":
        raise RuntimeError("busy")
    state["picks"] += 1
    return "picked"
'''
BELT = '''moves = []
def get_status():
    return {"moving": False, "moves": len(moves)}
def advance_belt(mm):
    moves.append(mm)
    return "moved"
'''


def serve(dev, token):
    ad = make_adapter(dev)
    rt = Runtime(dev, ad, None)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(rt, token))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return rt, srv


def folder(code):
    d = tempfile.mkdtemp()
    open(os.path.join(d, "handlers.py"), "w").write(code)
    return d


class PeersTest(unittest.TestCase):
    def setUp(self):
        arm = Device({"name": "arm", "model": "x", "status_function": "get_status", "functions": [
            {"name": "get_status", "safety": "read", "description": "status"},
            {"name": "pick", "safety": "act", "description": "pick a part",
             "requires": [{"rule": "state == 'idle'", "message": "the arm is busy"}]}]}, folder(ARM))
        self.arm_rt, self.arm_srv = serve(arm, "arm-secret")
        self.addCleanup(self.arm_srv.server_close)
        self.addCleanup(self.arm_srv.shutdown)
        os.environ["ARM_TOKEN"] = "arm-secret"
        self.addCleanup(os.environ.pop, "ARM_TOKEN", None)
        self.spec = {"name": "belt", "model": "x", "status_function": "get_status",
                     "peers": {"arm": {"url": f"http://127.0.0.1:{self.arm_srv.server_address[1]}", "token_env": "ARM_TOKEN",
                                       "every_s": 0.2, "stale_s": 1}},
                     "functions": [
                         {"name": "get_status", "safety": "read", "description": "status"},
                         {"name": "advance_belt", "safety": "act", "description": "move the belt",
                          "parameters": {"type": "object", "required": ["mm"], "properties": {"mm": {"type": "number", "minimum": 0, "maximum": 500}}},
                          "requires": [{"rule": "peers.arm.online and peers.arm.state == 'idle'", "message": "the arm is not clear"}]},
                         {"name": "arm_pick", "safety": "act", "description": "ask the arm to pick", "peer": "arm", "peer_function": "pick"}]}
        self.belt = Device(self.spec, folder(BELT))
        self.ad = make_adapter(self.belt)
        self.addCleanup(self.ad.peers.stop)
        self.rt = Runtime(self.belt, self.ad, None)

    def wait(self, cond, s=3):
        end = time.time() + s
        while time.time() < end and not cond():
            time.sleep(0.05)
        return cond()

    def test_rules_see_the_neighbour_and_calls_go_through_its_checks(self):
        self.assertTrue(self.wait(lambda: self.rt.status()["peers"]["arm"]["online"]))
        self.assertEqual(self.rt.status()["peers"]["arm"]["state"], "idle")
        self.assertEqual(self.rt.execute("advance_belt", {"mm": 100}, source="test")[1], "ok")
        self.assertEqual(self.rt.execute("arm_pick", {}, source="test")[1], "ok")
        self.assertEqual(self.arm_rt.adapter.call("get_status", {})["picks"], 1)
        self.assertEqual(self.arm_rt.recent[-1]["source"], "peer:belt")      # logged on the arm as a peer request
        # the arm gets busy: the belt waits, and the arm's own rule refuses the pick
        self.arm_rt.adapter.module.state["state"] = "moving"
        self.assertTrue(self.wait(lambda: self.rt.status()["peers"]["arm"]["state"] == "moving"))
        text, outcome = self.rt.execute("advance_belt", {"mm": 100}, source="test")
        self.assertEqual((outcome, "the arm is not clear" in text), ("blocked", True))
        text, outcome = self.rt.execute("arm_pick", {}, source="test")
        self.assertEqual(outcome, "device_error")
        self.assertIn("arm is busy", text)
        self.assertEqual(self.arm_rt.adapter.module.state["picks"], 1)

    def test_offline_peer_fails_closed(self):
        self.assertTrue(self.wait(lambda: self.rt.status()["peers"]["arm"]["online"]))
        self.arm_srv.shutdown()
        self.arm_srv.server_close()
        self.assertTrue(self.wait(lambda: not self.rt.status()["peers"]["arm"]["online"]))
        self.assertNotIn("state", self.rt.status()["peers"]["arm"])
        text, outcome = self.rt.execute("advance_belt", {"mm": 100}, source="test")
        self.assertEqual(outcome, "blocked")
        self.assertEqual(self.rt.execute("arm_pick", {}, source="test")[1], "device_error")

    def test_wrong_token_is_refused(self):
        os.environ["ARM_TOKEN"] = "wrong"
        ad = make_adapter(Device(self.spec, folder(BELT)))
        self.addCleanup(ad.peers.stop)
        with self.assertRaisesRegex(Exception, "refused"):
            ad.call("arm_pick", {})
        time.sleep(0.4)
        self.assertFalse(ad.call("get_status", {})["peers"]["arm"]["online"])

    def test_config(self):
        bad = dict(self.spec, peers={"arm": {"url": "ftp://x"}})
        with self.assertRaisesRegex(DeviceError, "http"):
            Device(bad, HERE)
        bad = dict(self.spec)
        del bad["peers"]
        with self.assertRaisesRegex(DeviceError, "peers"):
            Device(bad, HERE)


if __name__ == "__main__":
    unittest.main()
