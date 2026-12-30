"""A safety shield for learned controllers that stream commands (vision-language-action models,
reinforcement-learning policies, teleoperation), 10 to 100 times a second.

device.json:
  "policy": {
    "function": "move_joints",      # an act function; its parameters are the command
    "timeout_s": 0.2,               # no command for this long: call the fallback once (deadman)
    "fallback": {"call": "hold", "args": {}},
    "max_step": {"j1": 2.0},        # largest change per command for each argument (slew limit)
    "on_violation": "clamp",        # clamp to range and slew, "hold" (send nothing) or "stop" (emergency stop)
    "status_max_age_s": 0.5,        # rules need a status reading at most this old
    "max_interventions": 30, "per_s": 60   # more than this many interventions: emergency stop, latched
  }

Every command goes through the same device.json checks as any other call (ranges, `requires` rules,
rate limit), after the shield clamps it. A rule that fails never gets clamped through: the command is
held. Interventions are counted and logged; the shield does not log every passing command.
POST /api/policy/step {"args": {...}} -> {"action": "pass"|"clamped"|"held"|"stopped", "sent": {...}, "why": [...]}
GET /api/policy, POST /api/policy/reset (after a person has looked at why it stopped).
"""
import collections
import threading
import time

from .device import Blocked, DeviceError, Invalid

ACTIONS = ("clamp", "hold", "stop")


def check_config(device, cfg):
    if not isinstance(cfg, dict):
        raise DeviceError("policy must be an object")
    fn = device.functions.get(cfg.get("function"))
    if fn is None or fn.safety != "act":
        raise DeviceError("policy.function must name an act function")
    if cfg.get("on_violation", "clamp") not in ACTIONS:
        raise DeviceError(f"policy.on_violation must be one of {', '.join(ACTIONS)}")
    t = cfg.get("timeout_s", 0.2)
    if not isinstance(t, (int, float)) or not 0.01 <= t <= 10:
        raise DeviceError("policy.timeout_s must be between 0.01 and 10")
    fb = cfg.get("fallback")
    if fb is not None and (not isinstance(fb, dict) or fb.get("call") not in device.functions):
        raise DeviceError("policy.fallback.call must name a function")
    props = fn.parameters.get("properties") or {}
    for k, v in (cfg.get("max_step") or {}).items():
        if k not in props or not isinstance(v, (int, float)) or v <= 0:
            raise DeviceError(f"policy.max_step.{k} must be a positive number for an argument of {fn.name}")


