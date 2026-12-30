"""Learns what normal looks like for this machine, on the device, and flags readings that leave it.

Every `interval_s` the status is read (the same checked read the runtime uses). Each number in it
(nested fields as "a.b") gets a running average, spread and seen range, kept separately for each
context: the machine's mode, taken from text and true/false fields such as "state" or "pump_on",
so "vibration while running" and "vibration while idle" are learned apart. How fast each number
changes is learned too, as "<field>_per_s": a leak shows as a tank level falling while the pump is
off, even when the level itself is still in its usual range.

  learning   the first `learn_samples` readings of a context: nothing is flagged yet
  watching   a reading is unusual when it is outside the seen range (plus a margin) and more than
             `threshold` spreads from the average, for `persist` readings in a row. Unusual readings
             are not learned, so a fault never becomes the new normal. It clears after `persist`
             normal readings, or when an operator marks it as normal (that field is learned again).

device.json (all optional; set "baseline": false to turn it off):
  "baseline": {"interval_s": 5, "learn_samples": 120, "threshold": 4, "persist": 3,
               "fields": ["vibration_mm_s", "motor.current_a"], "ignore": ["uptime_s"],
               "context": ["state"], "rates": true}
Unusual readings become field events (kind "anomaly" and "normal_again"), reach rules as
`anomaly.<field>` and `anomalies` (count), and are shown to the model when an operator asks.

Slow drift (a bearing running a little warmer each week) never trips that check, because the range
follows it. So each field also keeps a slow average over `drift_window_h` (default 24 h); after the
first window it is frozen as the reference, and when the slow average moves more than
`drift_threshold` (default 3) spreads away from it, a "drift" event is logged and rules see
`drift.<field>` and `drifting`. It clears when the average comes back, or when an operator marks
the reading as normal (after maintenance, say), which also takes a new reference.
"drift_window_h": 0 turns drift off.

Across a fleet: devices send a summary of what they learned at check-in, and a new device gets the
pooled ranges of the others back. A context it has barely started learning then starts from the
fleet's ranges and only needs a quarter of the usual learning period on its own machine.
Learned state is saved in the state folder, so it survives restarts.
"""
import json
import math
import os
import threading
import time

ALPHA_MIN = 0.002   # after learning, old readings fade slowly: about the last 500 readings count
FAST = 0.3          # short average shown next to the long one
AUTO_CONTEXT = ("state", "mode", "phase", "status")
MAX_FIELDS = 64


class BaselineError(ValueError):
    pass


def flatten(obj, prefix=""):
    """Numbers and context values of a status reading, with nested keys joined by dots."""
    nums, ctx = {}, {}
    if not isinstance(obj, dict):
        return nums, ctx
    for k, v in obj.items():
        key = f"{prefix}{k}"
        if isinstance(v, bool):
            ctx[key] = v
        elif isinstance(v, (int, float)):
            if math.isfinite(v):
                nums[key] = float(v)
        elif isinstance(v, str):
            ctx[key] = v
        elif isinstance(v, dict):
            n, c = flatten(v, key + ".")
            nums.update(n)
            ctx.update(c)
    return nums, ctx


