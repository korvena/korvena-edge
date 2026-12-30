"""Machines that work together: each device sees its neighbours' status and can ask them to act.

A conveyor that should only move when the arm is clear, a filler that waits for the capper: list
the other devices under "peers" and their status appears under `peers.<name>` in this device's
status, so preconditions, triggers and goals can use it and the model can see it.

"peers": {
  "arm":   {"url": "http://192.168.1.21:8080", "token_env": "ARM_TOKEN", "every_s": 2, "stale_s": 10},
  "capper": {"url": "http://192.168.1.22:8080", "token_env": "CAPPER_TOKEN"}
}
"functions": [
  {"name": "advance_belt", "safety": "act",
   "requires": [{"rule": "peers.arm.online and peers.arm.state == 'idle'", "message": "the arm is not clear"}]},
  {"name": "arm_pick", "safety": "act", "peer": "arm", "peer_function": "pick",
   "description": "ask the arm to pick the part on the belt"}
]

`peers.<name>.online` is false when the peer has not answered within stale_s; its readings are then
missing, so a rule that needs them fails and the action is blocked. A function with "peer" is sent
to that device's /api/call: the peer runs it through its own safety checks, limits and approvals,
so asking a neighbour never gets around its rules. Use a token on every device that peers reach.
"""
import json
import os
import threading
import time
import urllib.error
import urllib.request

from .adapters import DeviceCallError


class PeerError(ValueError):
    pass


def check_config(peers, functions):
    if not isinstance(peers, dict) or not peers:
        raise PeerError("peers must be an object of name: {url, ...}")
    for name, p in peers.items():
        if not name.isidentifier():
            raise PeerError(f"peer name {name!r} must be a plain name (letters, digits, _)")
        if not isinstance(p, dict) or not str(p.get("url", "")).startswith(("http://", "https://")):
            raise PeerError(f"peers.{name}.url must start with http:// or https://")
        for k in ("every_s", "stale_s"):
            if k in p and not (isinstance(p[k], (int, float)) and 0.2 <= p[k] <= 3600):
                raise PeerError(f"peers.{name}.{k} must be 0.2-3600")
    for f in functions:
        if f.get("peer") is not None and f["peer"] not in peers:
            raise PeerError(f"{f.get('name')}: peer {f['peer']!r} is not listed under peers")


class Peer:
    def __init__(self, name, cfg, me="peer"):
        self.name, self.me = name, me
        self.url = cfg["url"].rstrip("/")
        token = os.environ.get(cfg["token_env"], "") if cfg.get("token_env") else cfg.get("token", "")
        self.headers = {"Content-Type": "application/json", "X-Korvena-Peer": me}
        if token:
            self.headers["Authorization"] = f"Bearer {token}"
        self.every_s = float(cfg.get("every_s", 2))
        self.stale_s = float(cfg.get("stale_s", max(10.0, 4 * self.every_s)))
        self.timeout_s = float(cfg.get("timeout_s", 5))
        self.last, self.at, self.error = {}, 0.0, None

    def _req(self, method, path, body=None, timeout=None):
        req = urllib.request.Request(self.url + path, method=method, headers=self.headers,
                                     data=json.dumps(body).encode() if body is not None else None)
        with urllib.request.urlopen(req, timeout=timeout or self.timeout_s) as r:
            return json.loads(r.read() or b"{}")

    def poll(self):
        try:
            st = self._req("GET", "/api/status").get("status")
        except (OSError, urllib.error.URLError, ValueError) as e:
            self.error = str(e)
            return False
        self.last = st if isinstance(st, dict) else {"status": st}
        self.last.pop("peers", None)  # only direct neighbours: no chains, no loops
        self.at, self.error = time.time(), None
        return True

    def view(self):
        online = bool(self.at) and time.time() - self.at <= self.stale_s
        return {**(self.last if online else {}), "online": online,
                "age_s": round(time.time() - self.at, 1) if self.at else None}

    def call(self, function, args):
        try:
            r = self._req("POST", "/api/call", {"name": function, "args": args or {}}, timeout=60)
        except urllib.error.HTTPError as e:
            raise DeviceCallError(f"{self.name} refused the request ({e.code})")
        except (OSError, urllib.error.URLError, ValueError) as e:
            raise DeviceCallError(f"{self.name} did not answer: {e}")
        outcome = r.get("outcome")
        if outcome == "ok":
            return r.get("result")
        if outcome == "queued":
            return f"{self.name} is waiting for its operator to approve {function}"
        raise DeviceCallError(f"{self.name} did not do it ({outcome}): {r.get('result')}")


class Peers:
    def __init__(self, cfg, me="peer"):
        self.peers = {n: Peer(n, c, me) for n, c in cfg.items()}
        self._stop = threading.Event()
        self._thread = None

    def view(self):
        return {n: p.view() for n, p in self.peers.items()}

    def start(self):
        if self._thread:
            return self

        def loop():
            due = {n: 0.0 for n in self.peers}
            while not self._stop.is_set():
                now = time.time()
                for n, p in self.peers.items():
                    if now >= due[n]:
                        p.poll()
                        due[n] = time.time() + p.every_s
                self._stop.wait(max(0.1, min(due.values()) - time.time()))
        self._thread = threading.Thread(target=loop, daemon=True, name="korvena-peers")
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()


class PeersAdapter:
    """Adds `peers` to the status and sends functions marked "peer" to that device."""
    def __init__(self, device, peers, inner):
        self.device, self.peers, self.inner = device, peers, inner
        self.routes = {f["name"]: (f["peer"], f.get("peer_function", f["name"]))
                       for f in device.spec.get("functions", []) if f.get("peer")}

    def call(self, name, args):
        if name in self.routes:
            peer, fn = self.routes[name]
            return self.peers.peers[peer].call(fn, args)
        res = self.inner.call(name, args)
        if name == self.device.status_function:
            res = dict(res) if isinstance(res, dict) else {"status": res}
            res["peers"] = self.peers.view()
        return res

    def reset(self, *a):
        if hasattr(self.inner, "reset"):
            return self.inner.reset(*a)

    def __getattr__(self, k):
        inner = self.__dict__.get("inner")
        if inner is None:
            raise AttributeError(k)
        return getattr(inner, k)
