"""Fleet check-in: report field events to Korvena and pick up renewed licences and signed updates.

Runs only when korvena_edge/trust.json and device/fleet.json ({"url", "token"}) exist. A daemon
thread: first check-in 10 to 90 s after start, then every next_checkin_s (default 6 h, the server
sends 15 min); an urgent event (emergency stop, rollback, machine error, blocked action) makes it
check in at once, at most once a minute, so the owner's alert is not hours late. Errors back
off exponentially up to 6 h. Every wait is spread by +/-20% so a fleet that powers up together
(after an outage) does not check in at the same second. It never stops the device from serving.
State folder: device-id, checkin.json (event cursor, last result), events.jsonl (field events not
yet sent, so a restart or power cut does not lose them), current/ and previous/ updates.
"""
import json
import os
import platform
import random
import shutil
import threading
import time
import urllib.request
import uuid

from . import __version__, licence, runtime_update
from .device import Device
from .shadow import Health, Shadow

DEFAULT_S = 6 * 3600
URGENT = {"emergency", "rolled_back", "device_error", "blocked"}
MIN_GAP_S = 60
MAX_EVENTS = 200
EVENT_KEYS = ("ts", "kind", "name", "args", "message", "text", "state")
HTTP_ERRORS = {401: "the fleet token was refused (401)", 402: "device limit reached for this account (402)",
               403: "the server did not accept this board's key (403): reset the key for this device in the dashboard",
               410: "this device was revoked (410)", 429: "too many new devices joined this fleet today (429)"}


def _write(path, data):
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def hardware():
    try:
        with open("/proc/device-tree/model") as f:
            m = f.read().replace("\0", "").strip()
        if m:
            return m
    except OSError:
        pass
    return platform.platform()


def lan_addresses():
    """This board's addresses on the local network, so the owner's dashboard can link to the playground.
    Opens no connection: a UDP socket "connected" to a public address only picks the outgoing interface."""
    import socket
    out = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))  # TEST-NET address, nothing is sent
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127."):
                out.append(ip)
    except OSError:
        pass
    name = socket.gethostname().split(".")[0]
    if name and name != "localhost":
        out.append(f"{name}.local")
    return out[:3]


def machine_info(rt):
    """"simulated", or how the board reaches the real machine (shown on the owner's device page)."""
    try:
        from .setup import _simulated
        if _simulated(rt):
            return "simulated"
        from .connect import describe, load
        c = load(rt.device)
        return describe(c["adapter"]) if c else str((rt.device.spec.get("adapter") or {}).get("type") or "python")[:80]
    except Exception:  # noqa: BLE001
        return None


def playground_info(rt):
    pg = getattr(rt, "playground", None)
    if not pg or pg.get("host") in ("127.0.0.1", "localhost", "::1"):
        return None  # only reachable on the board itself
    return {"port": int(pg["port"]), "addresses": lan_addresses(), "https": bool(pg.get("https"))}


