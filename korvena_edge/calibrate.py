"""Fit the simulator to the real machine.

The device keeps a trace of what really happened (state/trace.jsonl: each status reading and each call
that reached the machine). `korvena_edge calibrate --trace trace.jsonl` replays that trace in the
simulator and tunes its numbers (time constants, rates, and constant state values used by the
dynamics, such as a pump's flow or a heater's power) until the simulated readings follow the real
ones. New releases are then tested against how this machine really behaves, not a guess.

Only numbers change; the shape of the simulation (which values exist and how they relate) stays as
written. The report says how far off each reading was before and after, so a fit that cannot follow
a reading (a missing effect in the simulation) is visible.

"sim": {"calibrate": ["state.outflow_l_s", "dynamics.0.tau_s"]} picks the numbers to tune; without it,
every tau_s, numeric rate and constant used by the dynamics is tuned.
"""
import copy
import json
import math
import os
import re
import threading
import time

from .adapters import DeviceCallError
from .sim import Sim, SimAdapter, SimError

TRACE_MAX_BYTES = 5 * 1024 * 1024
SEGMENT_S = 120.0       # the replay starts again from the real readings this often
MAX_REPLAY_S = 1800.0   # replayed seconds per evaluation, spread over the whole trace


class Trace:
    """Appends readings and machine calls to a JSON-lines file, keeping the last ~10 MB."""
    def __init__(self, path, max_bytes=TRACE_MAX_BYTES):
        self.path, self.max_bytes = path, max_bytes
        self.lock = threading.Lock()

    def _write(self, entry):
        line = json.dumps(entry, default=str, separators=(",", ":")) + "\n"
        with self.lock:
            try:
                if os.path.exists(self.path) and os.path.getsize(self.path) > self.max_bytes:
                    os.replace(self.path, self.path + ".1")
                with open(self.path, "a") as f:
                    f.write(line)
            except OSError:
                pass

    def status(self, st):
        if isinstance(st, dict):
            vals = {k: v for k, v in st.items() if isinstance(v, (int, float, bool)) or isinstance(v, str) and len(v) < 40}
            self._write({"t": round(time.time(), 3), "status": vals})

    def call(self, name, args, outcome):
        if outcome == "ok":
            self._write({"t": round(time.time(), 3), "call": name, "args": args or {}})

    def read(self):
        out = []
        for p in (self.path + ".1", self.path):
            out += load_trace(p) if os.path.exists(p) else []
        return out


def load_trace(src):
    """Trace entries from a file path, JSON-lines text or a list, sorted by time."""
    if isinstance(src, list):
        rows = src
    else:
        text = src
        if isinstance(src, str) and "\n" not in src and os.path.exists(src):
            with open(src) as f:
                text = f.read()
        rows = []
        for line in str(text).splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue  # a line cut short by a power cut
    rows = [r for r in rows if isinstance(r, dict) and isinstance(r.get("t"), (int, float))
            and (isinstance(r.get("status"), dict) or isinstance(r.get("call"), str))]
    return sorted(rows, key=lambda r: r["t"])


# ---------------------------------------------------------------- what can be tuned

def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def tunables(sim_spec):
    """Paths of the numbers the fit may change: dynamics.i.tau_s, dynamics.i.rate, state.<name>."""
    if sim_spec.get("calibrate"):
        return [p for p in sim_spec["calibrate"] if _get(sim_spec, p) is not None]
    state = sim_spec.get("state") or {}
    dyn = sim_spec.get("dynamics") or []
    written = {d.get("var") for d in dyn}
    for group in ("functions", "faults"):
        for f in (sim_spec.get(group) or {}).values():
            written |= set((f or {}).get("set") or {})
    for e in sim_spec.get("events") or []:
        written |= set((e or {}).get("set") or {})
    written |= set(sim_spec.get("derived") or {})
    used, paths = set(), []
    for i, d in enumerate(dyn):
        if _num(d.get("tau_s")) and d["tau_s"] > 0:
            paths.append(f"dynamics.{i}.tau_s")
        rate = d.get("rate")
        if _num(rate) and rate != 0 or isinstance(rate, str) and re.fullmatch(r"-?\d+(\.\d+)?", rate.strip()) and float(rate) != 0:
            paths.append(f"dynamics.{i}.rate")
        for key in ("toward", "approach", "change", "rate", "when"):
            used |= set(re.findall(r"[A-Za-z_]\w*", str(d.get(key, ""))))
    for name in sorted(used):
        if name in state and name not in written and _num(state[name]) and state[name] != 0:
            paths.append(f"state.{name}")
    return paths


