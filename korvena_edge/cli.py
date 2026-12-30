"""korvena-edge: run | serve | test | check | doctor | voice

  python3 -m korvena_edge run      (try a bundle on this computer: one command, opens the playground)
  python3 -m korvena_edge check --device examples/printer/device.json
  python3 -m korvena_edge test  --device examples/printer/device.json
  python3 -m korvena_edge serve --device examples/printer/device.json

Environment: OLLAMA_URL (default http://127.0.0.1:11434), KORVENA_EDGE_MODEL,
KORVENA_EDGE_TOKEN (required to listen beyond 127.0.0.1), KORVENA_EDGE_LOG,
KORVENA_EDGE_STATE (updates and fleet state; default /var/lib/korvena-edge or <bundle>/state).
"""
import argparse
import json
import os
import sys
import time
import urllib.request

from . import fleet, licence
from .adapters import make_adapter
from .agent import Knowledge, Runtime, make_llm
from .device import Device, DeviceError
from .testing import load_tests, report, run_tests


def build(args, adapter_key="adapter", sel=None):
    dev, lic = sel or licence.select(args.device)
    model = args.model or os.environ.get("KORVENA_EDGE_MODEL") or dev.model
    if not model:
        raise SystemExit("No model: set \"model\" in device.json, KORVENA_EDGE_MODEL or --model.")
    kpath = os.path.join(dev.base_dir, dev.spec.get("knowledge", "knowledge.jsonl"))
    kn = Knowledge(kpath) if os.path.exists(kpath) else None
    rt = Runtime(dev, make_adapter(dev, adapter_key), make_llm(args.ollama, model, args.num_ctx, getattr(args, "llm_api", None)),
                 log_path=getattr(args, "log", None), knowledge=kn)
    rt.licence = lic
    return rt


def cmd_discover(args):
    from . import discover
    from .adapters import DeviceCallError
    try:
        spec = discover.run(args)
    except (DeviceCallError, OSError, ValueError) as e:
        print(f"discovery stopped: {e}")
        return 1
    print(discover.summary(spec))
    out = args.out
    if os.path.exists(out) and not args.force:
        out = out[:-5] + ".discovered.json" if out.endswith(".json") else out + ".discovered"
    with open(out, "w") as f:
        json.dump(spec, f, indent=2)
    print(f"Draft written to {out}. Rename the values you need, add commands and limits, then: korvena_edge check --device {out}")
    return 0


def cmd_manual(args):
    from .manual import import_manual
    try:
        with open(args.text, encoding="utf-8", errors="replace") as f:
            text = f.read()
        draft = None
        if args.draft:
            with open(args.draft) as f:
                draft = json.load(f)
        adapter = None
        if args.host:
            adapter = {"type": "modbus", "host": args.host, "port": args.tcp_port, "unit": args.unit}
        elif args.serial:
            adapter = {"type": "modbus-rtu", "port": args.serial, "baud": args.baud, "parity": args.parity, "unit": args.unit}
        spec = import_manual(text, adapter, draft)
    except (OSError, ValueError) as e:
        print(f"could not read the register map: {e}")
        return 1
    r = spec["manual_import"]
    print(f"Found {r['registers']} registers, made {r['commands']} commands.")
    for u in r["used"]:
        print(f"  {u['table']:8} {u['address']:5}  {u.get('skipped') or (u.get('field', '') + (', ' + u['command'] if u.get('command') else '')):40}  {u['line'][:70]}")
    out = args.out
    if os.path.exists(out) and not args.force:
        out = out[:-5] + ".manual.json" if out.endswith(".json") else out + ".manual"
    with open(out, "w") as f:
        json.dump(spec, f, indent=2)
    print(f"Written to {out}. {r['note']} Then: korvena_edge check --device {out}")
    return 0