class Stat:
    __slots__ = ("n", "mean", "var", "lo", "hi", "fast", "last", "hits", "oks", "alert",
                 "slow", "slow_t", "watch_t", "ref", "drift")

    def __init__(self, d=None):
        d = d or {}
        self.n, self.mean, self.var = d.get("n", 0), d.get("mean", 0.0), d.get("var", 0.0)
        self.lo, self.hi = d.get("lo"), d.get("hi")
        self.fast, self.last = d.get("fast"), d.get("last")
        self.hits, self.oks, self.alert = 0, 0, d.get("alert")
        self.slow, self.slow_t, self.watch_t = d.get("slow"), d.get("slow_t"), d.get("watch_t")
        self.ref, self.drift = d.get("ref"), d.get("drift")

    def to_dict(self):
        return {"n": self.n, "mean": self.mean, "var": self.var, "lo": self.lo, "hi": self.hi,
                "fast": self.fast, "last": self.last, "alert": self.alert, "slow": self.slow,
                "slow_t": self.slow_t, "watch_t": self.watch_t, "ref": self.ref, "drift": self.drift}

    def learn(self, x):
        self.n += 1
        a = max(1.0 / self.n, ALPHA_MIN)
        d = x - self.mean
        self.mean += a * d
        self.var = (1 - a) * (self.var + a * d * d)
        self.lo = x if self.lo is None else min(self.lo, x)
        self.hi = x if self.hi is None else max(self.hi, x)

    def spread(self):
        """Standard deviation, with a floor so a value that never moved still has a sensible width."""
        width = (self.hi - self.lo) if self.lo is not None else 0.0
        return max(math.sqrt(max(self.var, 0.0)), 0.02 * abs(self.mean), 0.1 * width, 1e-3)

    def unusual(self, x, threshold):
        s = self.spread()
        margin = 0.1 * ((self.hi - self.lo) if self.lo is not None else 0.0) + s
        outside = x < self.lo - margin or x > self.hi + margin
        return outside and abs(x - self.mean) > threshold * s, (x - self.mean) / s


