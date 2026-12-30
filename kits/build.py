"""Build and check the DIY kits, then write the site data.

    python3 kits/build.py          writes src/data/diy-kits.json and public/kits/<key>.json
    python3 kits/build.py --out D  writes D/<key>/device.json + tests.json (open-source layout)

For every kit: the device file from its parts (edge parts.py), its rules applied as board checks
(edge guidance.py, every rule sentence must be enforced), the device file loads, and every action
runs against the generated handlers.py in simulation. Any failure stops the build.
"""
import ast
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "edge"))
sys.path.insert(0, ROOT)  # the open-source repo keeps korvena_edge/ at its root
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from catalog import KITS  # noqa: E402
from korvena_edge.device import Device  # noqa: E402
from korvena_edge.guidance import apply_guidance  # noqa: E402
from korvena_edge.parts import handlers_from_parts, spec_from_parts, tests_from_parts  # noqa: E402

def _duration(s):
    s = int(s)
    if s >= 3600 and s % 1800 == 0:
        h = s / 3600
        return f"{h:g} hour" + ("" if h == 1 else "s")
    if s >= 120 and s % 60 == 0:
        return f"{s // 60} minutes"
    return f"{s} seconds"


# Safety notes shown at the top of a kit page ("Before you build"), by part kind and by kit.
WARN_KIND = {
    "lock": "A solenoid lock stays locked without power. Keep a mechanical key or a manual release.",
    "heater": "Use a heater with its own thermostat or thermal cutoff, so it stops even if the Pi or the code fails.",
}
WARN_KIT = {
    "fume-extractor": "The MQ-2 module is not a smoke alarm. Keep a certified smoke alarm in the room.",
    "enclosure-watch": "The MQ-2 module is not a smoke alarm. Keep a certified smoke alarm near the printer.",
    "battery-charger-guard": "Use a charger with its own protection. Never charge lithium batteries unattended or on anything that burns.",
    "laser-cat-toy": "Use a Class 1 or Class 2 laser only. An adult sets the angles and checks the dot can never reach eye height.",
    "pet-door": "Make sure the latch can never trap or pinch a pet, and that the door still opens by hand.",
}


HEADER_PIN = {2: 3, 3: 5, 4: 7, 17: 11, 27: 13, 22: 15, 10: 19, 9: 21, 11: 23, 5: 29, 6: 31, 13: 33, 19: 35, 26: 37,
              14: 8, 15: 10, 18: 12, 23: 16, 24: 18, 25: 22, 8: 24, 7: 26, 12: 32, 16: 36, 20: 38, 21: 40}
PIN_FIELDS = ("pin", "trigger", "echo", "left_forward", "left_backward", "right_forward", "right_backward")
BUY = {
    "light": "LED with a 220 ohm resistor (or a 5 V LED module)",
    "dimmable_light": "12 V LED strip with an IRF520 MOSFET module",
    "relay": "5 V relay module, opto-isolated (low-voltage loads only)",
    "fan": "5 V or 12 V DC fan with an IRF520 MOSFET module (or a 5 V relay module)",
    "pump": "5 V mini water pump with an IRF520 MOSFET module, and tubing",
    "motor": "DC gear motor with an IRF520 MOSFET module and a 1N4007 flyback diode",
    "valve": "12 V normally-closed solenoid valve with a relay module",
    "heater": "12 V heater with a relay module",
    "lock": "12 V solenoid lock with a relay module",
    "buzzer": "Active buzzer module (3.3 V)",
    "button": "Push button (one leg to the pin, one to GND)",
    "motion": "HC-SR501 PIR motion sensor",
    "door": "Magnetic reed switch (door or window sensor)",
    "temperature": "DS18B20 temperature probe with a 4.7 kOhm resistor",
    "mic": "USB microphone",
    "speaker": "USB speaker (or a powered speaker on the 3.5 mm jack)",
    "servo": "SG90 micro servo",
    "distance": "HC-SR04 ultrasonic sensor with 1 kOhm and 2 kOhm resistors",
    "drive": "2WD robot chassis with two TT gear motors, a DRV8833 or L298N motor driver and a 4xAA battery holder",
}
CATEGORIES = ["Garden", "Home", "Kitchen", "Pets", "Robots", "Workshop", "Learning", "Care", "Energy", "Security", "Business"]