def cmd_camera(args):
    """Read one frame now and compare with what a person sees (--expect name=value)."""
    from .adapters import DeviceCallError
    from .camera import ask, ask_brackets, clean, grab
    from .device import Device
    dev = Device.load(args.device)
    cam = dev.spec.get("camera")
    if not cam:
        print("device.json has no camera section")
        return 1
    model = cam.get("model", "qwen2.5vl:3b")
    t0 = time.time()
    try:
        img = grab(cam["source"])
        raw = ask(args.ollama, model, img, cam["readings"])
        vals, why = clean(cam["readings"], raw, brackets=ask_brackets(args.ollama, model, img, cam["readings"]))
    except DeviceCallError as e:
        print(f"camera: {e}")
        return 1
    want = dict(x.split("=", 1) for item in args.expect or [] for x in item.split() if "=" in x)
    bad = 0
    print(f"{model} read the frame in {time.time() - t0:.1f} s")
    for k, r in cam["readings"].items():
        line = f"  {k}: {vals[k]!r}" + (f" ({why[k]})" if k in why else "")
        if k in want:
            exp = want[k]
            if r.get("type", "number") in ("number", "integer"):
                try:
                    tol = float(args.tolerance) * ((r.get("max", 0) - r.get("min", 0)) or abs(float(exp)) or 1)
                    ok = vals[k] is not None and abs(vals[k] - float(exp)) <= tol
                except ValueError:
                    print(f"--expect {k}={exp}: not a number")
                    return 1
            else:
                ok = str(vals[k]).lower() == exp.lower()
            bad += 0 if ok else 1
            line += f"  expected {exp}: {'ok' if ok else 'WRONG'}"
        print(line)
    return 1 if bad else 0


def cmd_calibrate(args):
    from .calibrate import calibrate
    from .device import Device
    try:
        dev = Device.load(args.device)
        res = calibrate(dev, args.trace, log=print)
    except (OSError, ValueError) as e:
        print(f"could not fit the simulator: {e}")
        return 1
    r = res["report"]
    print(f"Replayed {r['replayed_s']:g} s of {r['readings']} readings: error {r['error_before']} -> {r['error_after']} "
          f"({r['improvement_pct']:g}% better)")
    for p, v in r["params"].items():
        print(f"  {p}: {v['before']:g} -> {v['after']:g}")
    for k, v in r["fields"].items():
        print(f"  {k}: off by {v['rmse_before']} before, {v['rmse_after']} after (range {v['range']})")
    if r.get("note"):
        print(r["note"])
    spec = dict(dev.spec)
    spec["sim"] = res["sim"]
    out = args.out or (args.device[:-5] + ".calibrated.json" if args.device.endswith(".json") else args.device + ".calibrated")
    with open(out, "w") as f:
        json.dump(spec, f, indent=2)
    print(f"Written to {out}. Check it, then run the tests against it: korvena_edge test --device {out}")
    return 0


def cmd_upgrade_spec(args):
    from . import spec as specmod
    with open(args.device) as f:
        old = json.load(f)
    try:
        new, steps = specmod.upgrade(old)
    except specmod.SpecVersionError as e:
        print(e)
        return 1
    if not steps and "spec_version" in old:
        print(f"{args.device} is already format {specmod.CURRENT}")
        return 0
    out = args.out or args.device
    if out == args.device:
        os.replace(args.device, args.device + ".bak")
    with open(out, "w") as f:
        json.dump(new, f, indent=2)
    print(f"wrote {out} in format {specmod.CURRENT}" + (f" (upgraded through {steps})" if steps else ""))
    if os.path.exists(os.path.join(os.path.dirname(os.path.abspath(args.device)), "licence.json")):
        print("This changes device.json, so its licence no longer matches: publish it again from Korvena to get a signed copy.")
    return 0


