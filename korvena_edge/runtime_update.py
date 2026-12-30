"""Korvena Edge code updates, including the free security channel.

The fleet server offers a newer Korvena Edge at check-in ("runtime" in the answer). Security
releases reach every board, also production machines whose paid updates term ended; other
releases only boards with updates on. The board:

1. downloads the package (a zip: korvena_edge/, runtime.json, SHA256SUMS, SHA256SUMS.sig),
   checks its sha256, unpacks it to <state>/runtime/next and verifies it: SHA256SUMS signed by the
   Korvena key from the INSTALLED bundle's trust.json, every file listed and unchanged, nothing extra;
2. runs a self-check with the new code (imports, device.json and licence load);
3. swaps it in as runtime/current (the old one becomes previous) and, in "auto" mode under systemd,
   restarts the service when the machine is idle (no pending approval, no goal running, no request
   for a minute).

The installed code in /opt stays read-only. On every start `boot()` (called from __main__ before
anything else is imported) verifies runtime/current again and runs it if it is newer than itself.
A version that does not reach a healthy check-in within 3 starts is refused and reported as a
"rolled_back" event, and the board runs the installed code again.

KORVENA_RUNTIME_UPDATES: auto (default) | next-start (stage, use at the next restart) | off.
"""
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import zipfile

from . import __version__

MAX_BYTES = 30 * 1024 * 1024
MAX_STARTS = 3
SKIP = {"SHA256SUMS", "SHA256SUMS.sig"}
# Runs the package in `dir` as `python -m korvena_edge ...`, keeping the working directory.
BOOT = ("import sys,runpy; d=sys.argv.pop(1); sys.path.insert(0,d); "
        "runpy.run_module('korvena_edge', run_name='__main__', alter_sys=True)")


def mode():
    m = os.environ.get("KORVENA_RUNTIME_UPDATES", "auto").strip().lower()
    return m if m in ("auto", "next-start", "off") else "auto"


def vkey(v):
    """Comparable key for versions like 0.1.0 or v1.2.3-rc1 (non-numbers count as 0)."""
    out = []
    for part in str(v or "").lstrip("vV").replace("-", ".").replace("+", ".").split("."):
        out.append(int(part) if part.isdigit() else 0)
    while out and out[-1] == 0:
        out.pop()
    return tuple(out)


def newer(a, b):
    return vkey(a) > vkey(b)


def base_trust():
    """The trust.json of the installed (root-owned) code, also while running an update."""
    from . import licence
    return os.environ.get("KORVENA_EDGE_BASE_TRUST") or licence.TRUST


def root_dir(state):
    return os.path.join(state, "runtime")


def _read_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def verify_package(root, trust):
    """'' when root is a complete, signed Korvena Edge package; else what is wrong."""
    from . import licence
    for d, dirs, _ in os.walk(root):
        for x in [x for x in dirs if x == "__pycache__"]:
            shutil.rmtree(os.path.join(d, x), ignore_errors=True)
            dirs.remove(x)
    ok, lines = licence.verify_bundle(root, trust=trust)
    if not ok:
        return next((ln for ln in lines if not ln.startswith(("signature: ok", "files:"))), lines[-1])
    with open(os.path.join(root, "SHA256SUMS"), encoding="utf-8") as f:
        listed = {row.partition("  ")[2] for row in f.read().splitlines() if "  " in row}
    for d, _, files in os.walk(root):
        for fn in files:
            rel = os.path.relpath(os.path.join(d, fn), root).replace(os.sep, "/")
            if rel not in SKIP and rel not in listed:
                return f"{rel} is not part of the signed package"
    if "korvena_edge/__init__.py" not in listed or "runtime.json" not in listed:
        return "the package has no korvena_edge/__init__.py or runtime.json"
    return ""


def package_version(root):
    return str(_read_json(os.path.join(root, "runtime.json"), {}).get("version") or "")


def refuse(state, version, why):
    """Never use this version again on this board, and leave an event for the next check-in."""
    r = root_dir(state)
    os.makedirs(r, exist_ok=True)
    refused = _read_json(os.path.join(r, "refused.json"), [])
    if version not in refused:
        _write_json(os.path.join(r, "refused.json"), (refused + [version])[-20:])
    with open(os.path.join(r, "events.jsonl"), "a") as f:
        f.write(json.dumps({"ts": time.time(), "kind": "rolled_back", "name": "runtime",
                            "args": {"runtime": version}, "message": f"Korvena Edge {version} refused: {why}"[:480]}) + "\n")
    print(f"korvena-edge: Korvena Edge {version} refused: {why}", flush=True)


