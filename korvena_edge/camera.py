"""Read gauges, displays and screens with a camera and an open-weight vision model.

Many machines have no bus to read: only a pressure gauge, a seven-segment display or an HMI screen.
A camera pointed at them and a vision model running in Ollama on the device turn what they show
into status fields, so the operator model, rules, learning and the fleet see them like any reading.

"camera": {
  "source": "http://192.168.1.40/snapshot.jpg",   # or a file path kept fresh by another program,
                                                   # or a command that prints one JPEG/PNG: ["rpicam-still", "-n", "-o", "-"]
  "model": "qwen2.5vl:3b",                         # any Ollama model that takes images
  "every_s": 30,                                   # how often to read (a Pi 5 takes ~20-60 s a frame)
  "stale_s": 120,                                  # older readings count as unknown
  "readings": {
    "pressure_bar": {"describe": "the round gauge labelled PRESSURE, in bar", "type": "number", "min": 0, "max": 10, "max_step": 2},
    "display_temp": {"describe": "the red seven-segment display, degrees C", "type": "number", "min": -20, "max": 300},
    "alarm_lamp":   {"describe": "is the red lamp at the top right lit", "type": "boolean"},
    "hmi_screen":   {"describe": "the title of the screen shown on the HMI", "type": "string", "options": ["Home", "Alarm", "Recipe"]}
  }
}

With a control adapter (Modbus, serial, ...) the readings are added to its status. As the only
adapter ("adapter": {"type": "camera"}) the machine is watched, not driven: the status function
returns the readings and any other call is refused.

How well it reads (qwen2.5vl:3b, measured on drawn panels): numbers on digital displays and screen
text are dependable; needles on analog dials are rough, often one division off and sometimes far off;
small lamps can be misread. "dial": true on a reading adds a second question (which two scale numbers
the needle is between) and drops the value when the answers disagree, which catches the far-off
reads. Try a camera on the real machine with `korvena_edge camera --expect name=value` before
relying on it, and prefer a larger model (qwen2.5vl:7b) on a Jetson for dials.

A reading the model cannot make out, outside min/max, not one of the options, jumping by more than
max_step since the last frame, failing the dial cross-check, or older than stale_s is null. A rule that needs a value (pressure_bar
< 6) then fails and the call is blocked: write preconditions so a missing reading stops the action.
"""
import base64
import json
import os
import subprocess
import threading
import time
import urllib.error
import urllib.request

from .adapters import DeviceCallError

MAX_FRAME = 8 * 1024 * 1024
TYPES = ("number", "integer", "boolean", "string")


class CameraError(ValueError):
    """The camera section of device.json is wrong."""


def check_config(cfg):
    if not isinstance(cfg, dict):
        raise CameraError("camera must be an object")
    src = cfg.get("source")
    if not (isinstance(src, str) and src) and not (isinstance(src, list) and src and all(isinstance(x, str) for x in src)):
        raise CameraError("camera.source must be a snapshot URL, a file path or a command list")
    if isinstance(src, str) and src.startswith(("http://", "https://")) is False and "://" in src:
        raise CameraError("camera.source URLs must be http:// or https:// (for RTSP use a command such as ffmpeg)")
    readings = cfg.get("readings")
    if not isinstance(readings, dict) or not readings:
        raise CameraError("camera.readings needs at least one reading")
    for k, r in readings.items():
        if not isinstance(r, dict) or not isinstance(r.get("describe"), str) or not r["describe"].strip():
            raise CameraError(f"camera.readings.{k} needs \"describe\": where it is and what it shows")
        if r.get("type", "number") not in TYPES:
            raise CameraError(f"camera.readings.{k}.type must be one of {', '.join(TYPES)}")
    for k in ("every_s", "stale_s"):
        if k in cfg and not (isinstance(cfg[k], (int, float)) and cfg[k] > 0):
            raise CameraError(f"camera.{k} must be a positive number")
    return cfg


