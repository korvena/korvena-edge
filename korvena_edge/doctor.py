"""korvena-edge doctor: one command that checks a real device and writes a report.

  python3 -m korvena_edge doctor --device /opt/korvena-edge/device/device.json --out report.json
  add --audio to play a sentence and record 3 s from the microphone.

Each line is OK, WARN or FAIL. Send report.json back to the Korvena team.
"""
import array
import json
import re
import os
import platform
import shutil
import subprocess
import sys
import time
import urllib.request

from . import licence
from .adapters import make_adapter
from .device import Device, DeviceError


def _sh(cmd, timeout=10):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return (r.stdout or r.stderr).strip()
    except (OSError, subprocess.SubprocessError):
        return None


def _read(path):
    try:
        with open(path) as f:
            return f.read().replace("\0", "").strip()
    except OSError:
        return None


def _post(url, body, timeout):
    req = urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def _service_status():
    token = os.environ.get("KORVENA_EDGE_TOKEN")
    if not token:
        env = _read("/etc/korvena-edge/env") or ""
        token = next((l.split("=", 1)[1] for l in env.splitlines() if l.startswith("KORVENA_EDGE_TOKEN=")), "")
    from .server import local_url
    req = urllib.request.Request(f"{local_url()}/api/status", headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.load(r)
    except OSError as e:
        return f"could not read status from the service ({e}); run doctor with sudo so it can read the token"


class Report:
    def __init__(self):
        self.items, self.facts = [], {}

    def add(self, level, area, msg):
        self.items.append({"level": level, "area": area, "message": msg})
        print(f"{level:4s}  {area:8s} {msg}", flush=True)


def check_board(rep):
    model = _read("/proc/device-tree/model") or platform.node()
    mem = _read("/proc/meminfo") or ""
    ram = next((int(l.split()[1]) / 1048576 for l in mem.splitlines() if l.startswith("MemTotal")), None)
    if ram is None:
        try:
            ram = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 2**30
        except (ValueError, OSError, AttributeError):
            ram = None
    osname = next((l.split("=", 1)[1].strip('"') for l in (_read("/etc/os-release") or "").splitlines()
                   if l.startswith("PRETTY_NAME=")), platform.platform())
    rep.facts.update(board=model, arch=platform.machine(), ram_gb=round(ram, 1) if ram else None, os=osname,
                     python=platform.python_version())
    rep.add("OK", "board", f"{model}, {platform.machine()}, {rep.facts['ram_gb']} GB RAM, {osname}")
    if ram and ram < 7.5 and "Raspberry Pi" in model:
        rep.add("WARN", "board", "under 8 GB: use the 2B model or smaller")
    free = shutil.disk_usage("/").free / 1e9
    rep.add("OK" if free > 5 else "WARN", "disk", f"{free:.1f} GB free")
    thr = _sh(["vcgencmd", "get_throttled"])
    if thr and "=" in thr:
        bits = int(thr.split("=")[1], 16)
        rep.facts["throttled"] = hex(bits)
        if bits & 0x1 or bits & 0x10000:
            rep.add("FAIL", "power", "under-voltage seen: use the official 27 W USB-C supply")
        elif bits & 0x4 or bits & 0x40000:
            rep.add("WARN", "heat", "CPU was throttled: fit the Active Cooler")
        else:
            rep.add("OK", "power", "no under-voltage or throttling since boot")
    t = _read("/sys/class/thermal/thermal_zone0/temp")
    if t and t.isdigit():
        c = int(t) / 1000
        rep.facts["cpu_c"] = c
        rep.add("OK" if c < 75 else "WARN", "heat", f"CPU {c:.0f} C")


def check_device(rep, path):
    try:
        dev = Device.load(path)
    except (DeviceError, OSError) as e:
        rep.add("FAIL", "device", f"{path}: {e}")
        return None
    rep.add("OK", "device", f"{dev.name}: {len(dev.functions)} functions, emergency {dev.emergency_function or 'none'}, "
                            f"pause {dev.pause_function or 'none'}")
    is_pi = "raspberry pi" in (_read("/proc/device-tree/model") or "").lower()
    if dev.spec.get("parts") and is_pi and _sh(["systemctl", "is-active", "korvena-edge"]) == "active":
        # The service holds the GPIO lines, so ask it instead of opening them twice.
        # On a Pi the handlers refuse to load without working gpiozero, so a running service means real pins.
        rep.facts["gpio"] = "real (held by the running service)"
        rep.add("OK", "gpio", f"service is running and driving real pins for {len(dev.spec['parts'])} parts")
        st = _service_status()
        rep.add("OK" if isinstance(st, dict) else "FAIL", "status", json.dumps(st, default=str)[:160])
        return dev
    try:
        adapter = make_adapter(dev)
    except Exception as e:  # noqa: BLE001
        rep.add("FAIL", "device", f"adapter did not start: {e}")
        return dev
    mod = getattr(adapter, "module", None)
    if dev.spec.get("parts"):
        on_pi = bool(getattr(mod, "ON_PI", False))
        rep.facts["gpio"] = "real" if on_pi else "simulated"
        if on_pi:
            rep.add("OK", "gpio", f"driving real pins for {len(dev.spec['parts'])} parts")
        else:
            rep.add("FAIL" if is_pi else "WARN", "gpio", "parts are SIMULATED (fine on a laptop, wrong on the Pi)")
        chips = [c for c in os.listdir("/dev") if c.startswith("gpiochip")] if os.path.isdir("/dev") else []
        if is_pi and chips and not any(os.access(f"/dev/{c}", os.R_OK | os.W_OK) for c in chips):
            rep.add("WARN", "gpio", "this user cannot open /dev/gpiochip*: run doctor with sudo or add the user to gpio")
    if dev.status_function:
        try:
            st = adapter.call(dev.status_function, {})
            rep.add("OK", "status", json.dumps(st, default=str)[:160])
        except Exception as e:  # noqa: BLE001
            rep.add("FAIL", "status", f"{dev.status_function} failed: {e}")
    return dev


def check_licence(rep, path):
    st = os.environ.get("KORVENA_EDGE_STATE") or ("/var/lib/korvena-edge" if os.path.isdir("/var/lib/korvena-edge") else None)
    try:
        _, info = licence.select(path, st)
    except Exception as e:  # noqa: BLE001
        rep.add("FAIL", "licence", f"could not check: {e}")
        return
    rep.facts["licence"] = licence.summary(info)
    rep.add({"ok": "OK", "dev": "WARN", "grace": "WARN"}.get(info["state"], "FAIL"), "licence",
            licence.describe(info).split(": ", 1)[1])


def check_camera(rep, dev, ollama):
    """The camera answers with an image and the vision model is installed (no frame is read: that can take a minute)."""
    cam = dev.spec.get("camera")
    if not cam:
        return
    from .adapters import DeviceCallError
    from .camera import grab
    try:
        img = grab(cam["source"])
        rep.add("OK", "camera", f"frame of {len(img) // 1024} KB from {cam['source'] if isinstance(cam['source'], str) else cam['source'][0]}")
    except DeviceCallError as e:
        rep.add("FAIL", "camera", str(e))
    vision = cam.get("model", "qwen2.5vl:3b")
    try:
        with urllib.request.urlopen(f"{ollama}/api/tags", timeout=5) as r:
            names = [m["name"] for m in json.load(r).get("models", [])]
    except OSError:
        return
    if vision in names or f"{vision}:latest" in names:
        rep.add("OK", "vision model", f"{vision} installed")
    else:
        rep.add("FAIL", "vision model", f"{vision} is not installed: ollama pull {vision}")


ACCELERATORS = (
    # (path that shows it, what it is, how to run the model on it)
    ("/dev/hailo0", "Hailo NPU (Raspberry Pi AI HAT+ or M.2)",
     "language models need Hailo's own runtime; run it as an OpenAI-compatible server and use --llm-api openai"),
    ("/dev/rknpu", "Rockchip NPU (RK3588 class)",
     "run the model with RKLLM behind an OpenAI-compatible server and use --llm-api openai"),
    ("/sys/kernel/debug/rknpu", "Rockchip NPU (RK3588 class)",
     "run the model with RKLLM behind an OpenAI-compatible server and use --llm-api openai"),
    ("/dev/accel/accel0", "NPU on the Linux accel interface (Intel, AMD or similar)",
     "use the vendor's runtime (OpenVINO, Ryzen AI) behind an OpenAI-compatible server and --llm-api openai"),
    ("/dev/apex_0", "Google Coral Edge TPU", "suits vision models only; the language model stays on the CPU"),
    ("/etc/nv_tegra_release", "NVIDIA Jetson GPU", "Ollama uses it directly"),
    ("/dev/nvidia0", "NVIDIA GPU", "Ollama uses it directly; vLLM or llama-server with --llm-api openai also work"),
)


def check_accelerators(rep, exists=os.path.exists):
    found, seen = [], set()
    for path, what, how in ACCELERATORS:
        if exists(path) and what not in seen:
            seen.add(what)
            found.append(what)
            rep.add("OK", "accelerator", f"{what}: {how}")
    rep.facts["accelerators"] = found
    if not found:
        rep.add("OK", "accelerator", "none found: the model runs on the CPU")
    return found


def _mask(url):
    """Korvena-hosted model addresses carry the API key in the path: never print it."""
    return re.sub(r"(/v1/compat/)[^/]+", r"\1<key>", str(url))


def check_openai_model(rep, dev, url, model):
    from .agent import OpenAICompat
    llm = OpenAICompat(url, model)
    req = urllib.request.Request(f"{llm.url}/models", headers={"Authorization": f"Bearer {llm.key}"} if llm.key else {})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            ids = [m.get("id") for m in json.load(r).get("data", [])]
    except OSError as e:
        rep.add("FAIL", "model server", f"not reachable at {_mask(llm.url)}: {_mask(e)}")
        return
    rep.add("OK" if model in ids else "WARN", "model server",
            f"{_mask(llm.url)} serves {', '.join(map(str, ids[:3])) or 'no models'}" + ("" if model in ids else f" (not {model}; many servers ignore the name)"))
    t0 = time.time()
    try:
        r = llm.chat([{"role": "system", "content": dev.system_prompt()},
                      {"role": "user", "content": "What is the current status?"}], dev.tools())
    except (OSError, ValueError) as e:
        rep.add("FAIL", "model", f"chat failed: {e}")
        return
    dt = time.time() - t0
    calls = [c["function"]["name"] for c in r["message"].get("tool_calls") or []]
    rep.facts["model_s"] = round(dt, 1)
    rep.add("OK" if calls else "WARN", "model", f"answered in {dt:.1f} s" + (f", called {', '.join(calls)}" if calls
            else ", without a tool call (check the server's tool-calling support, e.g. llama-server --jinja)"))


def check_model(rep, dev, ollama, model, num_ctx):
    try:
        with urllib.request.urlopen(f"{ollama}/api/tags", timeout=5) as r:
            names = [m["name"] for m in json.load(r).get("models", [])]
    except OSError as e:
        rep.add("FAIL", "ollama", f"not reachable at {ollama}: {e}")
        return
    if model not in names:
        rep.add("FAIL", "model", f"{model} is not installed: ollama pull {model}")
        return
    rep.add("OK", "model", f"{model} installed")
    msgs = [{"role": "system", "content": dev.system_prompt()}]
    runs = []
    for q in ("What is the current status?", "Is everything off right now?"):
        body = {"model": model, "stream": False, "think": False, "keep_alive": -1, "tools": dev.tools(),
                "messages": msgs + [{"role": "user", "content": q}],
                "options": {"temperature": 0, "num_ctx": num_ctx, "num_predict": 48}}
        t0 = time.time()
        try:
            r = _post(f"{ollama}/api/chat", body, 900)
        except OSError as e:
            rep.add("FAIL", "speed", f"model call failed: {e}")
            return
        runs.append({"wall_s": round(time.time() - t0, 1), "load_s": round(r.get("load_duration", 0) / 1e9, 1),
                     "prompt_tokens": r.get("prompt_eval_count", 0),
                     "prompt_s": round(r.get("prompt_eval_duration", 0) / 1e9, 2),
                     "prompt_tok_s": round(r.get("prompt_eval_count", 0) / max(r.get("prompt_eval_duration", 1) / 1e9, 1e-6), 1),
                     "gen_tok_s": round(r.get("eval_count", 0) / max(r.get("eval_duration", 1) / 1e9, 1e-6), 1)})
    rep.facts["speed"] = runs
    a, b = runs
    rep.add("OK", "speed", f"first request {a['wall_s']} s (model load {a['load_s']} s, {a['prompt_tokens']} prompt tokens "
                           f"at {a['prompt_tok_s']} tokens/s)")
    lvl = "OK" if b["wall_s"] <= 10 else "WARN"
    cached = b["prompt_s"] < max(a["prompt_s"] / 3, 0.05)
    rep.add(lvl, "speed", f"next request {b['wall_s']} s: prompt took {b['prompt_s']} s vs {a['prompt_s']} s the first time "
                          f"(fixed prompt {'cached' if cached else 'NOT cached'}), {b['gen_tok_s']} tokens/s out")
    check_memory(rep, ollama, model)


def check_memory(rep, ollama, model):
    """A model that leaves too little RAM makes the board swap: replies then take minutes, not seconds."""
    try:
        with urllib.request.urlopen(f"{ollama}/api/ps", timeout=5) as r:
            loaded = {m["name"]: m for m in json.load(r).get("models", [])}
    except (OSError, ValueError):
        return
    ram = rep.facts.get("ram_gb")
    m = loaded.get(model)
    if not (m and ram):
        return
    gb = m.get("size", 0) / 2**30
    rep.facts["model_gb"] = round(gb, 1)
    share = gb / ram
    if share > 0.6:
        rep.add("FAIL", "memory", f"{model} takes {gb:.1f} of {ram:.1f} GB RAM: the board will swap and replies can "
                                  f"take minutes. Use a smaller model")
    elif share > 0.45:
        rep.add("WARN", "memory", f"{model} takes {gb:.1f} of {ram:.1f} GB RAM: replies slow down a lot if other "
                                  f"programs need memory. A smaller model is safer")
    else:
        rep.add("OK", "memory", f"{model} takes {gb:.1f} of {ram:.1f} GB RAM")


def check_services(rep, dev):
    if not shutil.which("systemctl"):
        return
    names = ["ollama", "korvena-edge"] + (["korvena-edge-voice"] if (dev and (dev.spec.get("voice") or {}).get("enabled")) else [])
    for n in names:
        state = _sh(["systemctl", "is-active", n]) or "unknown"
        rep.add("OK" if state == "active" else "WARN", "service", f"{n}: {state}")


def check_audio(rep, dev, vosk_model, mic, live):
    voice = (dev.spec.get("voice") or {}) if dev else {}
    if not (voice.get("enabled") or live):
        return
    for tool in ("arecord", "aplay"):
        if not shutil.which(tool):
            rep.add("FAIL", "audio", f"{tool} missing: sudo apt install alsa-utils")
            return
    caps = [l for l in (_sh(["arecord", "-l"]) or "").splitlines() if l.startswith("card")]
    outs = [l for l in (_sh(["aplay", "-l"]) or "").splitlines() if l.startswith("card")]
    rep.facts.update(mics=caps, speakers=outs)
    rep.add("OK" if caps else "FAIL", "audio", f"microphones: {'; '.join(caps) or 'none found (plug in a USB mic)'}")
    rep.add("OK" if outs else "FAIL", "audio", f"speakers: {'; '.join(outs) or 'none found'}")
    tts = "piper" if os.environ.get("KORVENA_EDGE_PIPER_VOICE") and shutil.which("piper") else ("espeak-ng" if shutil.which("espeak-ng") else None)
    rep.add("OK" if tts else "FAIL", "audio", f"text to speech: {tts or 'missing (sudo apt install espeak-ng)'}")
    rep.add("OK" if os.path.isdir(vosk_model) else "FAIL", "audio", f"speech model {vosk_model}: "
            f"{'present' if os.path.isdir(vosk_model) else 'missing (run install.sh)'}")
    if live and caps and tts:
        from .voice import speak
        speak("Korvena audio test. Say something after the beep.")
        cmd = ["arecord", "-q", "-f", "S16_LE", "-r", "16000", "-c", "1", "-t", "raw", "-d", "3"] + (["-D", mic] if mic else [])
        try:
            raw = subprocess.run(cmd, capture_output=True, timeout=10).stdout
        except (OSError, subprocess.SubprocessError) as e:
            rep.add("FAIL", "audio", f"recording failed: {e}")
            return
        samples = array.array("h", raw[: len(raw) // 2 * 2])
        peak = max((abs(s) for s in samples), default=0) / 32768
        rep.facts["mic_peak"] = round(peak, 3)
        rep.add("OK" if peak > 0.05 else "WARN", "audio",
                f"recorded 3 s, peak level {peak:.0%}{'' if peak > 0.05 else ' (too quiet: check the mic or alsamixer)'}")


def run(args):
    rep = Report()
    print("Korvena Edge doctor\n", flush=True)
    check_board(rep)
    check_accelerators(rep)
    dev = check_device(rep, args.device)
    if dev:
        check_licence(rep, args.device)
        model = args.model or os.environ.get("KORVENA_EDGE_MODEL") or dev.model
        from .agent import make_llm
        if model and make_llm(args.ollama, model, api=getattr(args, "llm_api", None)).api == "openai":
            check_openai_model(rep, dev, args.ollama, model)
        elif model:
            check_model(rep, dev, args.ollama, model, args.num_ctx)
            check_camera(rep, dev, args.ollama)
        else:
            rep.add("FAIL", "model", "no model named in device.json or KORVENA_EDGE_MODEL")
    if dev and (dev.spec.get("adapter") or {}).get("type") == "safety-core":
        from .safety_link import diagnose
        for level, msg in diagnose(dev, say=lambda *a: None):
            rep.add(level, "controller", msg)
    check_services(rep, dev)
    check_audio(rep, dev, args.vosk_model, args.mic, args.audio)
    fails = sum(i["level"] == "FAIL" for i in rep.items)
    warns = sum(i["level"] == "WARN" for i in rep.items)
    print(f"\n{fails} failed, {warns} warnings.")
    if args.out:
        with open(args.out, "w") as f:
            json.dump({"ts": time.time(), "python": sys.version.split()[0], "facts": rep.facts, "checks": rep.items}, f, indent=2)
        print(f"Report written to {args.out}")
    return 1 if fails else 0