def refused(state):
    return _read_json(os.path.join(root_dir(state), "refused.json"), [])


def take_events(state):
    """Events written while no fleet was running (a refused version), once."""
    p = os.path.join(root_dir(state), "events.jsonl")
    out = []
    try:
        with open(p) as f:
            for line in f:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
        os.remove(p)
    except OSError:
        pass
    return out


def _guess_state():
    from . import licence
    args = sys.argv[1:]
    dev = args[args.index("--device") + 1] if "--device" in args[:-1] else \
        os.environ.get("KORVENA_EDGE_DEVICE") or ("device/device.json" if os.path.exists("device/device.json") else "device.json")
    return licence.state_dir(dev)


def boot(state=None, execv=None):
    """Run the newer verified package from runtime/current instead of this code, if there is one.
    Returns a reason it did not (for tests); on success the process is replaced."""
    if os.environ.get("KORVENA_EDGE_RUNTIME"):
        return "already running an update"
    if mode() == "off":
        return "updates off"
    trust = base_trust()
    if not os.path.exists(trust):
        return "development build"
    try:
        state = state or _guess_state()
    except Exception:  # noqa: BLE001  never block a start
        return "no state folder"
    cur = os.path.join(root_dir(state), "current")
    if not os.path.isdir(cur):
        return "no update"
    v = package_version(cur)
    if not v or not newer(v, __version__):
        return "installed code is as new"
    if v in refused(state):
        return "refused before"
    bp = os.path.join(root_dir(state), "boot.json")
    b = _read_json(bp, {})
    if b.get("version") != v:
        b = {"version": v, "starts": 0, "healthy": False}
    if not b.get("healthy") and b.get("starts", 0) >= MAX_STARTS:
        refuse(state, v, f"it did not reach a healthy check-in in {MAX_STARTS} starts")
        return "refused now"
    why = verify_package(cur, trust)
    if why:
        refuse(state, v, why)
        return "refused now"
    b["starts"] = b.get("starts", 0) + 1
    try:
        _write_json(bp, b)
    except OSError:
        return "state folder not writable"
    env = {**os.environ, "KORVENA_EDGE_RUNTIME": cur, "KORVENA_EDGE_RUNTIME_FROM": __version__,
           "KORVENA_EDGE_BASE_TRUST": trust, "PYTHONDONTWRITEBYTECODE": "1"}
    print(f"korvena-edge: starting Korvena Edge {v} (installed {__version__})", flush=True)
    (execv or os.execve)(sys.executable, [sys.executable, "-c", BOOT, cur, *sys.argv[1:]], env)
    return "started"


def mark_healthy(state):
    """Called after a check-in that worked while running an update: it may stay."""
    if not os.environ.get("KORVENA_EDGE_RUNTIME"):
        return
    bp = os.path.join(root_dir(state), "boot.json")
    b = _read_json(bp, {})
    if b.get("version") == __version__ and not b.get("healthy"):
        b["healthy"] = True
        _write_json(bp, b)
        print(f"korvena-edge: Korvena Edge {__version__} is healthy", flush=True)