def grab(source, timeout_s=15):
    """One frame as bytes from a snapshot URL, a file or a command."""
    if isinstance(source, list):
        try:
            r = subprocess.run(source, capture_output=True, timeout=timeout_s)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise DeviceCallError(f"camera command failed: {e}")
        if r.returncode != 0 or not r.stdout:
            raise DeviceCallError(f"camera command exited {r.returncode}: {r.stderr.decode(errors='replace')[:200]}")
        data = r.stdout
    elif source.startswith(("http://", "https://")):
        try:
            with urllib.request.urlopen(source, timeout=timeout_s) as resp:
                data = resp.read(MAX_FRAME + 1)
        except (OSError, urllib.error.URLError) as e:
            raise DeviceCallError(f"camera snapshot failed: {e}")
    else:
        try:
            with open(source, "rb") as f:
                data = f.read(MAX_FRAME + 1)
        except OSError as e:
            raise DeviceCallError(f"camera file unreadable: {e}")
    if len(data) > MAX_FRAME:
        raise DeviceCallError("camera frame is larger than 8 MB")
    if not (data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n"):
        raise DeviceCallError("camera did not return a JPEG or PNG image")
    return data


def schema(readings):
    props = {}
    for k, r in readings.items():
        t = r.get("type", "number")
        s = {"type": [t, "null"]}
        if r.get("options"):
            s["enum"] = list(r["options"]) + [None]
        props[k] = s
    return {"type": "object", "properties": props, "required": list(readings)}


def prompt(readings):
    lines = [f"- {k}: {r['describe']}" + (f" (one of: {', '.join(map(str, r['options']))})" if r.get("options") else "")
             + (f" ({r.get('type', 'number')})") for k, r in readings.items()]
    return ("Read these values from the photo of a machine. Answer with JSON only. "
            "Use null for anything you cannot see clearly or are unsure of; never guess.\n" + "\n".join(lines))


def ask(url, model, image, readings, timeout_s=300):
    """The vision model's raw answer for one frame (a dict, possibly with wrong types)."""
    body = json.dumps({
        "model": model, "stream": False, "think": False, "format": schema(readings),
        "options": {"temperature": 0},
        "messages": [{"role": "user", "content": prompt(readings), "images": [base64.b64encode(image).decode()]}],
    }).encode()
    req = urllib.request.Request(f"{url.rstrip('/')}/api/chat", body, {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as r:
            msg = json.loads(r.read()).get("message") or {}
    except (OSError, urllib.error.URLError, ValueError) as e:
        raise DeviceCallError(f"vision model failed: {e}")
    text = (msg.get("content") or "").strip()
    if text.startswith("```"):
        text = text.strip("`").split("\n", 1)[-1]
    try:
        out = json.loads(text)
    except ValueError:
        raise DeviceCallError(f"vision model did not answer with JSON: {text[:120]!r}")
    if not isinstance(out, dict):
        raise DeviceCallError("vision model did not answer with an object")
    return out


def ask_brackets(url, model, image, readings, timeout_s=300):
    """Second question for dial readings: the two scale numbers the needle is between."""
    dials = {k: r for k, r in readings.items() if r.get("dial")}
    if not dials:
        return {}
    q = {}
    for k, r in dials.items():
        q[f"{k}__low"] = {"describe": f"{r['describe']}: the needle points between two numbers printed on the scale; the lower one", "type": "number"}
        q[f"{k}__high"] = {"describe": "the higher of those two printed numbers", "type": "number"}
    raw = ask(url, model, image, q, timeout_s)
    out = {}
    for k in dials:
        lo, hi = raw.get(f"{k}__low"), raw.get(f"{k}__high")
        if isinstance(lo, (int, float)) and isinstance(hi, (int, float)) and not isinstance(lo, bool) and not isinstance(hi, bool):
            out[k] = (min(lo, hi), max(lo, hi))
        else:
            out[k] = None
    return out


def clean(readings, raw, last=None, dt_s=None, brackets=None):
    """Checked values (None when unclear or implausible) and the reasons per field."""
    vals, why = {}, {}
    brackets = brackets or {}
    for k, r in readings.items():
        v = raw.get(k)
        t = r.get("type", "number")
        if isinstance(v, str) and t in ("number", "integer"):
            try:
                v = float(v.replace(",", ".").strip())
            except ValueError:
                v = None
        if v is None:
            vals[k], why[k] = None, "not readable"
            continue
        if t in ("number", "integer"):
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                vals[k], why[k] = None, f"not a number: {v!r}"
                continue
            v = int(round(v)) if t == "integer" else float(v)
            if ("min" in r and v < r["min"]) or ("max" in r and v > r["max"]):
                vals[k], why[k] = None, f"{v:g} outside {r.get('min', '-inf')} to {r.get('max', 'inf')}"
                continue
            if r.get("dial"):
                b = brackets.get(k)
                slack = 0.05 * (b[1] - b[0]) if b else 0
                if not b or not (b[0] - slack <= v <= b[1] + slack):
                    vals[k], why[k] = None, f"cross-check disagreed: read {v:g}, but between {b[0]:g} and {b[1]:g}" if b else "cross-check unreadable"
                    continue
            prev = (last or {}).get(k)
            if r.get("max_step") is not None and isinstance(prev, (int, float)) and abs(v - prev) > r["max_step"]:
                vals[k], why[k] = None, f"jumped from {prev:g} to {v:g} in one frame"
                continue
        elif t == "boolean":
            if isinstance(v, str) and v.lower() in ("true", "yes", "on", "lit"):
                v = True
            elif isinstance(v, str) and v.lower() in ("false", "no", "off", "unlit"):
                v = False
            if not isinstance(v, bool):
                vals[k], why[k] = None, f"not true/false: {v!r}"
                continue
        else:
            v = str(v)[:80]
            if r.get("options") and v not in r["options"]:
                vals[k], why[k] = None, f"{v!r} is not one of the options"
                continue
        vals[k] = v
    return vals, why


class Camera:
    """Reads the configured values in a background thread; read() returns the latest checked ones."""
    def __init__(self, cfg, ollama_url=None):
        self.cfg = check_config(cfg)
        self.readings = cfg["readings"]
        self.url = ollama_url or os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")
        self.model = cfg.get("model", "qwen2.5vl:3b")
        self.every_s = float(cfg.get("every_s", 30))
        self.stale_s = float(cfg.get("stale_s", max(120.0, 4 * self.every_s)))
        self.values, self.why, self.at, self.error = {}, {}, 0.0, None
        self.frames = 0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None

    def step(self):
        """Grab one frame and read it. Errors leave the old values to go stale."""
        try:
            image = grab(self.cfg["source"])
            raw = ask(self.url, self.model, image, self.readings)
            brackets = ask_brackets(self.url, self.model, image, self.readings)
        except DeviceCallError as e:
            with self._lock:
                self.error = str(e)
            return False
        with self._lock:
            dt = time.time() - self.at if self.at else None
            last = {k: v for k, v in self.values.items() if v is not None} if self.at and dt < self.stale_s else {}
            self.values, self.why = clean(self.readings, raw, last, dt, brackets)
            self.at, self.error = time.time(), None
            self.frames += 1
        return True

    def read(self):
        with self._lock:
            fresh = self.at and time.time() - self.at <= self.stale_s
            return {k: (self.values.get(k) if fresh else None) for k in self.readings}

    def report(self):
        with self._lock:
            return {"model": self.model, "frames": self.frames, "age_s": round(time.time() - self.at, 1) if self.at else None,
                    "error": self.error, "unclear": dict(self.why)}

    def start(self):
        if self._thread:
            return self

        def loop():
            while not self._stop.is_set():
                t0 = time.time()
                self.step()
                self._stop.wait(max(1.0, self.every_s - (time.time() - t0)))
        self._thread = threading.Thread(target=loop, daemon=True, name="korvena-camera")
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()


class CameraAdapter:
    """Adds camera readings to another adapter's status, or is the whole (watch-only) machine."""
    def __init__(self, device, camera, inner=None):
        self.device, self.camera, self.inner = device, camera, inner

    def call(self, name, args):
        if name == self.device.status_function:
            st = self.inner.call(name, args) if self.inner else {}
            if not isinstance(st, dict):
                st = {"status": st}
            st.update(self.camera.read())
            return st
        if self.inner is None:
            raise DeviceCallError(f"{name}: this machine is only watched through a camera, nothing can be sent to it")
        return self.inner.call(name, args)

    def reset(self, *a):
        if self.inner and hasattr(self.inner, "reset"):
            return self.inner.reset(*a)

    def __getattr__(self, k):  # inject, advance, state and the like on the inner adapter
        inner = self.__dict__.get("inner")
        if inner is None:
            raise AttributeError(k)
        return getattr(inner, k)
