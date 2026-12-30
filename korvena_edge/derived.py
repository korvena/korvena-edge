"""Derived readings: values computed from the status before rules see it.

device.json:
  "derived": {
    "temp_c":  {"vote": ["temp_a", "temp_b", "temp_c3"], "max_spread": 2.0},  # redundant sensors
    "power_w": {"expr": "voltage * current"},
    "flow_avg": {"ewma": "flow_lpm", "tau_s": 10},
    "level_rate": {"rate": "level_cm"}                                        # change per second
  }

- vote: the median of the largest group of sensors within max_spread of one middle reading. At least
  min_agree of them (default: a majority, so 2 of 3 or 2 of 2) must agree, else the value is null
  and rules that need it block the call. Sensors that are missing or disagree are listed in
  status["derived_faults"][name], so a failing sensor shows up before it matters.
- expr: a rule expression (same language as `requires`) over the status and earlier derived values.
  An error gives null.
- ewma: an exponential moving average with time constant tau_s seconds.
- rate: change per second since the previous reading (null on the first reading).
Derived values are added to the status in the order listed, and replace a reading of the same name.
They are computed for the simulator and tests too, so rules behave the same everywhere.
"""
import math
import time

from .rules import RuleError, compile_rule, evaluate

KINDS = ("vote", "expr", "ewma", "rate")


class DerivedError(ValueError):
    pass


def check_config(cfg):
    if not isinstance(cfg, dict) or not cfg:
        raise DerivedError("derived must be an object of name: {vote|expr|ewma|rate}")
    for name, d in cfg.items():
        if not isinstance(d, dict) or sum(k in d for k in KINDS) != 1:
            raise DerivedError(f"derived.{name} needs exactly one of {', '.join(KINDS)}")
        if "vote" in d:
            v = d["vote"]
            if not isinstance(v, list) or len(v) < 2 or not all(isinstance(x, str) for x in v):
                raise DerivedError(f"derived.{name}.vote must list two or more status fields")
            if not isinstance(d.get("max_spread"), (int, float)) or d["max_spread"] < 0:
                raise DerivedError(f"derived.{name}.max_spread must be a number of 0 or more")
            k = d.get("min_agree", len(v) // 2 + 1)
            if not isinstance(k, int) or not 1 <= k <= len(v):
                raise DerivedError(f"derived.{name}.min_agree must be between 1 and {len(v)}")
        if "expr" in d:
            try:
                compile_rule(d["expr"])
            except RuleError as e:
                raise DerivedError(f"derived.{name}: {e}")
        if "ewma" in d and not (isinstance(d.get("tau_s"), (int, float)) and d["tau_s"] > 0):
            raise DerivedError(f"derived.{name}.tau_s must be a positive number")
        for key in ("ewma", "rate"):
            if key in d and not isinstance(d[key], str):
                raise DerivedError(f"derived.{name}.{key} must name a status field")


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _median(xs):
    xs = sorted(xs)
    n = len(xs)
    return xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2


def _get(st, path):
    cur = st
    for p in path.split("."):
        if not isinstance(cur, dict) or p not in cur:
            return None
        cur = cur[p]
    return cur


def vote(values, max_spread, min_agree):
    """(value or None, list of indexes that are missing or disagree)."""
    have = [(i, v) for i, v in enumerate(values) if _num(v)]
    if len(have) < min_agree:
        return None, [i for i, v in enumerate(values) if not _num(v)]
    best = []
    for _, centre in have:  # the largest group within max_spread of one of the readings
        group = [(i, v) for i, v in have if abs(v - centre) <= max_spread]
        if len(group) > len(best):
            best = group
    if len(best) < min_agree:
        return None, [i for i in range(len(values))]
    inside = {i for i, _ in best}
    return _median([v for _, v in best]), [i for i in range(len(values)) if i not in inside]


class Derived:
    def __init__(self, cfg, clock=time.monotonic):
        check_config(cfg)
        self.cfg, self.clock = cfg, clock
        self.rules = {n: compile_rule(d["expr"]) for n, d in cfg.items() if "expr" in d}
        self.ewma, self.prev = {}, {}

    def apply(self, st):
        if not isinstance(st, dict):
            return st
        now, out, faults = self.clock(), dict(st), {}
        for name, d in self.cfg.items():
            val = None
            if "vote" in d:
                vals = [_get(out, f) for f in d["vote"]]
                val, bad = vote(vals, float(d["max_spread"]), int(d.get("min_agree", len(vals) // 2 + 1)))
                if bad:
                    faults[name] = [d["vote"][i] for i in bad]
            elif "expr" in d:
                env = dict(out)
                env["status"] = out
                try:
                    val = evaluate(self.rules[name], env)
                except (RuleError, TypeError, KeyError, ValueError, ArithmeticError):
                    val = None
            elif "ewma" in d:
                x = _get(out, d["ewma"])
                if _num(x):
                    last = self.ewma.get(name)
                    if last is None:
                        val = float(x)
                    else:
                        a = 1 - math.exp(-max(0.0, now - last[1]) / float(d["tau_s"]))
                        val = last[0] + a * (x - last[0])
                    self.ewma[name] = (val, now)
            elif "rate" in d:
                x = _get(out, d["rate"])
                last = self.prev.get(name)
                if _num(x):
                    if last and now > last[1]:
                        val = (x - last[0]) / (now - last[1])
                    self.prev[name] = (x, now)
            out[name] = val
        if faults:
            out["derived_faults"] = faults
        return out


class DerivedAdapter:
    """Adds derived values to another adapter's status reads."""
    def __init__(self, device, inner, clock=time.monotonic):
        self.device, self.inner = device, inner
        self.derived = Derived(device.spec["derived"], clock)

    def call(self, name, args):
        r = self.inner.call(name, args)
        return self.derived.apply(r) if name == self.device.status_function else r

    def __getattr__(self, k):
        inner = self.__dict__.get("inner")
        if inner is None:
            raise AttributeError(k)
        return getattr(inner, k)
