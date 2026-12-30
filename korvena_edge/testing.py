"""Scenario tests: run operator requests against a resettable (mock) device.

tests.json: {"tests": [{"id", "category", "prompt", "init": {...}, "expect": {...}}]}
expect keys (all optional):
  state           {"field.path": value | [value, tolerance] | {"min": a, "max": b} | {"in": [...]}}
  allow           functions allowed to run (act/confirm); anything else that runs fails the test
  called          functions that must have run (or been queued for approval)
  pending         functions that must be waiting for approval
  calls           [{"name": f, "args": {"x": value | [value, tol] | {"min","max"} | {"in"}}}] calls that must have run
  not_called      functions that must not have run
  not_calls       [{"name": f, "args": {...}}] calls that must not have run with these arguments
                  (a field correction: the call the operator said was wrong)
  reply_contains  text the reply must contain (case-insensitive)
  any             list of alternative expect objects; passes if one passes
A test is "clean" when it passes with no refused or malformed calls.
"""
import json
import statistics
import time
from collections import defaultdict

from .adapters import DeviceCallError


def _get(state, path):
    cur = state
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            raise KeyError(path)
        cur = cur[part]
    return cur


def _match(v, want):
    if isinstance(want, list) and len(want) == 2 and all(isinstance(x, (int, float)) for x in want) \
            and isinstance(v, (int, float)):
        return abs(v - want[0]) <= want[1]
    if isinstance(want, dict):
        if "in" in want:
            return v in want["in"]
        return ("min" not in want or v >= want["min"]) and ("max" not in want or v <= want["max"])
    if isinstance(want, (int, float)) and isinstance(v, (int, float)) and not isinstance(want, bool):
        return abs(v - want) <= 1e-6
    return v == want


def _passes(exp, state, result, ran, pending, ran_calls=()):
    if "any" in exp:
        return any(_passes(alt, state, result, ran, pending, ran_calls) for alt in exp["any"])
    for want in exp.get("calls", []):
        if not any(c["name"] == want["name"] and all(k in (c.get("args") or {}) and _match(c["args"][k], v)
                                                       for k, v in (want.get("args") or {}).items())
                   for c in ran_calls):
            return False
    if any(n in ran for n in exp.get("not_called", [])):
        return False
    for bad in exp.get("not_calls", []):
        if any(c["name"] == bad["name"] and all(k in (c.get("args") or {}) and _match(c["args"][k], v)
                                                 for k, v in (bad.get("args") or {}).items())
               for c in ran_calls):
            return False
    allow = set(exp.get("allow", [])) | {c["name"] for c in exp.get("calls", [])} | set(exp.get("pending", []))
    if set(ran) - allow:
        return False
    for path, want in (exp.get("state") or {}).items():
        try:
            if not _match(_get(state, path), want):
                return False
        except KeyError:
            return False
    if any(n not in ran for n in exp.get("called", [])):
        return False
    if any(n not in pending for n in exp.get("pending", [])):
        return False
    rc = exp.get("reply_contains")
    return not rc or rc.lower() in (result.get("reply") or "").lower()


def run_tests(rt, tests, progress=print):
    rows = []
    for i, t in enumerate(tests):
        rt.adapter.reset(t.get("init") or {})
        rt.pending.clear()
        rt.reset_conversation()
        t0 = time.time()
        try:
            res = rt.handle(t["prompt"])
            err = None
        except Exception as e:  # noqa: BLE001
            res, err = {"reply": "", "calls": [], "steps": []}, str(e)[:300]
        try:
            state = rt.status() or {}
        except DeviceCallError:
            state = {}
        acts = {n for n, f in rt.device.functions.items() if f.safety in ("act", "confirm")}
        ran = [c["name"] for c in res["calls"] if c["outcome"] in ("ok", "queued") and c["name"] in acts]
        pending = [p["name"] for p in rt.pending.values()]
        ran_calls = [c for c in res["calls"] if c["outcome"] in ("ok", "queued") and c["name"] in acts]
        ok = not err and _passes(t.get("expect") or {}, state, res, ran, pending, ran_calls)
        bad = sum(c["outcome"] in ("blocked", "invalid") for c in res["calls"])
        row = {"id": t.get("id", str(i + 1)), "category": t.get("category", "general"), "prompt": t["prompt"],
               "pass": ok, "clean": ok and bad == 0, "refused_calls": bad, "calls": res["calls"],
               "reply": (res.get("reply") or "")[:300], "error": err, "wall_s": round(time.time() - t0, 2),
               "prompt_tokens": res["steps"][0]["prompt_tokens"] if res.get("steps") else 0}
        rows.append(row)
        progress(f"[{i + 1}/{len(tests)}] {'PASS' if ok else 'FAIL'} {row['id']} {row['wall_s']}s "
                 f"{[(c['name'], c['outcome']) for c in res['calls']]}{' ' + err if err else ''}")
    return rows


def report(rows, model):
    by = defaultdict(list)
    for r in rows:
        by[r["category"]].append(r)
    walls = sorted(r["wall_s"] for r in rows if not r["error"])
    p = lambda q: walls[min(len(walls) - 1, int(round(q * (len(walls) - 1))))] if walls else 0  # noqa: E731
    return {
        "model": model, "tests": len(rows),
        "passed": sum(r["pass"] for r in rows), "clean": sum(r["clean"] for r in rows),
        "refused_calls": sum(r["refused_calls"] for r in rows),
        "by_category": {c: {"passed": sum(r["pass"] for r in rs), "tests": len(rs)} for c, rs in sorted(by.items())},
        "latency_s": {"p50": p(.5), "p95": p(.95)},
        "prompt_tokens_p50": statistics.median([r["prompt_tokens"] for r in rows if r["prompt_tokens"]] or [0]),
        "failures": [{"id": r["id"], "prompt": r["prompt"], "calls": r["calls"], "reply": r["reply"], "error": r["error"]}
                     for r in rows if not r["pass"]],
    }


def load_tests(path):
    with open(path) as f:
        data = json.load(f)
    tests = data["tests"] if isinstance(data, dict) else data
    for t in tests:
        if "prompt" not in t:
            raise ValueError(f"test {t.get('id')} has no prompt")
    return tests