class Baseline:
    def __init__(self, cfg=None, path=None, clock=time.time):
        cfg = {} if cfg in (None, True) else cfg
        if not isinstance(cfg, dict):
            raise BaselineError('"baseline" must be an object or false')
        self.interval_s = float(cfg.get("interval_s", 5))
        self.learn_samples = int(cfg.get("learn_samples", 120))
        self.threshold = float(cfg.get("threshold", 4))
        self.persist = int(cfg.get("persist", 3))
        try:
            self.drift_window_s = float(cfg.get("drift_window_h", 24)) * 3600
            self.drift_threshold = float(cfg.get("drift_threshold", 3))
        except (TypeError, ValueError):
            raise BaselineError("baseline: drift_window_h and drift_threshold must be numbers")
        if not (0.2 <= self.interval_s <= 3600 and 10 <= self.learn_samples <= 100000
                and 1.5 <= self.threshold <= 50 and 1 <= self.persist <= 100):
            raise BaselineError("baseline: interval_s 0.2-3600, learn_samples 10-100000, threshold 1.5-50, persist 1-100")
        if not ((self.drift_window_s == 0 or 36 <= self.drift_window_s <= 720 * 3600) and 1 <= self.drift_threshold <= 50):
            raise BaselineError("baseline: drift_window_h 0 (off) or 0.01-720, drift_threshold 1-50")
        from .wear import Wear, WearError
        try:
            self.wear = Wear(cfg, clock) if cfg.get("limits") else None
        except WearError as e:
            raise BaselineError(str(e))
        self.fields = cfg.get("fields")
        self.ignore = set(cfg.get("ignore") or ())
        self.context = cfg.get("context")
        self.rates = bool(cfg.get("rates", True))
        self._prev = {}        # field -> (time, value) of the last reading in the same context
        self.path, self.clock = path, clock
        self.lock = threading.Lock()
        self.stats = {}        # context label -> field -> Stat
        self.samples = {}      # context label -> readings seen
        self.seeded = {}       # context label -> devices whose pooled ranges it started from
        self.last_ctx = None
        self.last_ts = None
        self._dirty = 0
        self._load()

    # ---- what counts ----
    def _context(self, ctx):
        keys = self.context if self.context is not None else \
            [k for k in sorted(ctx) if k.split(".")[-1] in AUTO_CONTEXT or isinstance(ctx[k], bool)]
        parts = [f"{k}={json.dumps(ctx[k]) if isinstance(ctx[k], bool) else ctx[k]}" for k in keys if k in ctx]
        return ", ".join(parts) or "all"

    def _numbers(self, nums):
        if self.fields is not None:
            return {k: v for k, v in nums.items() if k in self.fields}
        return {k: v for k, v in list(nums.items())[:MAX_FIELDS] if k not in self.ignore}

    # ---- learning ----
    def observe(self, status):
        """Learn from one reading. Returns events: anomalies that started and ones that cleared."""
        nums, ctx = flatten(status)
        label = self._context(ctx)
        events = []
        with self.lock:
            now = self.clock()
            if self.wear:
                events += self.wear.observe(nums, now)  # limits name the field, whatever `fields` says
            nums = self._numbers(nums)
            if self.rates:
                if label != self.last_ctx:
                    self._prev = {}  # no rate across a change of mode: the jump is the mode change
                for k, x in list(nums.items()):
                    if k.endswith("_per_s"):
                        continue
                    p = self._prev.get(k)
                    if p and now > p[0]:
                        nums[f"{k}_per_s"] = (x - p[1]) / (now - p[0])
                    self._prev[k] = (now, x)
            self.last_ctx, self.last_ts = label, now
            table = self.stats.setdefault(label, {})
            n = self.samples[label] = self.samples.get(label, 0) + 1
            learning = n <= self.learn_samples
            for k, x in nums.items():
                st = table.get(k)
                if st is None:
                    if len(table) >= MAX_FIELDS:
                        continue
                    st = table[k] = Stat()
                st.last = x
                st.fast = x if st.fast is None else st.fast + FAST * (x - st.fast)
                if learning or st.n < 10:
                    st.learn(x)
                    continue
                bad, z = st.unusual(x, self.threshold)
                if bad:
                    st.oks, st.hits = 0, st.hits + 1
                    if st.alert is None and st.hits >= self.persist:
                        st.alert = {"since": self.clock(), "z": round(z, 1), "value": x}
                        events.append(self._event("anomaly", k, label, st, x))
                    elif st.alert:
                        st.alert["z"], st.alert["value"] = round(z, 1), x
                    continue
                st.hits = 0
                if st.alert:
                    st.oks += 1
                    if st.oks >= self.persist:
                        st.alert, st.oks = None, 0
                        events.append(self._event("normal_again", k, label, st, x))
                    continue
                st.learn(x)
                self._drift(k, label, st, x, now, events)
            self._dirty += 1
        if events or self._dirty >= 60:
            self.save()
        return events

    def _drift(self, k, label, st, x, now, events):
        """Slow average against the reference from the first drift window (see the module notes)."""
        if not self.drift_window_s or k.endswith("_per_s"):
            return
        if st.slow is None:
            st.slow, st.slow_t, st.watch_t = x, now, now
            return
        dt = max(0.0, now - st.slow_t)
        st.slow_t = now
        st.slow += (1 - math.exp(-dt / self.drift_window_s)) * (x - st.slow)
        if st.ref is None:
            if now - st.watch_t >= self.drift_window_s:
                st.ref = {"mean": st.slow, "spread": st.spread(), "at": now}
            return
        d = (st.slow - st.ref["mean"]) / max(st.ref["spread"], 1e-9)
        if st.drift is None and abs(d) > self.drift_threshold:
            st.drift = {"since": now, "from": round(st.ref["mean"], 4), "to": round(st.slow, 4), "spreads": round(d, 1)}
            events.append(self._drift_event("drift", k, label, st, now))
        elif st.drift:
            st.drift["to"], st.drift["spreads"] = round(st.slow, 4), round(d, 1)
            if abs(d) < 0.6 * self.drift_threshold:
                events.append(self._drift_event("normal_again", k, label, st, now))
                st.drift = None

    def _drift_event(self, kind, field, label, st, now):
        frm, to = st.ref["mean"], st.slow
        over = _ago(now - st.ref["at"])
        if kind == "drift":
            msg = (f"{field} has drifted from about {frm:.3g} to {to:.3g} while {label} "
                   f"({abs(to - frm) / max(st.ref['spread'], 1e-9):.1f} times its usual spread, over {over})")
        else:
            msg = f"{field} is no longer drifting ({to:.3g}; it was about {frm:.3g} {over} ago) while {label}"
        return {"kind": kind, "name": field, "context": label, "value": round(to, 4),
                "normal": [round(frm - 3 * st.ref["spread"], 4), round(frm + 3 * st.ref["spread"], 4)], "message": msg}

    def _event(self, kind, field, label, st, x):
        lo, hi = self._normal(st)
        normal = f"normally {lo:g}" if lo == hi else f"normally {lo:g} to {hi:g}"
        if kind == "anomaly":
            msg = f"{field} is {x:.3g}, outside its learned range ({normal}) while {label}"
        else:
            msg = f"{field} is back to normal ({x:.3g}; {normal}) while {label}"
        return {"kind": kind, "name": field, "context": label, "value": x, "normal": [lo, hi], "message": msg}

    @staticmethod
    def _normal(st):
        s = st.spread()
        return round(max(st.lo, st.mean - 3 * s), 4), round(min(st.hi, st.mean + 3 * s), 4)

    # ---- operators ----
    def accept(self, field=None, context=None):
        """Mark what is happening now as normal: the field (or all flagged ones) is learned again."""
        done = []
        with self.lock:
            for label, table in self.stats.items():
                if context and label != context:
                    continue
                for k, st in list(table.items()):
                    if (field is None and (st.alert or st.drift)) or k == field:
                        table[k] = Stat()
                        if st.last is not None:
                            table[k].learn(st.last)
                        done.append({"name": k, "context": label})
        self.save()
        return done

    def reset(self):
        with self.lock:
            self.stats, self.samples, self._prev, self.seeded = {}, {}, {}, {}
        self.save()

    # ---- fleet ----
    def summary(self):
        """What this device learned, for fleet check-in: settled contexts and fields only, no flagged ones."""
        out = {}
        with self.lock:
            for label, table in self.stats.items():
                if len(out) >= 8 or self.samples.get(label, 0) <= self.learn_samples:
                    continue
                f = {k: {"n": st.n, "mean": round(st.mean, 6), "var": round(st.var, 8), "lo": st.lo, "hi": st.hi}
                     for k, st in table.items() if st.n >= 10 and not st.alert and st.lo is not None}
                if f:
                    out[label] = f
        return out

    def seed(self, prior):
        """Start contexts this device has barely learned from the fleet's pooled ranges. Returns how many."""
        ctxs = prior.get("contexts") if isinstance(prior, dict) else None
        if not isinstance(ctxs, dict):
            return 0
        try:
            devices = max(1, int(prior.get("devices") or 1))
        except (TypeError, ValueError):
            devices = 1
        done = 0
        with self.lock:
            for label, fields in list(ctxs.items())[:16]:
                if (not isinstance(label, str) or not isinstance(fields, dict) or label in self.seeded
                        or self.samples.get(label, 0) >= self.learn_samples // 4):
                    continue
                table = {}
                for k, v in list(fields.items())[:MAX_FIELDS]:
                    try:
                        n, mean, var, lo, hi = int(v["n"]), float(v["mean"]), float(v["var"]), float(v["lo"]), float(v["hi"])
                    except (KeyError, TypeError, ValueError):
                        continue
                    if n >= 10 and var >= 0 and lo <= hi and all(math.isfinite(z) for z in (mean, var, lo, hi)):
                        table[k] = Stat({"n": min(n, 200), "mean": mean, "var": var, "lo": lo, "hi": hi})
                if table:
                    self.stats[label] = table  # the few local readings so far are dropped for the fleet's
                    self.samples[label] = self.learn_samples - self.learn_samples // 4
                    self.seeded[label] = devices
                    done += 1
        if done:
            self.save()
        return done

    # ---- what others read ----
    def active(self):
        with self.lock:
            return [{"name": k, "context": label, **st.alert, "normal": list(self._normal(st))}
                    for label, table in self.stats.items() for k, st in table.items() if st.alert]

    def rule_env(self):
        """Names for trigger and goal rules: anomaly.<field> is true while that field is flagged."""
        on = {}
        for a in self.active():
            node = on
            parts = a["name"].split(".")
            for p in parts[:-1]:
                node = node.setdefault(p, {})
                if not isinstance(node, dict):
                    break
            else:
                node[parts[-1]] = True
        drift = {}
        for d in self.drifting():
            node = drift
            parts = d["name"].split(".")
            for p in parts[:-1]:
                node = node.setdefault(p, {})
                if not isinstance(node, dict):
                    break
            else:
                node[parts[-1]] = True
        env = {"anomaly": on, "anomalies": sum(1 for _ in self.active()), "drift": drift, "drifting": len(self.drifting())}
        if self.wear:
            with self.lock:
                fc = self.wear.forecasts()
            eta = {}
            for k in self.wear.limits:
                node, parts = eta, k.split(".")
                for p in parts[:-1]:
                    node = node.setdefault(p, {})
                node[parts[-1]] = fc[k]["eta_h"] if k in fc else None
            env["eta_h"] = eta
            env["soonest_eta_h"] = min((e["eta_h"] for e in fc.values()), default=None)
        return env

    def drifting(self):
        with self.lock:
            return [{"name": k, "context": label, **st.drift}
                    for label, table in self.stats.items() for k, st in table.items() if st.drift]

    def note_for_model(self):
        """One line per flagged reading, for the operator's question (empty when all is normal)."""
        act, dr = self.active(), self.drifting()
        out = []
        if act:
            lines = [f"- {a['name']}: {a['value']:g}, normally {a['normal'][0]:g} to {a['normal'][1]:g} "
                     f"while {a['context']} (unusual for {max(0, self.clock() - a['since']):.0f} s)" for a in act]
            out.append("Readings outside this machine's learned normal range right now:\n" + "\n".join(lines))
        if dr:
            lines = [f"- {d['name']}: about {d['to']:g} now, it was about {d['from']:g} while {d['context']} "
                     f"(drifting for {_ago(self.clock() - d['since'])})" for d in dr]
            out.append("Readings slowly drifting away from where they were when the machine was learned "
                       "(possible wear, fouling or calibration):\n" + "\n".join(lines))
        if self.wear:
            with self.lock:
                fc = self.wear.forecasts()
            soon = sorted(((k, e) for k, e in fc.items() if e["eta_h"] <= 2 * self.wear.warn_h), key=lambda x: x[1]["eta_h"])
            if soon:
                from .wear import _human
                out.append("Readings heading for their limits if the trend goes on (estimates):\n" + "\n".join(
                    f"- {k}: {e['now']:g} now, {e['bound']} {e['limit']:g}, "
                    f"{'already there' if e['eta_h'] == 0 else 'in about ' + _human(e['eta_h'])}" for k, e in soon))
        return "\n\n".join(out)

    def state(self):
        with self.lock:
            ctxs = []
            for label, table in self.stats.items():
                n = self.samples.get(label, 0)
                ctxs.append({
                    "context": label, "samples": n,
                    "phase": "learning" if n <= self.learn_samples else "watching",
                    "learned_pct": min(100, round(100 * n / self.learn_samples)),
                    "from_fleet": self.seeded.get(label),
                    "fields": {k: {"normal": list(self._normal(st)) if st.n else None,
                                   "average": round(st.mean, 4), "spread": round(st.spread(), 4),
                                   "now": st.last, "recent": None if st.fast is None else round(st.fast, 4),
                                   "unusual": st.alert, "drift": st.drift,
                                   "reference": None if st.ref is None else round(st.ref["mean"], 4)}
                           for k, st in sorted(table.items())},
                })
            cur = self.last_ctx
        return {"interval_s": self.interval_s, "learn_samples": self.learn_samples, "threshold": self.threshold,
                "persist": self.persist, "drift_window_h": self.drift_window_s / 3600, "current_context": cur,
                "contexts": ctxs, "active": self.active(), "drifting": self.drifting(),
                "forecasts": self.wear.forecasts() if self.wear else {}}

    # ---- disk ----
    def _load(self):
        if not self.path or not os.path.exists(self.path):
            return
        try:
            with open(self.path) as f:
                d = json.load(f)
            self.samples = {k: int(v) for k, v in d.get("samples", {}).items()}
            self.stats = {label: {k: Stat(v) for k, v in t.items()} for label, t in d.get("stats", {}).items()}
            self.seeded = {k: int(v) for k, v in (d.get("seeded") or {}).items()}
            if self.wear:
                self.wear.load(d.get("wear"))
        except (OSError, ValueError, TypeError, AttributeError):
            self.stats, self.samples, self.seeded = {}, {}, {}  # a damaged file only costs a new learning period

    def export(self):
        """Everything learned, as plain data (the browser simulator keeps it between steps)."""
        with self.lock:
            return {"samples": dict(self.samples), "seeded": dict(self.seeded), "last_ctx": self.last_ctx,
                    "prev": {k: list(v) for k, v in self._prev.items()},
                    "stats": {label: {k: st.to_dict() for k, st in t.items()} for label, t in self.stats.items()}}

    def restore(self, d):
        """The opposite of export. Anything malformed starts learning again."""
        try:
            samples = {str(k): int(v) for k, v in d["samples"].items()}
            stats = {}
            for label, t in d["stats"].items():
                table = stats[str(label)] = {}
                for k, v in list(t.items())[:MAX_FIELDS]:
                    st = Stat(v)
                    st.n, st.mean, st.var = int(st.n), float(st.mean), float(st.var)
                    st.lo, st.hi = (None, None) if st.lo is None else (float(st.lo), float(st.hi))
                    if st.fast is not None:
                        st.fast = float(st.fast)
                    if st.alert is not None and not isinstance(st.alert, dict):
                        st.alert = None
                    st.ref = st.drift = st.slow = None  # drift is about weeks: not carried in the simulator
                    table[str(k)] = st
            prev = {str(k): (float(v[0]), float(v[1])) for k, v in (d.get("prev") or {}).items()}
        except (KeyError, TypeError, ValueError, AttributeError, IndexError):
            return False
        with self.lock:
            self.samples, self.stats, self._prev = samples, stats, prev
            self.last_ctx = d.get("last_ctx") if isinstance(d.get("last_ctx"), str) else None
        return True

    def save(self):
        if not self.path:
            return
        with self.lock:
            data = {"version": 1, "saved": self.clock(), "samples": self.samples, "seeded": self.seeded,
                    "stats": {label: {k: st.to_dict() for k, st in t.items()} for label, t in self.stats.items()}}
            if self.wear:
                data["wear"] = self.wear.export()
            self._dirty = 0
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(data, f)
            os.replace(tmp, self.path)
        except OSError:
            pass  # a read-only disk must not stop the machine; learning goes on in memory


def _ago(s):
    s = max(0.0, s)
    if s < 120:
        return f"{s:.0f} s"
    if s < 7200:
        return f"{s / 60:.0f} min"
    if s < 172800:
        return f"{s / 3600:.0f} h"
    return f"{s / 86400:.0f} days"


class Sampler:
    """Reads the status every interval and feeds the baseline, logging what it finds."""
    def __init__(self, rt, baseline):
        self.rt, self.b = rt, baseline
        self._stop = threading.Event()
        self._thread = None
        self.last_error = None

    def step(self):
        try:
            with self.rt.lock:
                st = self.rt.status()
        except Exception as e:  # noqa: BLE001  an unreachable machine is reported, not fatal
            self.last_error = str(e)
            return []
        self.last_error = None
        if getattr(self.rt, "trace", None):
            self.rt.trace.status(st)
        events = self.b.observe(st)
        for e in events:
            self.rt._log(source="baseline", kind=e["kind"], name=e["name"], message=e["message"],
                         args={"value": e["value"], "normal": e.get("normal"), "context": e["context"]})
        return events

    def start(self):
        if self._thread:
            return

        def loop():
            while not self._stop.wait(self.b.interval_s):
                self.step()
        self._thread = threading.Thread(target=loop, daemon=True, name="korvena-baseline")
        self._thread.start()

    def stop(self):
        self._stop.set()
        self.b.save()
