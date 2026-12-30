"""Failure estimates: how long until a slowly moving reading reaches its limit.

A filter clogging, a bearing warming or a tool wearing shows up as a reading creeping toward a limit
over days. For each field with a limit, the device keeps a smoothed point every `step_h` (default
2 h), fits a straight line to the last `fit_h` (default 72 h) and, when the line heads toward the
limit and fits well, estimates the hours left. Rules see `eta_h.<field>` (hours, or null) and
`soonest_eta_h`; a "wear" event is logged when the estimate first drops below `warn_h` (default a
week), with a "normal_again" event when it recovers (after maintenance, say).

"baseline": {"limits": {"filter_dp_bar": {"max": 1.5}, "coolant_l": {"min": 2}}, "warn_h": 168}

Only an estimate: it assumes the trend continues. Never used to allow an action, only to warn and to
start goals (a trigger on `eta_h.filter_dp_bar < 48` can book maintenance).
"""
import math

MAX_POINTS = 120


class WearError(ValueError):
    pass


def check(cfg):
    limits = cfg.get("limits") or {}
    if not isinstance(limits, dict):
        raise WearError("baseline.limits must be an object of field: {min, max}")
    for k, v in limits.items():
        if not isinstance(v, dict) or not any(isinstance(v.get(b), (int, float)) for b in ("min", "max")):
            raise WearError(f"baseline.limits.{k} needs a number for min or max")
    for k, lo, hi in (("warn_h", 1, 24 * 365), ("step_h", 0.01, 48), ("fit_h", 0.1, 24 * 60)):
        if k in cfg and not (isinstance(cfg[k], (int, float)) and lo <= cfg[k] <= hi):
            raise WearError(f"baseline.{k} must be {lo}-{hi}")
    return limits


def fit(points):
    """Slope per hour, intercept and R² of a least-squares line through (t_s, value) points."""
    n = len(points)
    ts = [t / 3600.0 for t, _ in points]
    ys = [y for _, y in points]
    mt, my = sum(ts) / n, sum(ys) / n
    sxx = sum((t - mt) ** 2 for t in ts)
    if sxx == 0:
        return 0.0, my, 0.0
    sxy = sum((t - mt) * (y - my) for t, y in zip(ts, ys))
    slope = sxy / sxx
    syy = sum((y - my) ** 2 for y in ys)
    r2 = (sxy * sxy) / (sxx * syy) if syy else 1.0
    return slope, my - slope * mt, r2


class Wear:
    def __init__(self, cfg, clock):
        self.limits = check(cfg)
        self.warn_h = float(cfg.get("warn_h", 168))
        self.step_s = float(cfg.get("step_h", 2)) * 3600
        self.fit_s = float(cfg.get("fit_h", 72)) * 3600
        self.clock = clock
        self.series = {}   # field -> {"avg", "avg_t", "points": [[t, v]], "warned"}

    def load(self, d):
        self.series = {k: v for k, v in (d or {}).items() if k in self.limits and isinstance(v, dict)}

    def export(self):
        return self.series

    def observe(self, nums, now):
        """Feed one reading (flattened numbers). Returns wear events that started or cleared."""
        events = []
        for k, lim in self.limits.items():
            x = nums.get(k)
            if not isinstance(x, (int, float)) or isinstance(x, bool) or math.isnan(x):
                continue
            s = self.series.setdefault(k, {"avg": x, "avg_t": now, "points": [], "warned": None})
            dt = max(0.0, now - s["avg_t"])
            s["avg"] += (1 - math.exp(-dt / max(self.step_s / 2, 1))) * (x - s["avg"])
            s["avg_t"] = now
            pts = s["points"]
            if not pts or now - pts[-1][0] >= self.step_s:
                pts.append([now, round(s["avg"], 6)])
                del pts[:-MAX_POINTS]
                events += self._check(k, lim, s, now)
        return events

    def estimate(self, k, now=None):
        """{eta_h, slope_per_h, limit, fit} for one field, or None when there is no trend toward the limit."""
        s, lim = self.series.get(k), self.limits.get(k)
        if not s or not lim:
            return None
        now = self.clock() if now is None else now
        pts = [p for p in s["points"] if now - p[0] <= self.fit_s]
        if len(pts) < 6 or pts[-1][0] - pts[0][0] < 0.25 * self.fit_s:
            return None
        slope, b, r2 = fit(pts)
        cur = s["avg"]
        out = None
        for bound, sign in (("max", 1), ("min", -1)):
            limit = lim.get(bound)
            if not isinstance(limit, (int, float)) or slope * sign <= 0 or r2 < 0.6:
                continue
            gap = (limit - cur) * sign
            eta = 0.0 if gap <= 0 else gap / abs(slope)
            if out is None or eta < out["eta_h"]:
                out = {"eta_h": round(eta, 1), "slope_per_h": round(slope, 6), "limit": limit, "bound": bound,
                       "now": round(cur, 4), "fit": round(r2, 2)}
        return out

    def _check(self, k, lim, s, now):
        e = self.estimate(k, now)
        if e and e["eta_h"] <= self.warn_h and not s["warned"]:
            s["warned"] = {"since": now, "eta_h": e["eta_h"]}
            when = "now" if e["eta_h"] == 0 else f"in about {_human(e['eta_h'])}"
            return [{"kind": "wear", "name": k, "value": e["now"], "normal": None, "context": "trend",
                     "message": f"{k} is heading for its {e['bound']} of {e['limit']:g} ({e['slope_per_h'] * 24:+.3g} a day): reaches it {when}",
                     "estimate": e}]
        if s["warned"] and (not e or e["eta_h"] > 1.5 * self.warn_h):
            s["warned"] = None
            return [{"kind": "normal_again", "name": k, "value": s["avg"], "normal": None, "context": "trend",
                     "message": f"{k} is no longer heading for its limit"}]
        return []

    def forecasts(self, now=None):
        now = self.clock() if now is None else now
        return {k: e for k in self.limits if (e := self.estimate(k, now))}


def _human(h):
    if h < 48:
        return f"{h:.0f} h"
    return f"{h / 24:.0f} days"