class Shield:
    def __init__(self, rt, cfg, clock=time.monotonic):
        check_config(rt.device, cfg)
        self.rt, self.cfg, self.clock = rt, cfg, clock
        self.fn = rt.device.functions[cfg["function"]]
        self.props = self.fn.parameters.get("properties") or {}
        self.timeout = float(cfg.get("timeout_s", 0.2))
        self.on_violation = cfg.get("on_violation", "clamp")
        self.max_step = {k: float(v) for k, v in (cfg.get("max_step") or {}).items()}
        self.status_age = float(cfg.get("status_max_age_s", 0.5))
        self.max_iv, self.per_s = int(cfg.get("max_interventions", 30)), float(cfg.get("per_s", 60))
        self.lock = threading.Lock()
        self.last_sent, self.last_cmd_at = None, None
        self.status, self.status_at = None, None
        self.interventions = collections.deque()
        self.latched, self.fell_back = None, False
        self.counts = collections.Counter()
        self._stop = threading.Event()

    # ---- the per-command path ----
    def _fresh_status(self, now):
        if not self.rt.device.needs_status(self.fn.name):
            return None
        if self.status is None or now - self.status_at > self.status_age / 2:
            self.status, self.status_at = self.rt.status(), now
        return self.status

    def _clamp(self, args):
        out, why = dict(args), []
        for k, v in args.items():
            spec = self.props.get(k) or {}
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                continue
            lo, hi = spec.get("minimum"), spec.get("maximum")
            if lo is not None and v < lo:
                out[k], v = lo, lo
                why.append(f"{k} below {lo:g}")
            if hi is not None and v > hi:
                out[k], v = hi, hi
                why.append(f"{k} above {hi:g}")
            step = self.max_step.get(k)
            prev = (self.last_sent or {}).get(k)
            if step and isinstance(prev, (int, float)) and abs(v - prev) > step:
                out[k] = prev + step if v > prev else prev - step
                why.append(f"{k} changed by {abs(v - prev):g} (limit {step:g} per command)")
            if spec.get("type") == "integer" and isinstance(out[k], float):
                out[k] = int(round(out[k]))
        return out, why

    def _intervene(self, now, action, why):
        self.counts[action] += 1
        self.interventions.append(now)
        while self.interventions and now - self.interventions[0] > self.per_s:
            self.interventions.popleft()
        self.rt._log(source="policy", name=self.fn.name, outcome=f"shield_{action}", message="; ".join(why)[:300])
        if len(self.interventions) > self.max_iv:
            return self._trip(f"{len(self.interventions)} interventions in {self.per_s:g} s")
        return None

    def _trip(self, why):
        self.latched = why
        self.counts["stopped"] += 1
        self.rt.emergency(source=f"policy shield: {why}")
        return {"action": "stopped", "sent": None, "why": [why]}

    def step(self, args):
        now = self.clock()
        with self.lock:
            self.last_cmd_at, self.fell_back = now, False
            if self.latched:
                return {"action": "stopped", "sent": None, "why": [f"latched: {self.latched}; reset after checking the machine"]}
            if not isinstance(args, dict):
                return {"action": "held", "sent": None, "why": ["args must be an object"]}
            cmd, why = self._clamp(args)
            if why and self.on_violation != "clamp":
                if self.on_violation == "stop":
                    return self._trip("; ".join(why))
                return self._intervene(now, "held", why) or {"action": "held", "sent": None, "why": why}
            with self.rt.lock:
                try:
                    st = self._fresh_status(now)
                    clean = self.rt.device.check(self.fn.name, cmd, st)
                    self.rt.adapter.call(self.fn.name, clean)
                except (Blocked, Invalid) as e:
                    err = str(e)
                except Exception as e:  # noqa: BLE001  status unreadable or the device refused
                    err = f"device error: {e}"
                else:
                    err = None
            if err:
                r = {"action": "held", "sent": None, "why": why + [err]}
                return self._intervene(now, "held", r["why"]) or r
            self.last_sent = clean
            if why:
                return self._intervene(now, "clamped", why) or {"action": "clamped", "sent": clean, "why": why}
            self.counts["pass"] += 1
            return {"action": "pass", "sent": clean, "why": []}

    # ---- deadman ----
    def tick(self):
        """Call the fallback once when commands stop arriving. Returns True when it fired."""
        fb = self.cfg.get("fallback")
        now = self.clock()
        with self.lock:
            if not fb or self.fell_back or self.last_cmd_at is None or now - self.last_cmd_at <= self.timeout:
                return False
            self.fell_back = True
            self.counts["timeouts"] += 1
        text, outcome = self.rt.execute(fb["call"], fb.get("args") or {}, source="policy deadman")
        if outcome != "ok":
            self.rt.emergency(source=f"policy deadman: fallback {fb['call']} failed ({text[:120]})")
        return True

    def run(self):
        while not self._stop.wait(min(0.05, self.timeout / 4)):
            try:
                self.tick()
            except Exception:  # noqa: BLE001  never let the watchdog thread die
                pass

    def start(self):
        threading.Thread(target=self.run, daemon=True, name="korvena-shield").start()

    def reset(self):
        with self.lock:
            was, self.latched = self.latched, None
            self.interventions.clear()
            self.last_sent, self.status = None, None
        return {"ok": True, "was": was}

    def state(self):
        return {"function": self.fn.name, "latched": self.latched, "counts": dict(self.counts),
                "interventions_window": len(self.interventions), "last_sent": self.last_sent,
                "idle": self.fell_back}