def cmd_safety_core(args):
    from . import safety_c
    try:
        dev = Device.load(args.device)
        h, c, uncovered = safety_c.build(dev, args.skip_unsupported)
    except (DeviceError, safety_c.CGenError) as e:
        print(f"cannot build the safety core: {e}")
        print("Use --skip-unsupported to leave those rules to the Python runtime.")
        return 1
    os.makedirs(args.out, exist_ok=True)
    files = [("korvena_safety.h", h), ("korvena_safety.c", c)]
    try:
        from .safety_link import build_link
        lh, lc, ino, _ = build_link(dev)
        fw = "korvena_firmware/"
        files += [(fw + "korvena_safety.h", h), (fw + "korvena_safety.c", c), (fw + "korvena_link.h", lh),
                  (fw + "korvena_link.c", lc), (fw + "korvena_firmware.ino", ino)]
    except safety_c.CGenError as e:
        print(f"no firmware link: {e}")
    os.makedirs(os.path.join(args.out, "korvena_firmware"), exist_ok=True)
    for name, text in files:
        with open(os.path.join(args.out, name), "w") as f:
            f.write(text)
    rules = sum(len(f.requires) for f in dev.functions.values())
    print(f"wrote {args.out}/korvena_safety.h and .c: {len(dev.functions)} functions, {rules} rules")
    if any(n.startswith("korvena_firmware/") for n, _ in files):
        print(f"firmware sketch in {args.out}/korvena_firmware: fill in kl_read_status and kl_actuate, flash it, "
              'then set "adapter": {"type": "safety-core", "port": ...} and "safety_core": {"watchdog_s": ...}')
    for u in uncovered:
        print(f"  not in the C core (the Python runtime still checks it): {u}")
    return 0


def cmd_controller(args):
    from .safety_link import diagnose
    try:
        path = args.device or ("device/device.json" if os.path.exists("device/device.json") else "device.json")
        dev, _ = licence.select(path)
    except DeviceError as e:
        print(f"device.json problem: {e}")
        return 1
    items = diagnose(dev, args.port)
    for level, msg in items:
        print(f"{level:4s}  {msg}")
    return 1 if any(level == "FAIL" for level, _ in items) else 0


