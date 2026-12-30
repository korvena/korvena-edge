"""First-run setup checklist for the playground: what is ready and what to do next, in plain words.

GET /api/setup returns the items; POST /api/setup/tests runs the scenario tests in the background on
the simulated machine (test_adapter), so nothing real moves. Results are kept in <state>/setup.json
together with a fingerprint of device.json and the model, so an update or a new model asks for a
fresh run. `korvena_edge test` records its result there too.
"""
import hashlib
import json
import os
import sys
import threading
import time
import urllib.request

from . import licence

_lock = threading.Lock()
_runs = {}  # state path -> live progress of a test run
_probe = {}  # (url, model) -> (ts, problem or None): the model check is cached for a few seconds


def state_path(device):
    return os.path.join(licence.state_dir(os.path.join(device.base_dir, "device.json")), "setup.json")


def fingerprint(device, model):
    raw = json.dumps({"spec": device.spec, "model": model}, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def load(path):
    try:
        with open(path) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save(path, **kv):
    with _lock:
        d = load(path)
        d.update(kv)
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(d, f)
            os.replace(tmp, path)
        except OSError:
            pass  # read-only state: the checklist still works, it just forgets between restarts
        return d


def record_tests(path, device, model, rows):
    failed = [{"id": r["id"], "prompt": r["prompt"][:120], "error": r.get("error")} for r in rows if not r["pass"]]
    return save(path, tests={"ts": time.time(), "fp": fingerprint(device, model), "total": len(rows),
                             "passed": len(rows) - len(failed), "failed": failed[:20]})


def model_problem(llm, ttl=15):
    """Why the model cannot answer yet, or None. A cheap reachability check, not a chat."""
    url, model = getattr(llm, "url", None), getattr(llm, "model", None)
    if not url or not model:
        return None
    hit = _probe.get((url, model))
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    problem = None
    try:
        if getattr(llm, "api", "ollama") == "openai":
            with urllib.request.urlopen(f"{url}/models", timeout=3) as r:
                json.load(r)
        else:
            with urllib.request.urlopen(f"{url}/api/tags", timeout=3) as r:
                names = {m.get("name") for m in json.load(r).get("models", [])}
            if model not in names and f"{model}:latest" not in names:
                problem = f"The model {model} is not installed yet. On this board run: ollama pull {model}"
    except (OSError, ValueError):
        start = "open the Ollama app (or run: ollama serve)" if sys.platform == "darwin" else "run: sudo systemctl start ollama"
        problem = (f"The model server at {url} is not answering. To start it, {start}. "
                   "STOP and the safety checks work without it.")
    _probe[(url, model)] = (time.time(), problem)
    return problem


def _simulated(rt):
    from .connect import saved
    a = saved(rt.device) or rt.device.spec.get("adapter") or {}
    return a.get("type") in (None, "simulated", "sim") or hasattr(rt.adapter, "inject")


def _item(id_, level, title, detail="", action=None):
    return {"id": id_, "level": level, "title": title, "detail": detail, **({"action": action} if action else {})}


def checklist(rt):
    d, path = rt.device, state_path(rt.device)
    st = load(path)
    items = []

    n_rules = sum(len(f.requires) for f in d.functions.values())
    items.append(_item("device", "ok", f"{'Description' if d.spec.get('kind') == 'software' else 'Machine description'} loaded: {d.name}",
                       f"{len(d.functions)} functions" + (f", {n_rules} rules" if n_rules else "")))

    lic = licence.summary(rt.licence)
    if lic["state"] == "valid":
        items.append(_item("licence", "ok", "Signed by Korvena", f"release {lic['release']}, {lic['days_left']} days left"))
    elif lic["state"] == "dev":
        items.append(_item("licence", "ok", "Development copy (not signed)",
                           "Fine for trying it out. Downloads from Korvena come signed."))
    else:
        items.append(_item("licence", "fail", f"Licence {lic['state']}",
                           "Download the bundle again from the device page, or let the board check in to renew it."))

    problem = model_problem(rt.llm)
    items.append(_item("model", "fail" if problem else "ok",
                       "The AI model is not ready" if problem else f"AI model ready: {rt.llm.model}", problem or ""))

    soft = d.spec.get("kind") == "software"
    if _simulated(rt) and soft:
        items.append(_item("machine", "todo", "Running on a simulated service",
                           "Nothing real changes yet, so it is safe to try everything here. When you are ready, press "
                           "Connect your software and give it the web address and key of the service it should use.", "connect"))
    elif _simulated(rt):
        items.append(_item("machine", "todo", "Running on the simulated machine",
                           "Nothing real moves yet, so it is safe to try everything here. If the machine talks Modbus "
                           "(network or RS-485), press Connect your machine. Otherwise fill in device/handlers.py, or "
                           "turn on the safety controller on the device page.", "connect"))
    else:
        from . import connect
        conn = connect.load(d)
        describe = connect.describe
        where = f" ({describe(conn['adapter'])})" if conn else ""
        try:
            readings = rt.status() or {}
            shown = ", ".join(f"{k}={json.dumps(v)}" for k, v in list(readings.items())[:4])
            items.append(_item("machine", "ok", f"Connected to the {'service' if soft else 'machine'}{where}", f"reads {shown}" if shown else "",
                               "connect" if conn else None))
        except Exception as e:  # noqa: BLE001
            items.append(_item("machine", "fail", f"Cannot reach the machine{where}", str(e)[:240], "connect" if conn else None))

    link = getattr(rt.adapter, "link_state", None)
    if link:
        s = link()
        if s.get("verified"):
            items.append(_item("controller", "ok", "Safety controller connected", f"on {s['port']}, firmware matches"))
        else:
            items.append(_item("controller", "fail", "Safety controller not ready",
                               (s.get("last_error") or "not found yet") + ". On this board run: python3 -m korvena_edge controller"))

    run = _runs.get(path)
    t = st.get("tests") or {}
    fp = fingerprint(d, rt.llm.model)
    if run and run.get("running"):
        items.append(_item("tests", "running", f"Running the scenario tests: {run['done']} of {run['total']}",
                           "On the simulated machine. Each test takes a few seconds on a Pi."))
    elif run and run.get("error"):
        items.append(_item("tests", "fail", "The scenario tests could not run", run["error"], "run_tests"))
    elif not t:
        items.append(_item("tests", "todo", "Run the scenario tests",
                           "They check the AI does the right thing and refuses unsafe requests. They use the simulated "
                           "machine, so nothing moves.", "run_tests"))
    elif t.get("fp") != fp:
        items.append(_item("tests", "todo", "Run the scenario tests again",
                           "The machine description or the model changed since the last run.", "run_tests"))
    elif t["passed"] == t["total"]:
        items.append(_item("tests", "ok", f"All {t['total']} scenario tests passed", "", "run_tests"))
    else:
        worst = "; ".join(f"{f['id']}: {f['prompt']}" for f in t["failed"][:3])
        items.append(_item("tests", "fail", f"{t['total'] - t['passed']} of {t['total']} scenario tests failed",
                           f"{worst}. Do not use it on the real machine until they pass. Fix them on the device page "
                           "(Tests), download again, and rerun.", "run_tests"))

    if d.emergency_function:
        if st.get("stop_tried"):
            items.append(_item("stop", "ok", "STOP button tried"))
        else:
            items.append(_item("stop", "todo", "Press the red STOP button once",
                               "It calls the emergency stop directly, without the AI. Check the machine stops."))

    if rt.fleet:
        f = rt.fleet.status()
        if f.get("last_checkin") and not f.get("last_error"):
            items.append(_item("fleet", "ok", "Connected to your Korvena fleet", f"last check-in {f['last_checkin']}"))
        else:
            items.append(_item("fleet", "todo", "Not checked in to your fleet yet",
                               f.get("last_error") or "It checks in once it is online. Updates and field reports go through it."))

    counted = [i for i in items if i["level"] != "running"]
    done = sum(i["level"] == "ok" for i in counted)
    return {"done": done, "total": len(items), "ready": all(i["level"] == "ok" for i in items),
            "safe_to_try": not any(i["level"] == "fail" for i in items if i["id"] in ("licence", "controller")),
            "items": items}


def mark_stop(rt):
    save(state_path(rt.device), stop_tried=time.time())


def clear_stop(rt):
    """After connecting the real machine: press STOP once more, to see it stops that one."""
    save(state_path(rt.device), stop_tried=None)


def start_tests(rt):
    """Run tests.json on the simulated machine in the background. Returns False if a run is going."""
    from .adapters import make_adapter
    from .agent import Runtime
    from .testing import load_tests, run_tests
    path = state_path(rt.device)
    with _lock:
        if (_runs.get(path) or {}).get("running"):
            return False
        _runs[path] = {"running": True, "done": 0, "total": 0}
    d, llm = rt.device, rt.llm

    def work():
        prog = _runs[path]
        try:
            tp = os.path.join(rt.licence.get("dir") or d.base_dir, "tests.json")
            tests = load_tests(tp) if os.path.exists(tp) else []
            if not tests:
                raise ValueError("there is no tests.json next to device.json. Download the bundle again from the device page.")
            if model_problem(llm, ttl=0):
                raise ValueError("They need the AI model, which is not ready yet (see above). Start it, then run them.")
            trt = Runtime(d, make_adapter(d, "test_adapter"), llm, knowledge=getattr(rt, "knowledge", None))
            prog["total"] = len(tests)

            def step(_msg):
                prog["done"] += 1
            rows = run_tests(trt, tests, progress=step)
            record_tests(path, d, llm.model, rows)
            prog.update(running=False, error=None)
        except Exception as e:  # noqa: BLE001
            prog.update(running=False, error=str(e)[:300])
    threading.Thread(target=work, daemon=True, name="korvena-setup-tests").start()
    return True