class Fleet:
    def __init__(self, rt, cfg, key, state, bundle):
        self.rt, self.key, self.state, self.bundle = rt, key, os.path.abspath(state), bundle
        self.url, self.token = cfg["url"].rstrip("/"), cfg["token"]
        os.makedirs(self.state, exist_ok=True)
        idp = os.path.join(self.state, "device-id")
        try:
            with open(idp) as f:
                self.device_id = f.read().strip()
        except OSError:
            self.device_id = ""
        if not self.device_id:
            self.device_id = uuid.uuid4().hex
            _write(idp, self.device_id.encode())
        # This board's own secret, set by the server at the first check-in. The fleet token is the same on every
        # board of an AI; the secret proves which board is checking in.
        self.secret_path = os.path.join(self.state, "device-secret")
        try:
            with open(self.secret_path) as f:
                self.secret = f.read().strip() or None
        except OSError:
            self.secret = None
        self.file = os.path.join(self.state, "checkin.json")
        try:
            with open(self.file) as f:
                self.st = json.load(f)
        except (OSError, ValueError):
            self.st = {}
        self.st.setdefault("cursor", 0)
        self.fails = 0
        self.lock = threading.Lock()
        self.wake = threading.Event()  # set by an urgent event: check in now
        self.pending = os.path.join(self.state, "events.jsonl")
        self.lines = 0
        saved = []
        try:
            with open(self.pending) as f:
                for line in f:
                    try:
                        e = json.loads(line)
                    except ValueError:
                        continue  # a line cut short by a power cut
                    if isinstance(e, dict) and isinstance(e.get("ts"), (int, float)) and e["ts"] > self.st["cursor"]:
                        saved.append(e)
        except OSError:
            pass
        saved += runtime_update.take_events(self.state)  # a Korvena Edge version refused at start
        known = {e.get("ts") for e in rt.events}
        for e in saved:
            if e["ts"] not in known:
                rt.events.append(e)
        self._rewrite()
        rt.on_event = self._keep
        self.device_path, self.trust = None, licence.TRUST  # set by setup, to pick the release again after a rollback
        self.shadow = None
        self.updater = None  # runtime_update.Updater, set by setup
        self.health = Health()
        self.st.setdefault("rolled_back", [])
        if self.st.get("watching") and self.st["watching"] == rt.licence.get("release"):
            self.health.updated(self.st["watching"])  # restarted while a fresh update was being watched
        rt.on_result = self._on_result

    def _on_result(self, text, result):
        """Every handled request: feed the shadow release and watch the health of a fresh update."""
        if self.updater:
            self.updater.last_request = time.time()
        if self.shadow:
            self.shadow.offer(text, result.get("calls") or [])
        self.health.record(result)
        why = self.health.verdict()
        if why:
            self.rollback(why)
        elif self.health.settled():
            self._save(watching=None)

    def rollback(self, why):
        """Go back to the release that ran before the last update. Returns True when it did."""
        rt = self.rt
        bad = rt.licence.get("release")
        cur, prev, rej = (os.path.join(self.state, n) for n in ("current", "previous", "rejected"))
        if rt.licence.get("dir") != cur or not os.path.isdir(cur) or not self.device_path:
            self.health.after = None
            return False
        shutil.rmtree(rej, ignore_errors=True)
        os.replace(cur, rej)
        if os.path.isdir(prev):
            os.replace(prev, cur)
        try:
            dev, info = licence.select(self.device_path, self.state, self.trust)
        except (OSError, ValueError) as e:  # put the release back rather than run nothing
            os.replace(rej, cur)
            print(f"korvena-edge: could not roll back ({e})", flush=True)
            return False
        with rt.lock:
            rt.set_device(dev)
            rt.licence = info
        self.health.after = None
        self.st["rolled_back"] = (self.st["rolled_back"] + [bad])[-20:]
        self._save(watching=None, rolled_back=self.st["rolled_back"])
        rt._log(source="fleet", kind="rolled_back", name="update", outcome="rolled_back",
                message=f"release {bad} rolled back to {info.get('release')}: {why}", args={"release": bad})
        print(f"korvena-edge: rolled back release {bad} to {info.get('release')}: {why}", flush=True)
        return True

    def status(self):
        return {"device_id": self.device_id, "last_checkin": self.st.get("last_checkin"),
                "last_error": self.st.get("last_error")}

    def _keep(self, e):
        """Append one field event to events.jsonl until a check-in has sent it."""
        with self.lock:
            if self.lines >= 2 * (self.rt.events.maxlen or 1000):
                self._rewrite()  # long offline: keep the file the size of the in-memory queue
            try:
                with open(self.pending, "a") as f:
                    f.write(json.dumps({k: e.get(k) for k in EVENT_KEYS}, default=str) + "\n")
                self.lines += 1
            except OSError:
                pass
        if e.get("kind") in URGENT:
            self.wake.set()

    def _rewrite(self):
        """Rewrite events.jsonl with only the events not yet sent."""
        rows = [json.dumps({k: e.get(k) for k in EVENT_KEYS}, default=str)
                for e in list(self.rt.events) if e["ts"] > self.st["cursor"]]
        try:
            _write(self.pending, "".join(r + "\n" for r in rows).encode())
            self.lines = len(rows)
        except OSError:
            pass

    def _save(self, **kv):
        self.st.update(kv)
        try:
            _write(self.file, json.dumps(self.st).encode())
        except OSError:
            pass

    def checkin(self):
        """One check-in. Returns the seconds until the next one; never raises."""
        rt = self.rt
        events = [e for e in list(rt.events) if e["ts"] > self.st["cursor"]][:MAX_EVENTS]
        body = {"device_id": self.device_id, "device_secret": self.secret, "release": rt.licence.get("release"),
                "licence_id": rt.licence.get("licence_id"), "unit": rt.licence.get("unit"), "hardware": hardware(), "runtime_version": __version__,
                "events": [{k: e.get(k) for k in EVENT_KEYS} for e in events],
                "stats": {**rt.stats, "uptime_s": int(time.time() - rt.started), "machine": machine_info(rt),
                          **({"runtime_update": self.updater.status()} if self.updater else {})}}
        if getattr(rt, "baseline", None):
            body["baseline"] = rt.baseline.summary()  # learned ranges, pooled across the fleet by the server
        if self.shadow:
            body["shadow"] = self.shadow.report()
        pg = playground_info(rt)
        if pg:
            body["playground"] = pg  # where the playground answers on the local network (no token)
        link = getattr(rt.adapter, "link_state", None)
        if link:
            body["controller"] = link()  # the safety controller: found, firmware matches, refusals
        req = urllib.request.Request(f"{self.url}/checkin", json.dumps(body, default=str).encode(),
                                     {"Content-Type": "application/json", "Authorization": f"Bearer {self.token}"})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                resp = json.load(r)
            if not isinstance(resp, dict) or not resp.get("ok"):
                raise ValueError("unexpected answer from the fleet server")
            if isinstance(resp.get("device_secret"), str) and resp["device_secret"]:
                self._save_secret(resp["device_secret"])
            note = self.apply(resp)
            runtime_update.mark_healthy(self.state)  # running a new Korvena Edge and it checked in: keep it
        except Exception as e:  # noqa: BLE001  the device keeps running on its current licence
            self.fails += 1
            msg = HTTP_ERRORS.get(getattr(e, "code", None)) or f"{type(e).__name__}: {e}"
            self._save(last_error=msg)
            print(f"korvena-edge: check-in failed: {msg}", flush=True)
            return min(DEFAULT_S, 60 * 2 ** (self.fails - 1))
        self.fails = 0
        self._save(cursor=events[-1]["ts"] if events else self.st["cursor"], last_error=note,
                   last_checkin=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        if events:
            with self.lock:
                self._rewrite()
        try:
            return max(60, int(resp.get("next_checkin_s") or DEFAULT_S))
        except (TypeError, ValueError):
            return DEFAULT_S

    def _save_secret(self, secret):
        tmp = self.secret_path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secret)
        os.replace(tmp, self.secret_path)
        self.secret = secret

    def apply(self, resp):
        """Store a renewed licence and apply a signed update. Returns a note when one was refused."""
        rt, notes, cur = self.rt, [], os.path.join(self.state, "current")
        if resp.get("licence"):
            info = licence.check(self.key, resp["licence"], rt.licence.get("files") or {})
            if info["state"] in licence.VALID and info["release"] == rt.licence.get("release"):
                data = json.dumps(resp["licence"]).encode()
                if rt.licence.get("dir") == cur:
                    _write(os.path.join(cur, "licence.json"), data)
                else:
                    self._install({**rt.licence["files"], "licence.json": data})
                info.update(dir=cur, files=rt.licence["files"], source="update")
                rt.licence = info
                print(f"korvena-edge: licence renewed until {info['expires_at']}", flush=True)
            else:
                notes.append(f"renewed licence refused: {info.get('message') or 'not for the running release'}")
        if resp.get("fleet_baseline") and getattr(rt, "baseline", None):
            n = rt.baseline.seed(resp["fleet_baseline"])
            if n:
                print(f"korvena-edge: started {n} mode(s) from ranges learned on other devices", flush=True)
        sh = resp.get("shadow")
        if sh and not resp.get("update"):
            notes += self._shadow(sh)
        elif self.shadow and (resp.get("update") or not sh):
            self.shadow.stop()  # promoted, halted or withdrawn
            self.shadow = None
        rb = resp.get("rollback")
        if rb and rb.get("release") == rt.licence.get("release"):
            if not self.rollback(f"the fleet stopped release {rb.get('release')}: {rb.get('reason') or 'no reason given'}"):
                notes.append("rollback asked for, but there is no earlier release on this device")
        if resp.get("runtime") and self.updater:
            n = self.updater.offer(resp["runtime"])
            if n:
                notes.append(n)
        up = resp.get("update")
        if up and int(up.get("release") or 0) in self.st["rolled_back"]:
            notes.append(f"update to release {up.get('release')} refused: it was rolled back on this device")
            up = None
        if up:
            try:
                files = {"device.json": up["device_json"].encode(), "tests.json": up["tests_json"].encode()}
                info = licence.check(self.key, up["licence"], files)
                if info["state"] not in licence.VALID:
                    raise ValueError(info.get("message") or f"licence {info['state']}")
                if info["release"] != int(up["release"]) or info["release"] <= (rt.licence.get("release") or 0):
                    raise ValueError(f"release {up['release']} is not newer than {rt.licence.get('release')}")
                dev = Device(json.loads(up["device_json"]), self.bundle)
            except (KeyError, TypeError, AttributeError, ValueError) as e:  # DeviceError is a ValueError
                notes.append(f"update refused: {e}")
            else:
                self._install({**files, "licence.json": json.dumps(up["licence"]).encode()})
                info.update(dir=cur, files=files, source="update")
                with rt.lock:
                    rt.set_device(dev)
                    rt.licence = info
                self.health.updated(info["release"])
                self._save(watching=info["release"])
                print(f"korvena-edge: updated to release {info['release']}", flush=True)
        return "; ".join(notes) or None

    def _shadow(self, sh):
        """Start (or keep) running a release in the shadow. Returns notes for refusals."""
        rt = self.rt
        try:
            release, run = int(sh["release"]), int(sh.get("run") or 1)
            if self.shadow and (self.shadow.release, self.shadow.run) == (release, run):
                return []
            files = {"device.json": sh["device_json"].encode(), "tests.json": sh["tests_json"].encode()}
            info = licence.check(self.key, sh["licence"], files)
            if info["state"] not in licence.VALID or info["release"] != release:
                raise ValueError(info.get("message") or f"licence {info['state']}")
            dev = Device(json.loads(sh["device_json"]), self.bundle)
        except (KeyError, TypeError, AttributeError, ValueError) as e:
            return [f"shadow release refused: {e}"]
        if self.shadow:
            self.shadow.stop()
        self.shadow = Shadow(rt, dev, release, sh.get("min_decisions", 20), sh.get("agreement", 0.9), run=run).start()
        print(f"korvena-edge: running release {release} in the shadow (it decides, the machine is not touched)", flush=True)
        return []

    def _install(self, files):
        """Write to next/, then swap it in as current/ (the old current becomes previous/)."""
        nxt, cur, prev = (os.path.join(self.state, n) for n in ("next", "current", "previous"))
        shutil.rmtree(nxt, ignore_errors=True)
        os.makedirs(nxt)
        for name, data in files.items():
            _write(os.path.join(nxt, name), data)
        if os.path.isdir(cur):
            shutil.rmtree(prev, ignore_errors=True)
            os.replace(cur, prev)
        os.replace(nxt, cur)

    @staticmethod
    def spread(seconds):
        return seconds * random.uniform(0.8, 1.2)

    def run(self, first_s):
        self.wake.wait(first_s if first_s is not None else random.uniform(10, 90))
        while True:
            self.wake.clear()
            started = time.monotonic()
            self.wake.wait(self.spread(self.checkin()))
            rest = MIN_GAP_S - (time.monotonic() - started)
            if rest > 0:
                time.sleep(rest)  # urgent events wait for the next minute, never a check-in storm

    def start(self, first_s=None):
        threading.Thread(target=self.run, args=(first_s,), daemon=True, name="korvena-fleet").start()


def setup(rt, device_path, state=None, trust=licence.TRUST):
    """A Fleet (also set as rt.fleet) when this bundle has fleet.json and a trust key, else None."""
    key = licence.load_key(trust)
    try:
        with open(os.path.join(licence.bundle_dir(device_path), "fleet.json")) as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        cfg = None
    if not key or not isinstance(cfg, dict) or not cfg.get("url") or not cfg.get("token"):
        return None
    try:
        rt.fleet = Fleet(rt, cfg, key, state or licence.state_dir(device_path), licence.bundle_dir(device_path))
        rt.fleet.device_path, rt.fleet.trust = device_path, trust
        rt.fleet.updater = runtime_update.Updater(rt, rt.fleet.state, rt.fleet.url, rt.fleet.token, device_path)
    except OSError as e:
        print(f"korvena-edge: fleet check-in is off, the state folder is not usable ({e})", flush=True)
        return None
    return rt.fleet