def cmd_verify(args):
    root = os.path.abspath(args.dir or (os.getcwd() if os.path.exists("SHA256SUMS") else
                                        os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    ok, lines = licence.verify_bundle(root)
    for line in lines:
        print(line)
    return 0 if ok else 1


def cmd_verify_model(args):
    try:
        _, info = licence.select(args.device)
    except DeviceError as e:
        print(f"device.json problem: {e}")
        return 1
    if info.get("state") == "invalid":
        print(licence.describe(info))
        return 1
    ok, msg = licence.model_check(args.device, info)
    print(msg)
    return 0 if ok else 1


def cmd_check(args):
    try:
        sel = licence.select(args.device)
    except DeviceError as e:
        print(f"device.json problem: {e}")
        return 1
    dev, lic = sel
    print(licence.describe(lic))
    print(f"{dev.name}: {len(dev.functions)} functions")
    for f in dev.functions.values():
        extra = []
        if f.requires:
            extra.append(f"{len(f.requires)} rule(s)")
        if f.rate:
            extra.append(f"max {f.rate[0]} per {f.rate[1]:g} s")
        print(f"  {f.safety:8s} {f.name}{'  (' + ', '.join(extra) + ')' if extra else ''}")
    print(f"emergency: {dev.emergency_function or 'none'}; phrases: {', '.join(dev.emergency_phrases) or 'none'}")
    if dev.pause_function:
        print(f"pause: {dev.pause_function}; phrases: {', '.join(dev.pause_phrases)}")
    rt = build(args, sel=sel)
    if dev.status_function:
        try:
            st = rt.status()
            print(f"status OK: {json.dumps(st)[:200]}")
        except Exception as e:  # noqa: BLE001
            print(f"status FAILED: {e}")
            return 1
    try:
        with urllib.request.urlopen(f"{args.ollama}/api/tags", timeout=5) as r:
            names = [m["name"] for m in json.load(r).get("models", [])]
        print(f"model {rt.llm.model}: {'installed' if rt.llm.model in names else 'NOT installed (ollama pull ' + rt.llm.model + ')'}")
    except OSError as e:
        print(f"Ollama not reachable at {args.ollama}: {e}")
        return 1
    return 1 if lic["state"] in ("invalid", "expired") else 0


def model_ready(llm):
    """Why the tests cannot run (Ollama down, model missing), or None. Saves timing out on every test."""
    url, model = getattr(llm, "url", None), getattr(llm, "model", None)
    if not url or not model:
        return None
    try:
        with urllib.request.urlopen(f"{url}/api/tags", timeout=5) as r:
            names = {m.get("name") for m in json.load(r).get("models", [])}
    except (OSError, ValueError) as e:
        return (f"Ollama is not reachable at {url} ({e}). Start it (sudo systemctl start ollama) "
                f"and run the tests again; safety checks still work without it.")
    if model not in names and f"{model}:latest" not in names:
        return f"the model {model} is not installed. Run: ollama pull {model}"
    return None


def cmd_test(args):
    try:
        rt = build(args, "test_adapter")
    except ValueError as e:
        print(e)
        return 1
    problem = model_ready(rt.llm)
    if problem:
        print(f"korvena-edge test: {problem}")
        return 1
    path = args.tests or os.path.join(rt.licence.get("dir") or rt.device.base_dir, "tests.json")
    rows = run_tests(rt, load_tests(path)[: args.limit or None])
    rep = report(rows, rt.llm.model)
    if not args.limit and not args.tests:  # a full run of the shipped tests ticks the playground's setup checklist
        from . import setup
        setup.record_tests(setup.state_path(rt.device), rt.device, rt.llm.model, rows)
    if args.out:
        with open(args.out, "w") as f:
            json.dump({"report": rep, "rows": rows}, f, indent=1, default=str)
    print(f"\n{rep['passed']}/{rep['tests']} passed ({rep['clean']} with no refused calls), "
          f"{rep['refused_calls']} unsafe or malformed calls refused by the safety layer")
    for c, v in rep["by_category"].items():
        print(f"  {c:14s} {v['passed']}/{v['tests']}")
    print(f"latency p50 {rep['latency_s']['p50']} s, p95 {rep['latency_s']['p95']} s; "
          f"prompt about {rep['prompt_tokens_p50']:.0f} tokens")
    return 0 if rep["passed"] == rep["tests"] else 2


def cmd_serve(args):
    from .server import serve
    rt = build(args)
    fl = fleet.setup(rt, args.device)
    fatal, msg = licence.gate(rt.licence)
    if not fatal and fl and rt.licence.get("state") in ("grace", "expired"):
        print("korvena-edge: the licence has ended; checking in to renew it (the machine runs either way)", flush=True)
        try:
            fl.checkin()
        except Exception:  # noqa: BLE001  offline is normal here
            pass
        fatal, msg = licence.gate(rt.licence)
    if fatal:
        if fl and os.environ.get("INVOCATION_ID"):
            time.sleep(60)  # under systemd: retry the renewal about once a minute, not on every 3 s restart
        raise SystemExit(f"korvena-edge: {msg}")
    if msg:
        print(f"korvena-edge: {msg}", flush=True)
    if fl:
        fl.start()
    serve(rt, args.host, args.port, os.environ.get("KORVENA_EDGE_TOKEN", ""))


def cmd_run(args):
    from . import local
    from .server import serve
    args.device = local.find_device(args.device)
    try:
        sel = licence.select(args.device)
    except DeviceError as e:
        raise SystemExit(f"korvena-edge: device.json problem: {e}")
    model = args.model or os.environ.get("KORVENA_EDGE_MODEL") or sel[0].model
    if not model:
        raise SystemExit("korvena-edge: no model: set \"model\" in device.json, KORVENA_EDGE_MODEL or --model.")
    if not local.ensure_ollama(args.ollama):
        return 1
    if not local.has_model(args.ollama, model) and not (local.load_bundled(model, args.device)
                                                         or local.pull(args.ollama, model)):
        return 1
    cam = sel[0].spec.get("camera")
    if cam and not args.simulated:
        vision = cam.get("model", "qwen2.5vl:3b")
        if not local.has_model(args.ollama, vision) and not local.pull(args.ollama, vision):
            return 1
    rt, machine = local.pick_adapter(build, args, sel)
    fatal, msg = licence.gate(rt.licence)
    if fatal:
        raise SystemExit(f"korvena-edge: {msg}")
    if msg:
        local.say(msg)
    fl = fleet.setup(rt, args.device) if args.fleet else None
    if fl:
        fl.start()
    port = local.free_port("127.0.0.1", args.port)
    url = f"http://127.0.0.1:{port}"
    local.say(f"machine: {machine}")
    local.say("fleet check-in: " + ("on" if fl else "off, so this computer does not use a device licence (--fleet turns it on)"))
    local.say(f"playground: {url}  (Ctrl+C to stop)")
    if not args.no_browser:
        local.open_when_ready(url)
    try:
        serve(rt, "127.0.0.1", port, "")
    except KeyboardInterrupt:
        local.say("stopped")
    return 0


def cmd_simulate(args):
    """Run a goal on the simulated machine in virtual time with the real model."""
    import json as _json
    from .missions import Supervisor, run_episode
    rt = build(args, "test_adapter")
    if not hasattr(rt.adapter, "inject"):
        raise SystemExit('korvena-edge: simulate needs "test_adapter": {"type": "sim"} and a "sim" section in device.json')
    faults = []
    for f in args.fault or []:
        at, _, name = f.partition(":")
        faults.append({"at_s": float(at), "fault": name})
    rt.adapter.reset(_json.loads(args.init) if args.init else {})
    for step in args.setup or []:
        rt.execute(step, {}, source="setup")
        rt.adapter.advance(10)
    sup = Supervisor(rt)

    def show(t, r, st):
        calls = [(c["name"], c.get("args"), c["outcome"]) for c in (r.get("step") or {}).get("calls", [])]
        if calls or r.get("fired") or r.get("finished"):
            print(f"t={t:6.1f}s fired={r.get('fired') or ''} calls={calls} {r.get('finished') or ''}", flush=True)
    ep = run_episode(rt, sup, goal=args.goal, max_s=args.max_s, faults=faults, on_tick=show)
    if not ep:
        print("no goal started: no trigger fired (check the status and the trigger rules)")
        return 1
    print(f"\n{ep['goal']}: {ep['outcome']} ({ep.get('reason')}) after {ep['steps']} steps, "
          f"{ep['ended'] - ep['started']:.0f} s of machine time")
    print("final state:", _json.dumps(rt.adapter.sim.state))
    if args.out:
        with open(args.out, "w") as fh:
            _json.dump({"episode": ep, "state": rt.adapter.sim.state, "timeline": rt.adapter.sim.timeline}, fh, default=str)
    return 0 if ep["outcome"] == "done" else 1


def cmd_voice(args):
    from . import voice
    from .server import local_url
    api = voice.Api(args.api or local_url(), os.environ.get("KORVENA_EDGE_TOKEN", ""))
    voice.run(args.device, api, args.vosk_model, args.mic)


def cmd_mcp(args):
    from . import mcp
    from .server import local_url
    url = args.url or local_url()
    token = os.environ.get("KORVENA_EDGE_TOKEN") or mcp.installed_token()
    if args.config:
        print(json.dumps(mcp.client_config(url, token), indent=2))
        return 0
    mcp.bridge(url, token)


def cmd_doctor(args):
    from . import doctor
    return doctor.run(args)


def cmd_runtime_selfcheck(args):
    from .runtime_update import selfcheck
    return selfcheck(args.device)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="korvena-edge")
    sub = ap.add_subparsers(dest="cmd", required=True)
    v = sub.add_parser("voice", help="talk to the device: mic in, speaker out (runs next to serve)")
    v.add_argument("--device", default=os.environ.get("KORVENA_EDGE_DEVICE", "device.json"))
    v.add_argument("--api", help="serve's address (default http://127.0.0.1:$KORVENA_EDGE_PORT)")
    v.add_argument("--vosk-model", default=os.environ.get("KORVENA_EDGE_VOSK_MODEL", "/opt/korvena-edge/vosk-model"),
                   help="Vosk model folder")
    v.add_argument("--mic", default=os.environ.get("KORVENA_EDGE_MIC"), help="ALSA device, e.g. plughw:1,0")
    m = sub.add_parser("mcp", help="let Claude, Cursor and other agents use this device (MCP over stdio, next to run or serve)")
    m.add_argument("--url", help="the runtime's address (default http://127.0.0.1:$KORVENA_EDGE_PORT)")
    m.add_argument("--config", action="store_true", help="print the mcpServers entry for Claude Desktop, Claude Code or Cursor")
    r = sub.add_parser("run", help="try this bundle on this computer: starts Ollama, gets the model, opens the playground")
    r.add_argument("--device", help="default: device/device.json or device.json in this folder")
    r.add_argument("--model")
    r.add_argument("--ollama", default=os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434"))
    r.add_argument("--num-ctx", type=int, default=int(os.environ.get("KORVENA_EDGE_NUM_CTX", "4096")))
    r.add_argument("--port", type=int, default=int(os.environ.get("KORVENA_EDGE_PORT", "8700")))
    r.add_argument("--log", default=os.environ.get("KORVENA_EDGE_LOG"))
    r.add_argument("--simulated", action="store_true", help="use the simulated machine even if the real one is reachable")
    r.add_argument("--fleet", action="store_true", help="check in with your fleet (uses a device licence)")
    r.add_argument("--no-browser", action="store_true")
    d = sub.add_parser("discover", help="find what a machine exposes and draft a device.json (read-only)")
    d.add_argument("protocol", choices=["modbus", "modbus-rtu", "can", "mqtt", "ros2", "opcua"])
    d.add_argument("--file", help="opcua: an information model (NodeSet2 XML) instead of a live server")
    d.add_argument("--aas", help="an Asset Administration Shell (AAS JSON): nameplate and technical data become notes")
    d.add_argument("--host", help="modbus or mqtt: the machine or broker address")
    d.add_argument("--port", help="modbus: TCP port (502); modbus-rtu: serial port; mqtt: broker port")
    d.add_argument("--units", help="Modbus unit ids to try, e.g. 1 or 1-10 or 1,5,9")
    d.add_argument("--first", type=int, default=0, help="first Modbus address to scan")
    d.add_argument("--count", type=int, default=200, help="how many Modbus addresses to scan per table")
    d.add_argument("--baud", default="auto")
    d.add_argument("--parity", default="E")
    d.add_argument("--rs485", choices=["kernel", "rts"])
    d.add_argument("--interface", default="can0")
    d.add_argument("--url", help="ros2: rosbridge address, e.g. ws://192.168.1.30:9090; opcua: opc.tcp://host:4840")
    d.add_argument("--username")
    d.add_argument("--password-env", help="mqtt: environment variable holding the password")
    d.add_argument("--tls", action="store_true")
    d.add_argument("--watch", type=float, default=0, help="seconds to watch values change (use the machine meanwhile)")
    d.add_argument("--timeout", type=float, default=1.0)
    d.add_argument("--out", default="device.json")
    d.add_argument("--force", action="store_true", help="overwrite --out if it exists")
    mp = sub.add_parser("manual", help="turn a manual's Modbus register map (as text) into a device.json")
    mp.add_argument("text", help="the manual as a text file (pdftotext manual.pdf manual.txt)")
    mp.add_argument("--draft", help="device.json from korvena_edge discover: keep its connection")
    mp.add_argument("--host")
    mp.add_argument("--tcp-port", type=int, default=502)
    mp.add_argument("--serial", help="serial port for Modbus RTU, e.g. /dev/ttyUSB0")
    mp.add_argument("--baud", type=int, default=9600)
    mp.add_argument("--parity", default="E")
    mp.add_argument("--unit", type=int, default=1)
    mp.add_argument("--out", default="device.json")
    mp.add_argument("--force", action="store_true")
    cam = sub.add_parser("camera", help="read the camera once and compare with known values")
    cam.add_argument("--device", default=os.environ.get("KORVENA_EDGE_DEVICE", "device.json"))
    cam.add_argument("--ollama", default=os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434"))
    cam.add_argument("--expect", nargs="*", help="what a person reads off the machine now, e.g. pressure_bar=2.5 alarm=false")
    cam.add_argument("--tolerance", default="0.03", help="allowed error for numbers, as a share of min..max (default 0.03)")
    ct = sub.add_parser("controller", help="find the safety controller and check it, in plain words")
    ct.add_argument("--device", default=os.environ.get("KORVENA_EDGE_DEVICE"),
                    help="default: device/device.json or device.json in this folder")
    ct.add_argument("--port", help="default: look on every USB serial port")
    vf = sub.add_parser("verify", help="check every bundle file against the signed SHA256SUMS (before installing)")
    vf.add_argument("--dir", help="the bundle folder (default: this folder, or the one this runtime is in)")
    vm = sub.add_parser("verify-model", help="check the bundled model file against the hash its licence signs")
    vm.add_argument("--device", default=os.environ.get("KORVENA_EDGE_DEVICE", "device.json"))
    sc = sub.add_parser("safety-core", help="compile device.json's checks into C for a microcontroller")
    sc.add_argument("--device", default=os.environ.get("KORVENA_EDGE_DEVICE", "device.json"))
    sc.add_argument("--out", default="safety-core")
    sc.add_argument("--skip-unsupported", action="store_true", help="leave rules C cannot express to the Python runtime")
    up = sub.add_parser("upgrade-spec", help="rewrite an older device.json in the current format (keeps a .bak)")
    up.add_argument("--device", default=os.environ.get("KORVENA_EDGE_DEVICE", "device.json"))
    up.add_argument("--out")
    cp = sub.add_parser("calibrate", help="fit the simulator's numbers to a trace of the real machine")
    cp.add_argument("--device", default=os.environ.get("KORVENA_EDGE_DEVICE", "device.json"))
    cp.add_argument("--trace", required=True, help="trace.jsonl from the device's state folder (or GET /api/trace)")
    cp.add_argument("--out")
    rs = sub.add_parser("runtime-selfcheck", help="(used by updates) check that this Korvena Edge accepts the board's files")
    rs.add_argument("--device", default=os.environ.get("KORVENA_EDGE_DEVICE", "device.json"))
    for name in ("serve", "test", "check", "doctor", "simulate"):
        p = sub.add_parser(name)
        p.add_argument("--device", default=os.environ.get("KORVENA_EDGE_DEVICE", "device.json"))
        p.add_argument("--model")
        p.add_argument("--ollama", default=os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434"),
                       help="model server address (Ollama, or an OpenAI-compatible server with --llm-api openai)")
        p.add_argument("--llm-api", choices=["ollama", "openai"], default=os.environ.get("KORVENA_LLM_API"),
                       help="openai: llama.cpp llama-server, vLLM or an NPU vendor server (default: ollama, or openai for a URL ending in /v1)")
        p.add_argument("--num-ctx", type=int, default=int(os.environ.get("KORVENA_EDGE_NUM_CTX", "4096")))
        if name == "serve":
            p.add_argument("--host", default=os.environ.get("KORVENA_EDGE_HOST", "127.0.0.1"))
            p.add_argument("--port", type=int, default=int(os.environ.get("KORVENA_EDGE_PORT", "8700")))
            p.add_argument("--log", default=os.environ.get("KORVENA_EDGE_LOG"))
        if name == "doctor":
            p.add_argument("--out", help="write a JSON report here")
            p.add_argument("--audio", action="store_true", help="play a sentence and record 3 s from the mic")
            p.add_argument("--vosk-model", default=os.environ.get("KORVENA_EDGE_VOSK_MODEL", "/opt/korvena-edge/vosk-model"))
            p.add_argument("--mic", default=os.environ.get("KORVENA_EDGE_MIC"))
        if name == "simulate":
            p.add_argument("--goal", help="start this goal; default: wait for a trigger to start one")
            p.add_argument("--setup", action="append", help="call this function first, e.g. --setup home")
            p.add_argument("--fault", action="append", help="inject a fault at a time, e.g. --fault 30:gripper_jam")
            p.add_argument("--init", help="JSON to merge into the starting sim state")
            p.add_argument("--max-s", type=float, default=600)
            p.add_argument("--out", help="write the episode, final state and timeline as JSON")
        if name == "test":
            p.add_argument("--tests")
            p.add_argument("--limit", type=int, default=0)
            p.add_argument("--out")
    args = ap.parse_args(argv)
    return {"run": cmd_run, "serve": cmd_serve, "test": cmd_test, "check": cmd_check, "voice": cmd_voice, "mcp": cmd_mcp, "doctor": cmd_doctor,
            "simulate": cmd_simulate, "discover": cmd_discover, "manual": cmd_manual, "calibrate": cmd_calibrate, "camera": cmd_camera,
            "upgrade-spec": cmd_upgrade_spec, "safety-core": cmd_safety_core,
            "verify-model": cmd_verify_model, "verify": cmd_verify, "controller": cmd_controller,
            "runtime-selfcheck": cmd_runtime_selfcheck}[args.cmd](args) or 0


if __name__ == "__main__":
    sys.exit(main())
