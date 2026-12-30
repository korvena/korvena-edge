"""The C safety core must reach the same allow/deny decision as the Python runtime.

Generates the core for real example devices and a spec that uses every supported rule feature,
compiles it with the system C compiler next to a driver holding thousands of random calls, and
compares each decision with Device.check. Skipped when no C compiler is installed.
"""
import ast
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from korvena_edge import safety_c  # noqa: E402
from korvena_edge.device import Blocked, Device, Invalid  # noqa: E402

CC = shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")
MISSING = object()

FEATURES = {
    "name": "features", "model": "x", "status_function": "status",
    "emergency": {"function": "stop_all"},
    "safety_core": {"watchdog_s": 0.5},
    "functions": [
        {"name": "status", "safety": "read"},
        {"name": "stop_all", "safety": "act"},
        {"name": "set_speed", "safety": "act",
         "parameters": {"type": "object", "required": ["rpm"], "properties": {
             "rpm": {"type": "integer", "minimum": 0, "maximum": 3000},
             "mode": {"type": "string", "enum": ["eco", "boost"]},
             "label": {"type": "string", "maxLength": 4},
             "ramp": {"type": "number", "minimum": 0.5, "maximum": 10}}},
         "requires": [{"rule": "not estop and door == 'closed'"},
                      {"rule": "args.rpm <= (1500 if temp_c > 60 else 3000)"},
                      {"rule": "'mode' not in args or args.mode != 'boost' or (abs(load - 50) < 30 and round(load / 10) >= 3)"},
                      {"rule": "0 <= temp_c < 90 and max(temp_c, motor_c) - min(temp_c, motor_c) < 40"}],
         "rate_limit": {"max_calls": 3, "per_seconds": 10}},
        {"name": "load_tool", "safety": "confirm",
         "parameters": {"type": "object", "properties": {
             "tool": {"type": "string", "enum": ["drill", "saw", "probe"]},
             "slots": {"type": "array", "maxItems": 3, "items": {"type": "integer", "minimum": 1, "maximum": 8}},
             "dry": {"type": "boolean"}}},
         "requires": [{"rule": "args.tool in tools and set(args) & {'tool', 'slots'} <= set(ready)"},
                      {"rule": "len(ready) >= 1 and 'ok' in banner and status.pos.z >= -0.5 * 2 + 1"},
                      {"rule": "mode in ['auto', 'manual'] and (last_error == None or -last_code < -100)"}]},
        {"name": "format_disk", "safety": "never"},
    ],
}


def literals(spec):
    nums, strs = {0, 1, 50, 60, 90, 100, 170, 99, 30}, {"closed", "open", "printing", "paused", "idle", "x", "y", "z",
                                                       "auto", "manual", "drill", "saw", "ok", "tool", "slots"}
    for f in spec["functions"]:
        for r in f.get("requires", []):
            for n in ast.walk(ast.parse(r["rule"], mode="eval")):
                if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)) and not isinstance(n.value, bool):
                    nums.add(n.value)
                elif isinstance(n, ast.Constant) and isinstance(n.value, str):
                    strs.add(n.value)
    return sorted(nums), sorted(strs)


def rand_value(rng, nums, strs):
    k = rng.random()
    if k < 0.06:
        return MISSING
    if k < 0.1:
        return None
    if k < 0.25:
        return rng.random() < 0.5
    if k < 0.65:
        return rng.choice(nums) + rng.choice([0, 0, 1, -1, 0.5, -0.5, 25, -25, 2.5])
    if k < 0.85:
        return rng.choice(strs) + ("" if rng.random() < 0.8 else " ok")
    return [rng.choice(strs) for _ in range(rng.randint(0, 4))]


def rand_arg(rng, spec, nums, strs):
    k = rng.random()
    if k < 0.15:
        return MISSING
    if k < 0.25:
        return rand_value(rng, nums, strs)
    if "enum" in spec:
        return rng.choice(spec["enum"] + ["other"])
    t = spec.get("type")
    if t in ("number", "integer"):
        lo, hi = spec.get("minimum", -10), spec.get("maximum", 100)
        v = rng.uniform(lo - (hi - lo) * 0.2, hi + (hi - lo) * 0.2)
        return round(v) if (t == "integer" and rng.random() < 0.8) else round(v, 2)
    if t == "string":
        return "abcdefg"[:rng.randint(0, 7)] + ("é" if rng.random() < 0.3 else "")
    if t == "boolean":
        return rng.random() < 0.5
    if t == "array":
        return [rng.randint(-1, 10) for _ in range(rng.randint(0, 5))]
    return rand_value(rng, nums, strs)


def set_path(d, path, v):
    for p in path[:-1]:
        d = d.setdefault(p, {})
        if not isinstance(d, dict):
            return
    d[path[-1]] = v