def args_for(f, status):
    props = (f.get("parameters") or {}).get("properties", {})
    out = {}
    for k in (f.get("parameters") or {}).get("required", []):
        p = props[k]
        lo = p.get("minimum", 0)
        hi = p.get("maximum", lo + 1)
        out[k] = round((lo + hi) / 2, 1)
    return out


def build(kit):
    key = kit["key"]
    assert kit["category"] in CATEGORIES, key
    parts_in = kit["parts"]
    spec = spec_from_parts(parts_in)
    intro = f"You operate a DIY {kit['name'].lower()}: {kit['tagline']}"
    objective = " ".join([intro] + kit["rules"])
    g = apply_guidance(spec, objective, tests_from_parts(parts_in))
    spec, tests = g["spec"], g["tests"]
    by_sentence = {r["sentence"].rstrip(". "): r for r in g["report"]}
    names = {f["name"] for f in spec["functions"]}
    for t in kit.get("auto", []):
        assert t["call"] in names, f"{key}: trigger calls unknown {t['call']}"
        spec.setdefault("triggers", []).append(dict(t, **{"from": "kit"}))
        spec["autonomy"] = {"enabled": True, "tick_s": 1}
    # A check that only runs when an action starts is not enough: if the condition stops holding while the part
    # runs (water runs out, the guard opens, something comes close), the board turns that part off on its own.
    stops = []
    for f in spec["functions"]:
        stop = "stop_driving" if f["name"] in ("drive_forward", "drive_backward") else \
            ("turn_off_" + f["name"][len("turn_on_"):] if f["name"].startswith("turn_on_") else None)
        if not stop or stop not in names:
            continue
        for r in f.get("requires", []):
            rule = r["rule"] if isinstance(r, dict) else r
            when = rule[4:] if rule.startswith("not ") and " " not in rule[4:] else f"not ({rule})"
            # A reading that goes missing (sensor unplugged) stops the part too: rules fail closed.
            when = "".join(f"{n} == None or " for n in sorted({x.id for x in ast.walk(ast.parse(rule, mode="eval")) if isinstance(x, ast.Name)})) + when
            t = dict(name=f"Stop {f['name']}: {rule} no longer holds", when=when, call=stop)
            if all((x["when"], x["call"]) != (when, stop) for x in stops):
                stops.append(t)
    for t in stops:
        spec.setdefault("triggers", []).append(dict(t, **{"from": "kit"}))
        spec["autonomy"] = {"enabled": True, "tick_s": 1}
    rules = []
    for s in kit["rules"]:
        r = by_sentence.get(s[:200].rstrip(". "))
        assert r and r["enforced"], f"{key}: rule not enforced: {s!r} ({r and r.get('why')})"
        rules.append({"sentence": s, "check": r["what"]})
    # Built-in limits the parts add on their own.
    for p in spec["parts"]:
        if p.get("max_on_s"):
            rules.append({"sentence": f"The {p['label'].lower()} turns itself off after {_duration(p['max_on_s'])}.", "check": f"trigger: {p['name']}_on for {p['max_on_s']} s"})
        if p["kind"] == "servo":
            rules.append({"sentence": f"The {p['label'].lower()} only moves between {p['min']} and {p['max']} degrees.", "check": f"set_{p['name']}_angle limits"})
        if p["kind"] == "drive":
            rules.append({"sentence": f"Wheels run at most {p['max_speed']} percent speed for {p['max_s']} seconds per move, then stop.", "check": "drive limits"})
    for f in spec["functions"]:
        for r in f.get("requires", []):
            if r.get("from") != "guidance":
                rules.append({"sentence": r["message"][0].upper() + r["message"][1:] + f": {f['name'].replace('_', ' ')} is refused.", "check": r["rule"]})
    for t in kit.get("auto", []):
        rules.append({"sentence": f"On its own: {t['name'][0].lower() + t['name'][1:]}.", "check": f"trigger: {t['when']}" + (f" for {t['for_s']} s" if t.get("for_s") else "") + f" -> {t['call']}"})
    if stops:
        rules.append({"sentence": "These checks keep running: if one stops holding while a part is on, the board turns that part off by itself.",
                      "check": "; ".join(f"{t['when']} -> {t['call']}" for t in stops)})
    if spec.get("emergency"):
        rules.append({"sentence": "Saying \"stop everything\" or \"emergency\" turns everything off without asking the AI.", "check": "emergency phrases"})

    d = dict(spec, name=kit["name"], model="qwen3.5:2b")
    status = d.pop("sample_status")
    dev = Device(d)
    ns = {}
    exec(compile(handlers_from_parts(parts_in), f"{key}/handlers.py", "exec"), ns)
    assert set(ns["get_status"]()) == set(status), f"{key}: handlers status differs from the device file"
    for f in spec["functions"]:
        if f["safety"] == "read":
            continue
        a = args_for(f, status)
        try:
            dev.check(f["name"], a, status, now=1e9)
        except Exception:  # noqa: BLE001  (refused by a rule in the idle state: still must run in the handler)
            pass
        ns[f["name"]](**a)
    if "stop_driving" in ns:
        ns["stop_driving"]()
    for t in tests:
        for k in (t.get("init") or {}):
            assert k in status, f"{key}: test {t['id']} sets unknown field {k}"

    wiring, bom = [], [
        {"item": "Raspberry Pi 5 (8 GB) to run the model on the board. A Pi 4, Pi 3 or Zero 2 W works too, with the model hosted or on your computer", "qty": 1},
        {"item": "Official 27 W USB-C power supply and a 32 GB microSD card", "qty": 1},
        {"item": "Breadboard and jumper wires", "qty": 1},
    ]
    seen = {}
    for raw, p in zip(parts_in, spec["parts"]):
        pins = [(fld, p[fld]) for fld in PIN_FIELDS if fld in p]
        wiring.append({"part": p["label"], "kind": p["kind"],
                       "pins": [{"signal": fld.replace("_", " "), "gpio": v, "header": HEADER_PIN[v]} for fld, v in pins]
                       + ([{"signal": "data", "gpio": 4, "header": 7}] if p["kind"] == "temperature" else [])})
        item = raw.get("buy") or BUY[p["kind"]]
        seen[item] = seen.get(item, 0) + 1
    bom += [{"item": i, "qty": q} for i, q in seen.items()]
    kinds = {p["kind"] for p in spec["parts"]}
    if kinds & {"servo"}:
        bom.append({"item": "Separate 5 V 3 A supply for the servos", "qty": 1})
    if kinds & {"valve", "heater", "lock"} or any("12 V" in b["item"] for b in bom):
        bom.append({"item": "12 V DC power supply for the 12 V parts", "qty": 1})
    tips = list(kit.get("notes", []))
    if "temperature" in kinds:
        tips.append("Enable 1-Wire in raspi-config. The DS18B20 data wire goes to GPIO 4 with the 4.7 kOhm resistor to 3.3 V.")
    if "distance" in kinds:
        tips.append("The HC-SR04 echo pin gives 5 V: put the 1 kOhm and 2 kOhm divider before the Pi pin.")
    if "servo" in kinds:
        tips.append("Servo signal wires go to the Pi; servo power comes from the separate 5 V supply. Join all grounds.")
    if "drive" in kinds:
        tips.append("The motor driver's IN1 to IN4 go to the four wheel pins. The motors run from their own batteries; join the grounds.")
    if kinds & {"pump", "valve", "heater", "lock", "motor", "relay", "fan"}:
        tips.append("Loads are switched on their own low-voltage supply through the relay or MOSFET module, never powered from a Pi pin.")
    warnings = [w for k, w in WARN_KIND.items() if k in kinds] + ([WARN_KIT[key]] if key in WARN_KIT else [])
    actions = [{"name": f["name"], "safety": f["safety"], "description": f["description"]} for f in spec["functions"]]
    summary = {k: kit[k] for k in ("key", "name", "tagline", "category", "level", "hours")}
    summary.update(voice="mic" in kinds, robot=bool(kinds & {"drive", "servo"}), parts_count=len(spec["parts"]))
    full = dict(summary, objective=objective, say=kit["say"], rules=rules, bom=bom, wiring=wiring, tips=tips, warnings=warnings,
                actions=actions, tests=len(tests))
    handoff = {"key": key, "name": kit["name"], "tagline": kit["tagline"], "objective": objective, "spec": spec, "tests": tests}
    return full, handoff