class Updater:
    """Stages offered packages for a Fleet and restarts into them when the machine is idle."""

    def __init__(self, rt, state, url, token, device_path, trust=None):
        self.rt, self.state, self.url, self.token, self.device_path = rt, state, url.rstrip("/"), token, device_path
        self.trust = trust or base_trust()
        self.busy = threading.Lock()
        self.last_request = time.time()
        self.restart_for = None
        self.note = None

    def status(self):
        cur = os.path.join(root_dir(self.state), "current")
        staged = package_version(cur) if os.path.isdir(cur) else ""
        return {"running": __version__, "staged": staged if newer(staged, __version__) else None,
                "mode": mode(), "restart_pending": self.restart_for, "note": self.note}

    def offer(self, up):
        """Handle the server's offer: {version, security, sha256, size}. Returns a note or None."""
        if not isinstance(up, dict):
            return None
        v = str(up.get("version") or "")
        if mode() == "off":
            return f"Korvena Edge {v} is available{' (security update)' if up.get('security') else ''}; updates are off on this board"
        if not os.path.exists(self.trust):
            return None
        if not v or not newer(v, __version__) or v in refused(self.state):
            return None
        cur = os.path.join(root_dir(self.state), "current")
        if package_version(cur) == v:
            self._restart_when_idle(v, up.get("security"))
            return None
        if not self.busy.acquire(blocking=False):
            return None
        threading.Thread(target=self._stage_thread, args=(up,), daemon=True, name="korvena-runtime").start()
        return None

    def _stage_thread(self, up):
        try:
            self.note = self.stage(up)
        except Exception as e:  # noqa: BLE001  keep running the code we have
            self.note = f"Korvena Edge {up.get('version')} not installed: {type(e).__name__}: {e}"
            print(f"korvena-edge: {self.note}", flush=True)
        finally:
            self.busy.release()

    def stage(self, up):
        v, want = str(up["version"]), str(up.get("sha256") or "")
        req = urllib.request.Request(f"{self.url}/runtime/{v}", headers={"Authorization": f"Bearer {self.token}"})
        with urllib.request.urlopen(req, timeout=60) as r:
            data = r.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise ValueError("the package is too large")
        if hashlib.sha256(data).hexdigest() != want:
            raise ValueError("the download does not match its sha256")
        return self.install(data, v, up.get("security"))

    def install(self, data, v, security=False):
        """Unpack, verify, self-check and swap in a package. Returns None or raises ValueError."""
        r = root_dir(self.state)
        nxt, cur, prev = (os.path.join(r, n) for n in ("next", "current", "previous"))
        os.makedirs(r, exist_ok=True)
        shutil.rmtree(nxt, ignore_errors=True)
        os.makedirs(nxt)
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            for info in z.infolist():
                target = os.path.normpath(os.path.join(nxt, info.filename))
                if not target.startswith(nxt + os.sep):
                    raise ValueError(f"bad path in the package: {info.filename}")
                if info.is_dir():
                    continue
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with z.open(info) as src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst)
        why = verify_package(nxt, self.trust)
        if why:
            shutil.rmtree(nxt, ignore_errors=True)
            raise ValueError(why)
        if package_version(nxt) != v:
            raise ValueError(f"the package says it is {package_version(nxt)}, not {v}")
        check = subprocess.run(
            [sys.executable, "-c", BOOT, nxt, "runtime-selfcheck", "--device", os.path.abspath(self.device_path)],
            env={**os.environ, "KORVENA_EDGE_RUNTIME": nxt, "KORVENA_EDGE_BASE_TRUST": self.trust, "PYTHONDONTWRITEBYTECODE": "1"},
            capture_output=True, text=True, timeout=120)
        if check.returncode != 0:
            out = (check.stdout + check.stderr).strip().splitlines()
            shutil.rmtree(nxt, ignore_errors=True)
            raise ValueError("its self-check failed: " + (out[-1] if out else f"exit {check.returncode}"))
        if os.path.isdir(cur):
            shutil.rmtree(prev, ignore_errors=True)
            os.replace(cur, prev)
        os.replace(nxt, cur)
        _write_json(os.path.join(r, "boot.json"), {"version": v, "starts": 0, "healthy": False})
        print(f"korvena-edge: Korvena Edge {v}{' (security update)' if security else ''} is ready", flush=True)
        self._restart_when_idle(v, security)
        return None

    def idle(self):
        rt = self.rt
        sup = getattr(rt, "supervisor", None)
        return (not getattr(rt, "pending", None) and not getattr(sup, "mission", None)
                and time.time() - self.last_request > 60)

    def _restart_when_idle(self, v, security):
        if mode() != "auto" or not os.environ.get("INVOCATION_ID"):
            self.note = f"Korvena Edge {v} is installed and starts at the next restart"
            return
        if self.restart_for == v:
            return
        self.restart_for = v

        def wait():
            while not self.idle():
                time.sleep(30)
            print(f"korvena-edge: restarting into Korvena Edge {v}{' (security update)' if security else ''}", flush=True)
            sys.stdout.flush()
            os._exit(0)  # systemd (Restart=always) starts the service again, and boot() picks the new code

        threading.Thread(target=wait, daemon=True, name="korvena-runtime-restart").start()


def selfcheck(device_path):
    """`korvena_edge runtime-selfcheck`: the new code imports and accepts this board's files."""
    from . import agent, cli, fleet, licence, server  # noqa: F401
    dev, info = licence.select(device_path)
    if info.get("state") == "invalid":
        print(f"licence: {info.get('message')}")
        return 1
    print(f"Korvena Edge {__version__}: {dev.name}, {len(dev.functions)} functions, licence {info.get('state')}")
    return 0
