"""A machine simulator built from the "sim" section of device.json.

State changes over (virtual) time, so a goal can be tested end to end before
any hardware exists: an arm takes time to move, a dryer heats up slowly, parts
keep arriving on a tray. Expressions use the same safe language as rules.

"sim": {
  "state":   {"x": 0, "target_x": 0, "speed": 50, "tray_count": 3, ...},
  "hidden":  ["target_x"],                       # kept out of the status the model sees
  "derived": {"moving": "abs(x - target_x) > 0.5"},  # recomputed after every change
  "dynamics": [
    {"var": "x", "toward": "target_x", "rate": "speed"},     # move at `rate` units per second
    {"var": "temp_c", "approach": "setpoint_c", "tau_s": 60},# first-order lag
    {"var": "tank_l", "change": "inflow - outflow", "min": 0, "max": 500}  # per second
  ],
  "functions": {                                  # what each device function does to the state
    "move_to": {"set": {"target_x": "args.x"}},
    "pick":    {"error_when": "tray_count == 0", "error": "tray is empty",
                "set": {"holding": "True", "tray_count": "tray_count - 1"}, "result": "'picked'"}
  },
  "events": [                                     # the world changing by itself
    {"name": "part arrives", "every_s": 20, "when": "tray_count < 5", "set": {"tray_count": "tray_count + 1"}},
    {"name": "power dip", "at_s": 90, "set": {"voltage": "180"}}
  ],
  "faults": {"gripper_jam": {"label": "Gripper jams", "set": {"gripper_jammed": "True"}}}
}

Functions without an entry behave like the plain simulated adapter: recorded,
answering "ok". The status function returns the visible state plus derived values.
"""
import copy
import math
import threading
import time

from .adapters import DeviceCallError
from .rules import RuleError, compile_rule, evaluate

SUBSTEP_S = 0.1


class SimError(ValueError):
    """The sim section of device.json is wrong."""


def _compile(expr, where):
    try:
        return compile_rule(str(expr))
    except RuleError as e:
        raise SimError(f"sim {where}: {e}")


def _plain(v):
    """Rule results may be the dict wrapper or sets; keep state JSON-friendly."""
    if isinstance(v, dict):
        return {k: _plain(x) for k, x in v.items()}
    if isinstance(v, (set, tuple)):
        return [_plain(x) for x in v]
    if isinstance(v, list):
        return [_plain(x) for x in v]
    return v


class Sim:
    def __init__(self, spec, function_names=()):
        if not isinstance(spec, dict) or not isinstance(spec.get("state"), dict):
            raise SimError("sim needs a \"state\" object with the starting values")
        self.spec = spec
        self.initial = copy.deepcopy(spec["state"])
        self.hidden = set(spec.get("hidden", []))
        self.derived = {k: _compile(v, f"derived.{k}") for k, v in (spec.get("derived") or {}).items()}
        self.dynamics = []
        for i, d in enumerate(spec.get("dynamics", [])):
            var = d.get("var")
            if var not in self.initial:
                raise SimError(f"sim dynamics[{i}]: {var!r} is not in sim.state")
            kind = next((k for k in ("toward", "approach", "change") if k in d), None)
            if not kind:
                raise SimError(f"sim dynamics[{i}] needs toward, approach or change")
            self.dynamics.append({
                "var": var, "kind": kind, "target": _compile(d[kind], f"dynamics[{i}]"),
                "rate": _compile(d.get("rate", "1"), f"dynamics[{i}].rate"),
                "tau": float(d.get("tau_s", 30)), "min": d.get("min"), "max": d.get("max"),
                "when": _compile(d["when"], f"dynamics[{i}].when") if "when" in d else None,
            })
        self.functions = {}
        for name, f in (spec.get("functions") or {}).items():
            if function_names and name not in function_names:
                raise SimError(f"sim functions: {name} is not a device function")
            self.functions[name] = {
                "set": {k: _compile(v, f"functions.{name}.set.{k}") for k, v in (f.get("set") or {}).items()},
                "error_when": _compile(f["error_when"], f"functions.{name}.error_when") if "error_when" in f else None,
                "error": f.get("error", f"{name} failed"),
                "result": _compile(f["result"], f"functions.{name}.result") if "result" in f else None,
            }
        self.events = []
        for i, e in enumerate(spec.get("events", [])):
            if "every_s" not in e and "at_s" not in e:
                raise SimError(f"sim events[{i}] needs every_s or at_s")
            self.events.append({
                "name": e.get("name", f"event {i + 1}"), "every": e.get("every_s"), "at": e.get("at_s"),
                "when": _compile(e["when"], f"events[{i}].when") if "when" in e else None,
                "set": {k: _compile(v, f"events[{i}].set.{k}") for k, v in (e.get("set") or {}).items()},
            })
        self.faults = {}
        for name, f in (spec.get("faults") or {}).items():
            self.faults[name] = {"label": f.get("label", name),
                                 "set": {k: _compile(v, f"faults.{name}.set.{k}") for k, v in (f.get("set") or {}).items()}}
        self.reset()

    # ---- state ----
    def reset(self, init=None):
        self.state = copy.deepcopy(self.initial)
        self.state.update(copy.deepcopy(init or {}))
        self.t = 0.0
        self._next_every = {i: e["every"] for i, e in enumerate(self.events) if e["every"]}
        self._fired_at = set()
        self.timeline = []  # (t, kind, detail) for the simulator view
        self._derive()

    def _env(self, args=None):
        env = dict(self.state)
        env["state"] = self.state
        env["args"] = args or {}
        env["t"] = self.t
        return env

    def _derive(self):
        for k, node in self.derived.items():
            try:
                self.state[k] = _plain(evaluate(node, self._env()))
            except (RuleError, TypeError, KeyError, ValueError, ZeroDivisionError):
                self.state[k] = None

    def _apply(self, sets, args=None):
        env = self._env(args)
        new = {}
        for k, node in sets.items():
            try:
                new[k] = _plain(evaluate(node, env))
            except (RuleError, TypeError, KeyError, ValueError, ZeroDivisionError) as e:
                raise DeviceCallError(f"simulator could not set {k}: {e}")
        self.state.update(new)
        self._derive()

    def status(self):
        return {k: copy.deepcopy(v) for k, v in self.state.items() if k not in self.hidden}

    # ---- time ----
    def advance(self, seconds):
        end = self.t + max(0.0, float(seconds))
        while self.t < end - 1e-9:
            dt = min(SUBSTEP_S, end - self.t)
            self._step(dt)
            self.t += dt
            self._events()
        self._derive()

    def _step(self, dt):
        env = self._env()
        for d in self.dynamics:
            try:
                if d["when"] is not None and not evaluate(d["when"], env):
                    continue
                cur = float(self.state[d["var"]])
                target = float(evaluate(d["target"], env))
                if d["kind"] == "toward":
                    rate = abs(float(evaluate(d["rate"], env)))
                    step = rate * dt
                    nxt = target if abs(target - cur) <= step else cur + math.copysign(step, target - cur)
                elif d["kind"] == "approach":
                    nxt = cur + (target - cur) * (1 - math.exp(-dt / max(d["tau"], 1e-3)))
                else:  # change: target is a rate per second
                    nxt = cur + target * dt
                if d["min"] is not None:
                    nxt = max(d["min"], nxt)
                if d["max"] is not None:
                    nxt = min(d["max"], nxt)
                self.state[d["var"]] = round(nxt, 4)
            except (RuleError, TypeError, KeyError, ValueError, ZeroDivisionError):
                continue
        self._derive()

    def _events(self):
        for i, e in enumerate(self.events):
            due = False
            if e["at"] is not None and i not in self._fired_at and self.t >= e["at"] - 1e-9:
                self._fired_at.add(i)
                due = True
            if e["every"] and self.t >= self._next_every[i] - 1e-9:
                self._next_every[i] += e["every"]
                due = True
            if not due:
                continue
            try:
                if e["when"] is not None and not evaluate(e["when"], self._env()):
                    continue
                self._apply(e["set"])
                self.timeline.append({"t": round(self.t, 2), "kind": "event", "name": e["name"]})
            except DeviceCallError:
                continue

    def inject(self, fault):
        f = self.faults.get(fault)
        if not f:
            raise SimError(f"no fault named {fault}")
        self._apply(f["set"])
        self.timeline.append({"t": round(self.t, 2), "kind": "fault", "name": f["label"]})
        return f["label"]