DEFAULT_MODEL = "qwen3.5:2b"  # Apache-2.0, runs on a Pi 5 (the default in the Korvena model catalog)


def export(built, out):
    """Open-source layout: <out>/<key>/device.json (with a default model), tests.json and handlers.py, ready for
    `korvena-edge run --device <out>/<key>/device.json`."""
    for _, h in built:
        d = os.path.join(out, h["key"])
        os.makedirs(d, exist_ok=True)
        spec = dict(h["spec"])
        sample = spec.pop("sample_status", None) or {}
        # Same layout as a Korvena board bundle: handlers drive the parts (simulated off a Pi),
        # tests always run on a simulated machine, never on the real one.
        if spec.get("parts"):
            spec.setdefault("adapter", {"type": "python", "module": "handlers.py"})
        spec.setdefault("adapter", {"type": "simulated", "status": sample})
        spec.setdefault("test_adapter", {"type": "simulated", "status": sample})
        with open(os.path.join(d, "device.json"), "w") as f:
            json.dump({"name": h["name"], "model": DEFAULT_MODEL, **spec}, f, indent=1)
        with open(os.path.join(d, "tests.json"), "w") as f:
            json.dump(h["tests"], f, indent=1)
        if h["spec"].get("parts"):  # drives the parts with gpiozero on a Pi, simulates them elsewhere
            with open(os.path.join(d, "handlers.py"), "w") as f:
                f.write(handlers_from_parts(h["spec"]["parts"]))
    print(f"{len(built)} kits built, checked and written to {out}")