def _get(spec, path):
    cur = spec
    for part in path.split("."):
        if isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        elif isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    try:
        return float(cur)
    except (TypeError, ValueError):
        return None


def _set(spec, path, value):
    parts = path.split(".")
    cur = spec
    for part in parts[:-1]:
        cur = cur[int(part)] if isinstance(cur, list) else cur[part]
    last = parts[-1]
    old = cur[int(last)] if isinstance(cur, list) else cur[last]
    v = round(value, 6)
    if isinstance(old, str):
        v = repr(v)
    elif isinstance(old, int) and not isinstance(old, bool) and float(v).is_integer():
        v = int(v)
    if isinstance(cur, list):
        cur[int(last)] = v
    else:
        cur[last] = v


# ---------------------------------------------------------------- replay

def _segments(trace):
    """Split the trace into replay segments that start at a status reading."""
    if not trace:
        return []
    segs, cur, start = [], [], None
    for r in trace:
        if start is None:
            if "status" not in r:
                continue
            start = r["t"]
        if r["t"] - start > SEGMENT_S and "status" in r and cur:
            segs.append(cur)
            cur, start = [], r["t"]
        cur.append(r)
    if cur:
        segs.append(cur)
    segs = [s for s in segs if sum(1 for r in s if "status" in r) >= 3]
    total = sum(s[-1]["t"] - s[0]["t"] for s in segs)
    if total > MAX_REPLAY_S and segs:                       # spread the replayed time over the trace
        keep = max(1, int(len(segs) * MAX_REPLAY_S / total))
        step = len(segs) / keep
        segs = [segs[int(i * step)] for i in range(keep)]
    return segs


def fields_of(trace, sim_state, skip=()):
    """Numeric readings that both the machine reports and the simulation has (not the numbers being tuned)."""
    seen = {}
    for r in trace:
        for k, v in (r.get("status") or {}).items():
            if _num(v) and k in sim_state and _num(sim_state[k]) and k not in skip:
                seen.setdefault(k, []).append(float(v))
    return {k: (max(vs) - min(vs)) or max(1.0, abs(vs[0]) * 0.05) for k, vs in seen.items() if len(vs) >= 3}


def replay(device, sim_spec, trace, segments, fields, fixed=()):
    """Sum of squared errors per field (in units squared) and the count of compared readings.

    One simulation runs through the whole trace so values only the simulation knows (a setpoint a call
    set an hour ago) carry over. At the start of each replayed segment the readings the machine reports
    are copied in (not the tuned constants); between segments calls are applied without moving time."""
    sse, n = {k: 0.0 for k in fields}, {k: 0 for k in fields}
    ad = SimAdapter(device, sim_spec)
    names = set(device.functions)
    windows = [(seg[0]["t"], seg[-1]["t"]) for seg in segments]
    wi, last = 0, None
    for r in trace:
        while wi < len(windows) and r["t"] > windows[wi][1]:
            wi, last = wi + 1, None
        inside = wi < len(windows) and windows[wi][0] <= r["t"] <= windows[wi][1]
        if inside and last is not None and r["t"] > last:
            ad.sim.advance(r["t"] - last)
        if "call" in r:
            if r["call"] in names:
                try:
                    ad.call(r["call"], r.get("args") or {})
                except (DeviceCallError, SimError, TypeError, ValueError, KeyError):
                    pass
            if inside:
                last = r["t"]
            continue
        if not inside:
            continue
        st = r["status"]
        if last is None:                                   # segment start: take the real readings
            ad.sim.state.update({k: v for k, v in st.items() if k in ad.sim.initial and k not in fixed
                                 and isinstance(v, (int, float, bool))})
            ad.sim._derive()
            last = r["t"]
            continue
        last = r["t"]
        for k in fields:
            real, sim = st.get(k), ad.sim.state.get(k)
            if _num(real) and _num(sim):
                sse[k] += (float(sim) - float(real)) ** 2
                n[k] += 1
    return sse, n