class SimAdapter:
    """Device adapter backed by Sim. Used by tests, episodes and `serve --sim`.

    Virtual time only moves when advance() is called (tests, episodes). With
    realtime=True a background thread advances it with the wall clock, for a
    live simulated machine on the device playground.
    """
    def __init__(self, device, spec=None, realtime=False):
        self.device = device
        self.sim = Sim(spec if spec is not None else device.spec.get("sim"), set(device.functions))
        self.calls = []
        self._lock = threading.RLock()
        self._thread = None
        if realtime:
            self.start_realtime()

    def reset(self, init=None):
        with self._lock:
            self.sim.reset(init)
            self.calls = []

    @property
    def state(self):  # same attribute the plain simulated adapter exposes
        return self.sim.state

    def now(self):
        return self.sim.t

    def advance(self, seconds):
        with self._lock:
            self.sim.advance(seconds)

    def inject(self, fault):
        with self._lock:
            return self.sim.inject(fault)

    def wait(self, seconds):
        """A sequence's pause: virtual time moves on (or the wall clock, when running in real time)."""
        if self._thread:
            time.sleep(seconds)
            return
        budget = getattr(self, "wait_budget_s", None)
        if budget is not None:
            if seconds > budget:
                raise DeviceCallError(f"the simulator runs at most {int(self.wait_limit_s)} s of waits per step")
            self.wait_budget_s = budget - seconds
        self.advance(seconds)

    def limit_waits(self, seconds):
        """Cap the simulated time sequence waits may use (one browser step on the server)."""
        self.wait_limit_s = self.wait_budget_s = float(seconds)

    def call(self, name, args):
        with self._lock:
            if name not in self.device.functions:
                raise DeviceCallError(f"no function {name}")
            if name == self.device.status_function:
                return self.sim.status()
            f = self.sim.functions.get(name)
            self.calls.append({"name": name, "args": args, "t": round(self.sim.t, 2)})
            self.sim.timeline.append({"t": round(self.sim.t, 2), "kind": "call", "name": name, "args": args})
            if not f:
                return "ok"
            env = self.sim._env(args)
            if f["error_when"] is not None:
                try:
                    failed = evaluate(f["error_when"], env)
                except (RuleError, TypeError, KeyError, ValueError) as e:
                    raise DeviceCallError(f"simulator could not check {name}: {e}")
                if failed:
                    raise DeviceCallError(f["error"])
            self.sim._apply(f["set"], args)
            if f["result"] is not None:
                try:
                    return _plain(evaluate(f["result"], self.sim._env(args)))
                except (RuleError, TypeError, KeyError, ValueError) as e:
                    raise DeviceCallError(f"simulator could not build the result of {name}: {e}")
            return "ok"

    def start_realtime(self, tick_s=0.2):
        if self._thread:
            return

        def loop():
            last = time.time()
            while True:
                time.sleep(tick_s)
                now = time.time()
                self.advance(now - last)
                last = now

        self._thread = threading.Thread(target=loop, daemon=True)
        self._thread.start()