def main():
    keys = [k["key"] for k in KITS]
    assert len(keys) == len(set(keys)), "duplicate kit keys"
    built = [build(k) for k in KITS]
    if "--out" in sys.argv:
        return export(built, sys.argv[sys.argv.index("--out") + 1])
    if not os.path.isdir(os.path.join(ROOT, "src")):  # the open-source repo has no website folder
        return export(built, os.path.join(ROOT, "kits", "library"))
    os.makedirs(os.path.join(ROOT, "public", "kits"), exist_ok=True)
    out_dir = os.path.join(ROOT, "public", "kits")
    for name in os.listdir(out_dir):  # kits that were removed from the catalog
        if name.endswith(".json") and name[:-5] not in keys:
            os.remove(os.path.join(out_dir, name))
    with open(os.path.join(ROOT, "src", "data", "diy-kits.json"), "w") as f:
        json.dump({"categories": CATEGORIES, "kits": [b[0] for b in built]}, f, indent=1)
    index = [dict({k: b[0][k] for k in ("key", "name", "tagline", "category", "level", "hours", "voice", "robot", "parts_count")},
                  rules=len(b[0]["rules"])) for b in built]
    with open(os.path.join(ROOT, "src", "data", "diy-kits-index.json"), "w") as f:
        json.dump({"categories": CATEGORIES, "kits": index}, f, separators=(",", ":"))
    for _, h in built:
        with open(os.path.join(ROOT, "public", "kits", f"{h['key']}.json"), "w") as f:
            json.dump(h, f, separators=(",", ":"))
    print(f"{len(built)} kits built and checked")


if __name__ == "__main__":
    main()