class CWriter:
    def __init__(self):
        self.decls, self.n = [], 0

    def value(self, v):
        if v is MISSING:
            return "{0}"
        if v is None:
            return "{.t = KS_NONE}"
        if isinstance(v, bool):
            return f"{{.t = KS_BOOL, .n = {int(v)}}}"
        if isinstance(v, (int, float)):
            return f"{{.t = KS_NUM, .n = {float(v)!r}}}"
        if isinstance(v, str):
            return f"{{.t = KS_STR, .s = {safety_c.c_str(v)}}}"
        self.n += 1
        name = f"L{self.n}"
        items = ", ".join(self.value(x) for x in v) or "{0}"
        self.decls.append(f"static const ks_v {name}[] = {{{items}}};")
        return f"{{.t = KS_LIST, .items = {name}, .len = {len(v)}}}"


class SafetyCoreTest(unittest.TestCase):
    def differential(self, spec, base_dir, n=5000, seed=7):
        dev = Device(json.loads(json.dumps(spec)), base_dir)
        h, c, uncovered = safety_c.build(dev)
        self.assertEqual(uncovered, [])
        ref = Device(json.loads(json.dumps(spec)), base_dir)  # its own rate-limit history
        g = safety_c.Generator(Device(json.loads(json.dumps(spec)), base_dir))
        g.generate()
        fields = sorted(g.fields.items())
        fns = list(dev.functions.values())
        nums, strs = literals(spec)
        rng = random.Random(seed)
        w, cases, expected, t = CWriter(), [], [], 1000.0
        for _ in range(n):
            f = rng.choice(fns)
            t += rng.choice([0.5, 1, 2, 4, 11])
            status = None if rng.random() < 0.03 else {}
            sv = {}
            for cname, path in fields:
                v = rand_value(rng, nums, strs)
                sv[cname] = v
                if status is not None and v is not MISSING:
                    set_path(status, path.split("."), v)
            props = (f.parameters.get("properties") or {})
            args, cargs = {}, []
            for a, aspec in props.items():
                v = rand_arg(rng, aspec or {}, nums, strs)
                cargs.append(w.value(v))
                if v is not MISSING:
                    args[a] = v
            try:
                ref.check(f.name, args, status, now=t)
                want = 0
            except (Blocked, Invalid, ArithmeticError):
                want = 1
            expected.append(want)
            cases.append((f.name.upper(), "{" + (", ".join(cargs) or "{0}") + "}",
                          "{" + (", ".join(f".{k} = {w.value(v)}" for k, v in sv.items()) or "0") + "}", status is None, t))
        d = tempfile.mkdtemp()
        open(os.path.join(d, "korvena_safety.h"), "w").write(h)
        open(os.path.join(d, "korvena_safety.c"), "w").write(c)
        beat = "ks_heartbeat(&k, 1e12);" if (spec.get("safety_core") or {}).get("watchdog_s") else ""
        body = ("static const int F[] = {" + ", ".join(f"KS_FN_{x[0]}" for x in cases) + "};\n"
                "static const ks_v A[][KS_MAX_ARGS] = {" + ",\n".join(x[1] for x in cases) + "};\n"
                "static const ks_status S[] = {" + ",\n".join(x[2] for x in cases) + "};\n"
                "static const int NOST[] = {" + ", ".join(str(int(x[3])) for x in cases) + "};\n"
                "static const double T[] = {" + ", ".join(repr(x[4]) for x in cases) + "};\n")
        open(os.path.join(d, "main.c"), "w").write(
            '#include <stdio.h>\n#include "korvena_safety.h"\n' + "\n".join(w.decls) + "\n" + body +
            f"int main(void) {{\n    ks_core k; int i;\n    ks_init(&k); {beat}\n"
            f"    for (i = 0; i < {len(cases)}; i++)\n"
            "        putchar(ks_check(&k, F[i], A[i], NOST[i] ? NULL : &S[i], T[i], 1).code == KS_ALLOW ? '0' : '1');\n"
            "    return 0;\n}\n")
        exe = os.path.join(d, "core")
        b = subprocess.run([CC, "-std=c99", "-O0", "-Wall", "-Wextra", "-Werror", "-pedantic", "-Wno-overlength-strings", "-Wno-missing-field-initializers",
                            "-o", exe, os.path.join(d, "main.c"), os.path.join(d, "korvena_safety.c"), "-lm"],
                           capture_output=True, text=True)
        self.assertEqual(b.returncode, 0, b.stderr[-3000:])
        got = subprocess.run([exe], capture_output=True, text=True, timeout=60).stdout
        mism = [i for i, (x, y) in enumerate(zip(got, expected)) if int(x) != y]
        self.assertEqual(len(got), n)
        self.assertEqual(mism[:5], [], f"first mismatch: {cases[mism[0]] if mism else ''}, python says {expected[mism[0]] if mism else ''}")
        return expected

    @unittest.skipUnless(CC, "no C compiler")
    def test_examples_match_python(self):
        for ex in ("desk-arm", "printer"):
            p = os.path.join(ROOT, "examples", ex, "device.json")
            exp = self.differential(json.load(open(p)), os.path.dirname(p))
            self.assertTrue(0.05 < sum(exp) / len(exp) < 0.98, ex)  # both outcomes are exercised

    @unittest.skipUnless(CC, "no C compiler")
    def test_every_feature_matches_python(self):
        for seed in (11, 12, 13):
            exp = self.differential(FEATURES, HERE, n=8000, seed=seed)
            self.assertGreater(exp.count(0), 30)

    @unittest.skipUnless(CC, "no C compiler")
    def test_stop_watchdog_and_approval(self):
        h, c, _ = safety_c.build(Device(json.loads(json.dumps(FEATURES)), HERE))
        d = tempfile.mkdtemp()
        open(os.path.join(d, "korvena_safety.h"), "w").write(h)
        open(os.path.join(d, "korvena_safety.c"), "w").write(c)
        open(os.path.join(d, "main.c"), "w").write(r'''#include <stdio.h>
#include "korvena_safety.h"
int main(void) {
    ks_core k; ks_v a[KS_MAX_ARGS] = {{0}}; ks_status st = {0};
    static const ks_v ready[] = {{.t = KS_STR, .s = "tool"}, {.t = KS_STR, .s = "slots"}};
    static const ks_v tools[] = {{.t = KS_STR, .s = "drill"}};
    ks_init(&k);
    st.estop = ks_boolean(0); st.door = ks_text("closed"); st.temp_c = ks_number(20); st.motor_c = ks_number(30);
    st.load = ks_number(50);
    a[KS_ARG_SET_SPEED_RPM] = ks_number(1000);
    printf("%d ", ks_check(&k, KS_FN_SET_SPEED, a, &st, 1.0, 0).code == KS_DENY_STOPPED);  /* no heartbeat yet */
    ks_heartbeat(&k, 1.0);
    printf("%d ", ks_check(&k, KS_FN_SET_SPEED, a, &st, 1.2, 0).code == KS_ALLOW);
    printf("%d ", ks_check(&k, KS_FN_SET_SPEED, a, &st, 2.0, 0).code == KS_DENY_STOPPED);  /* supervisor quiet 1 s */
    printf("%d ", ks_check(&k, KS_FN_STOP_ALL, a, &st, 2.0, 0).code == KS_ALLOW);          /* stop always passes */
    ks_heartbeat(&k, 2.0); ks_estop(&k);
    printf("%d ", ks_check(&k, KS_FN_SET_SPEED, a, &st, 2.1, 0).code == KS_DENY_STOPPED);
    printf("%d ", ks_check(&k, KS_FN_STATUS, a, &st, 2.1, 0).code == KS_ALLOW);            /* reads still work */
    ks_reset(&k);
    printf("%d ", ks_check(&k, KS_FN_SET_SPEED, a, &st, 2.2, 0).code == KS_ALLOW);
    st.tools = ks_list(tools, 1); st.ready = ks_list(ready, 2); st.banner = ks_text("all ok");
    st.pos__z = ks_number(0); st.mode = ks_text("auto"); st.last_error = (ks_v){.t = KS_NONE}; st.last_code = ks_number(0);
    a[0] = ks_text("drill"); a[1] = (ks_v){0}; a[2] = (ks_v){0};
    printf("%d ", ks_check(&k, KS_FN_LOAD_TOOL, a, &st, 2.3, 0).code == KS_NEEDS_APPROVAL);
    printf("%d ", ks_check(&k, KS_FN_LOAD_TOOL, a, &st, 2.3, 1).code == KS_ALLOW);
    printf("%d\n", ks_check(&k, KS_FN_FORMAT_DISK, a, &st, 2.3, 1).code == KS_DENY_NEVER);
    return 0;
}
''')
        exe = os.path.join(d, "core")
        b = subprocess.run([CC, "-std=c99", "-Wall", "-Werror", "-o", exe, os.path.join(d, "main.c"),
                            os.path.join(d, "korvena_safety.c"), "-lm"], capture_output=True, text=True)
        self.assertEqual(b.returncode, 0, b.stderr[-2000:])
        self.assertEqual(subprocess.run([exe], capture_output=True, text=True).stdout.split(), ["1"] * 10)

    def test_unsupported_rules_are_listed(self):
        p = os.path.join(ROOT, "examples", "refunds", "device.json")
        dev = Device.load(p)
        with self.assertRaises(safety_c.CGenError):
            safety_c.build(dev)
        _, _, uncovered = safety_c.build(dev, skip_unsupported=True)
        self.assertTrue(any("issue_refund: rule" in u for u in uncovered))


if __name__ == "__main__":
    unittest.main()