def _score(sse, n, fields):
    return sum(sse[k] / n[k] / (fields[k] ** 2) for k in fields if n[k]) / max(1, sum(1 for k in fields if n[k]))


def calibrate(device, trace, rounds=24, log=None):
    """Tune the device's sim numbers to the trace. Returns {sim, report}; raises ValueError when it cannot."""
    sim_spec = copy.deepcopy(device.spec.get("sim") or {})
    if not sim_spec.get("state"):
        raise ValueError("this device.json has no sim section to fit")
    Sim(sim_spec, list(device.functions))                     # fail early on a broken sim
    trace = load_trace(trace)
    params = tunables(sim_spec)
    consts = {p.split(".", 1)[1] for p in params if p.startswith("state.")}
    fields = fields_of(trace, sim_spec["state"], consts)
    if not fields:
        raise ValueError("the trace has no readings that the simulation also has (status names must match sim.state)")
    segs = _segments(trace)
    if not segs:
        raise ValueError("the trace is too short: it needs a few minutes of status readings")
    if not params:
        raise ValueError("nothing to tune: the sim has no tau_s, numeric rates or constants used by its dynamics")

    def score(spec):
        sse, n = replay(device, spec, trace, segs, fields, consts)
        return _score(sse, n, fields), sse, n

    best = copy.deepcopy(sim_spec)
    base_score, base_sse, base_n = score(best)
    cur = base_score
    start = {p: _get(sim_spec, p) for p in params}
    factor = 2.0
    for rnd in range(rounds):
        improved = False
        for p in params:
            v = _get(best, p)
            for f in (factor, 1 / factor):
                nv = v * f
                if not (abs(start[p]) / 20 <= abs(nv) <= abs(start[p]) * 20):
                    continue
                trial = copy.deepcopy(best)
                _set(trial, p, nv)
                try:
                    s = score(trial)[0]
                except (SimError, ValueError, ZeroDivisionError, OverflowError):
                    continue
                if s < cur * 0.999:
                    best, cur, improved = trial, s, True
                    break
        if log:
            log(f"round {rnd + 1}: error {cur:.4f}")
        if not improved:
            factor = math.sqrt(factor)
            if factor < 1.02:
                break
    _, sse, n = score(best)
    report = {
        "readings": sum(1 for r in trace if "status" in r), "calls": sum(1 for r in trace if "call" in r),
        "replayed_s": round(sum(s[-1]["t"] - s[0]["t"] for s in segs), 1), "segments": len(segs),
        "error_before": round(base_score, 5), "error_after": round(cur, 5),
        "improvement_pct": round(100 * (1 - cur / base_score), 1) if base_score > 0 else 0.0,
        "params": {p: {"before": start[p], "after": _get(best, p)} for p in params if _get(best, p) != start[p]},
        "unchanged": [p for p in params if _get(best, p) == start[p]],
        "fields": {k: {"rmse_before": round(math.sqrt(base_sse[k] / base_n[k]), 4) if base_n[k] else None,
                       "rmse_after": round(math.sqrt(sse[k] / n[k]), 4) if n[k] else None,
                       "range": round(fields[k], 4)} for k in fields},
    }
    poor = [k for k, v in report["fields"].items() if v["rmse_after"] is not None and v["rmse_after"] > 0.1 * fields[k]]
    if poor:
        report["note"] = (f"Still far off for {', '.join(poor)}: the simulation may be missing an effect there "
                          "(a leak, a load, a limit). Tuning numbers cannot add it.")
    # Kept in the sim so the safety case can say how closely the simulator follows this machine.
    best["calibrated"] = {"at": time.strftime("%Y-%m-%d", time.gmtime()), "readings": report["readings"],
                          "replayed_s": report["replayed_s"], "improvement_pct": report["improvement_pct"],
                          "fit": {k: round(1 - v["rmse_after"] / fields[k], 3) for k, v in report["fields"].items()
                                  if v["rmse_after"] is not None},
                          "poor": poor}
    return {"sim": best, "report": report}
