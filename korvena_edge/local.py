"""`korvena-edge run`: try a bundle on this computer with one command.

Finds device.json, makes sure Ollama is running and has the model, starts the
playground on a free local port and opens it in the browser. If the real
machine can't be reached from here, it uses the simulated one from tests.
It does not check in with the fleet unless asked, so a laptop trial does not
take a device licence.
"""
import atexit
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser


def say(msg):
    print(f"korvena-edge: {msg}", flush=True)


def find_device(path=None):
    for p in ([path] if path else ["device/device.json", "device.json"]):
        if p and os.path.isfile(p):
            return p
    raise SystemExit("korvena-edge: no device.json here. Run this from the unzipped bundle folder, "
                     "or pass --device path/to/device.json.")


def _get(url, timeout=3):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.load(r)


def ollama_up(url):
    try:
        _get(f"{url}/api/tags")
        return True
    except (OSError, ValueError):
        return False


def ensure_ollama(url):
    """True when Ollama answers, starting it first if it is installed but not running."""
    if ollama_up(url):
        return True
    started = None
    if sys.platform == "darwin" and os.path.isdir("/Applications/Ollama.app"):
        say("starting Ollama")
        subprocess.run(["open", "-a", "Ollama"], check=False)
    elif shutil.which("ollama"):
        say("starting Ollama")
        started = subprocess.Popen(["ollama", "serve"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        atexit.register(started.terminate)
        # A plain kill skips atexit; turn it into a normal exit so Ollama stops with us.
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    else:
        hint = {"darwin": "brew install ollama, or download it from https://ollama.com/download",
                "win32": "download it from https://ollama.com/download"}.get(
            sys.platform, "curl -fsSL https://ollama.com/install.sh | sh")
        say(f"Ollama is not installed. Install it ({hint}), then run this again.")
        return False
    for _ in range(30):
        time.sleep(0.5)
        if ollama_up(url):
            return True
    say(f"Ollama did not start at {url}. Start it yourself, then run this again.")
    return False


def has_model(url, model):
    names = {m.get("name") for m in _get(f"{url}/api/tags").get("models", [])}
    return model in names or (":" not in model and f"{model}:latest" in names)


def bundled_model(device_path):
    """The fine-tuned model shipped next to the device folder (bundle/model/), or None."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(device_path)))
    d = os.path.join(root, "model")
    ok = all(os.path.isfile(os.path.join(d, f)) for f in ("model.gguf", "Modelfile"))
    return d if ok else None


def load_bundled(model, device_path):
    """Load the bundled fine-tuned model into Ollama under its device.json name. No download."""
    d = bundled_model(device_path)
    if not d:
        return False
    if not shutil.which("ollama"):
        say("this bundle has your fine-tuned model, but the ollama command is missing to load it")
        return False
    from . import licence
    try:
        ok, msg = licence.model_check(device_path, licence.select(device_path)[1])
    except Exception:  # noqa: BLE001  unreadable device files stop `serve` later with a clear message
        ok, msg = True, ""
    if not ok:
        say(msg)
        return False
    say(f"loading your fine-tuned model from {d} (no download; about a minute)")
    r = subprocess.run(["ollama", "create", model, "-f", "Modelfile"], cwd=d)
    if r.returncode != 0:
        say(f"could not load the bundled model (ollama create exited {r.returncode})")
        return False
    return True


def pull(url, model):
    """Download the model through Ollama, printing progress on one line."""
    say(f"downloading {model} (only the first time; this can take a few minutes)")
    req = urllib.request.Request(f"{url}/api/pull", json.dumps({"model": model, "stream": True}).encode(),
                                 {"Content-Type": "application/json"})
    last = ""
    try:
        with urllib.request.urlopen(req, timeout=3600) as r:
            for line in r:
                try:
                    m = json.loads(line)
                except ValueError:
                    continue
                if m.get("error"):
                    print()
                    say(f"could not download {model}: {m['error']}")
                    return False
                done, total = m.get("completed"), m.get("total")
                text = f"{m.get('status', '')} {100 * done // total}%" if done and total else m.get("status", "")
                if text != last:
                    print(f"\r  {text[:70]:70s}", end="", flush=True)
                    last = text
    except (OSError, urllib.error.HTTPError) as e:
        print()
        say(f"could not download {model}: {e}")
        return False
    print()
    return True


def free_port(host, port, tries=20):
    for p in range(port, port + tries):
        with socket.socket() as s:
            try:
                s.bind((host, p))
                return p
            except OSError:
                continue
    raise SystemExit(f"korvena-edge: ports {port} to {port + tries - 1} are all in use; pass --port.")


def open_when_ready(url, timeout=60):
    def wait():
        end = time.time() + timeout
        while time.time() < end:
            try:
                urllib.request.urlopen(url, timeout=2).close()
                webbrowser.open(url)
                return
            except OSError:
                time.sleep(0.3)
    threading.Thread(target=wait, daemon=True).start()


def pick_adapter(build, args, sel):
    """The real machine when reachable, else the simulated one used by tests."""
    if args.simulated:
        return build(args, "test_adapter", sel=sel), "simulated (--simulated)"
    try:
        rt = build(args, sel=sel)
        if rt.device.status_function:
            rt.status()
        return rt, "real"
    except Exception as e:  # noqa: BLE001  any failure here means the machine isn't reachable from this computer
        why = str(e).splitlines()[0][:160] if str(e) else type(e).__name__
    try:
        return build(args, "test_adapter", sel=sel), f"simulated (the real machine is not reachable from here: {why})"
    except ValueError:
        raise SystemExit(f"korvena-edge: the machine is not reachable from here ({why}) and this bundle has no "
                         "simulated machine to fall back on.")
