"""Compile device.json's checks into a small C safety core for a microcontroller.

`python3 -m korvena_edge safety-core --device device.json --out core/` writes korvena_safety.h and
korvena_safety.c: plain C99, no malloc, no recursion in the checks, fixed-size buffers. The chip next
to the motors and valves runs it on every command, whatever the model or Linux side does:

- argument checks: types, enum, minimum/maximum, integer, maxLength, maxItems (non-finite numbers
  are refused, which is stricter than the Python runtime)
- each function's `requires` rules over the live status, with the same results as the Python
  evaluator (a missing or wrong-typed value blocks the call)
- rate limits, `never` functions, and approval for `confirm` functions
- a latched emergency stop (ks_estop / ks_reset) and an optional watchdog: with
  "safety_core": {"watchdog_s": 0.5}, the core blocks acting calls unless the supervisor called
  ks_heartbeat within that time, so a crashed or hung Linux side leaves the machine safe.
  The emergency and pause functions always pass.

Rules that cannot be expressed without the full runtime (lookups into dictionaries keyed by an
argument, string building) stop the build with a list; --skip-unsupported leaves them to the
Python runtime instead and lists them in the header. Argument "pattern" formats and object
arguments are checked only by the Python runtime and are listed the same way.
"""
import ast
import hashlib
import json
import re

from .device import Device
from .rules import _is_none, compile_rule

ID = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class CGenError(ValueError):
    pass


def c_str(s):
    out = []
    for b in str(s).encode("utf-8"):
        ch = chr(b)
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif 32 <= b < 127 and ch != "?":
            out.append(ch)
        else:
            out.append(f"\\{b:03o}")
    return '"' + "".join(out) + '"'


def c_num(v):
    v = float(v)
    if v != v or v in (float("inf"), float("-inf")):
        raise CGenError("rules and limits must use finite numbers")
    return repr(v)


RUNTIME = r'''
#include <math.h>
#include <string.h>

#if defined(__GNUC__)
#define KS_UNUSED __attribute__((unused))
#else
#define KS_UNUSED
#endif

#define KS_POOL 256

typedef struct {
    const ks_status *st;
    const ks_v *args;
    int err;
    int used, chars_used;
    ks_v pool[KS_POOL];
    char chars[KS_POOL * 5];
} ks_ctx;

static KS_UNUSED ks_v ks_mk(unsigned char t) { ks_v v; memset(&v, 0, sizeof v); v.t = t; return v; }
static KS_UNUSED ks_v kb(int b) { ks_v v = ks_mk(KS_BOOL); v.n = b ? 1.0 : 0.0; return v; }
static KS_UNUSED ks_v kn(double n) { ks_v v = ks_mk(KS_NUM); v.n = n; return v; }
static KS_UNUSED ks_v kstr(const char *s) { ks_v v = ks_mk(KS_STR); v.s = s; return v; }
static KS_UNUSED ks_v knone(void) { return ks_mk(KS_NONE); }
static KS_UNUSED ks_v kmissing(void) { return ks_mk(KS_MISSING); }
static KS_UNUSED ks_v klist(const ks_v *items, int n, int is_set) { ks_v v = ks_mk(KS_LIST); v.items = items; v.len = n; v.is_set = (unsigned char)is_set; return v; }
static KS_UNUSED ks_v ks_get(ks_ctx *c, ks_v v) { if (v.t == KS_MISSING) c->err = 1; return v; }
/* A null reading is unknown: `not x`, `x != y` and `x not in y` on it block, as in Python. */
static KS_UNUSED ks_v ks_known(ks_ctx *c, ks_v v) { if (v.t == KS_NONE) c->err = 1; return v; }
static KS_UNUSED int ks_isnum(ks_v v) { return v.t == KS_NUM || v.t == KS_BOOL; }

static KS_UNUSED int ks_truth(ks_ctx *c, ks_v v) {
    switch (v.t) {
    case KS_BOOL: case KS_NUM: return v.n != 0;
    case KS_STR: return v.s[0] != 0;
    case KS_LIST: return v.len > 0;
    case KS_NONE: return 0;
    default: c->err = 1; return 0;
    }
}

static KS_UNUSED int ks_eq1(ks_v a, ks_v b) {  /* scalars only: lists inside lists never compare equal */
    if (ks_isnum(a) && ks_isnum(b)) return a.n == b.n;
    if (a.t != b.t) return 0;
    if (a.t == KS_NONE) return 1;
    if (a.t == KS_STR) return strcmp(a.s, b.s) == 0;
    return 0;
}

static KS_UNUSED int ks_has(ks_v coll, ks_v x) {
    int i;
    for (i = 0; i < coll.len; i++) if (ks_eq1(coll.items[i], x)) return 1;
    return 0;
}

static KS_UNUSED int ks_sub(ks_v a, ks_v b) {  /* every item of a is in b */
    int i;
    for (i = 0; i < a.len; i++) if (!ks_has(b, a.items[i])) return 0;
    return 1;
}

static KS_UNUSED int ks_eq(ks_v a, ks_v b) {
    int i;
    if (a.t == KS_LIST && b.t == KS_LIST) {
        if (a.is_set != b.is_set) return 0;
        if (a.is_set) return ks_sub(a, b) && ks_sub(b, a);
        if (a.len != b.len) return 0;
        for (i = 0; i < a.len; i++) if (!ks_eq1(a.items[i], b.items[i])) return 0;
        return 1;
    }
    return ks_eq1(a, b);
}

static KS_UNUSED int ks_in(ks_ctx *c, ks_v x, ks_v coll) {
    if (coll.t == KS_LIST) return ks_has(coll, x);
    if (coll.t == KS_STR && x.t == KS_STR) return strstr(coll.s, x.s) != NULL;
    c->err = 1;
    return 0;
}

enum { KS_EQ, KS_NE, KS_LT, KS_LE, KS_GT, KS_GE, KS_IN, KS_NOTIN };

static KS_UNUSED int ks_cmp(ks_ctx *c, int op, ks_v a, ks_v b) {
    int r;
    if (a.t == KS_MISSING || b.t == KS_MISSING) { c->err = 1; return 0; }
    switch (op) {
    case KS_EQ: return ks_eq(a, b);
    case KS_NE: return !ks_eq(a, b);
    case KS_IN: return ks_in(c, a, b);
    case KS_NOTIN: return !ks_in(c, a, b);
    default: break;
    }
    if (a.t == KS_LIST && b.t == KS_LIST && a.is_set && b.is_set) {
        switch (op) {
        case KS_LE: return ks_sub(a, b);
        case KS_LT: return ks_sub(a, b) && !ks_sub(b, a);
        case KS_GE: return ks_sub(b, a);
        default: return ks_sub(b, a) && !ks_sub(a, b);
        }
    }
    if (ks_isnum(a) && ks_isnum(b)) {
        switch (op) {
        case KS_LT: return a.n < b.n;
        case KS_LE: return a.n <= b.n;
        case KS_GT: return a.n > b.n;
        default: return a.n >= b.n;
        }
    }
    if (a.t == KS_STR && b.t == KS_STR) {
        r = strcmp(a.s, b.s);
        switch (op) {
        case KS_LT: return r < 0;
        case KS_LE: return r <= 0;
        case KS_GT: return r > 0;
        default: return r >= 0;
        }
    }
    c->err = 1;  /* the Python runtime raises TypeError here */
    return 0;
}

static KS_UNUSED ks_v ks_arith(ks_ctx *c, char op, ks_v a, ks_v b) {
    if (!ks_isnum(a) || !ks_isnum(b)) { c->err = 1; return kmissing(); }
    switch (op) {
    case '+': return kn(a.n + b.n);
    case '-': return kn(a.n - b.n);
    case '*': return kn(a.n * b.n);
    default:
        if (b.n == 0) { c->err = 1; return kmissing(); }
        return kn(a.n / b.n);
    }
}

static KS_UNUSED ks_v ks_neg(ks_ctx *c, ks_v a) {
    if (!ks_isnum(a)) { c->err = 1; return kmissing(); }
    return kn(-a.n);
}

static KS_UNUSED ks_v *ks_alloc(ks_ctx *c, int n) {
    ks_v *p;
    if (n < 0 || c->used + n > KS_POOL) { c->err = 1; return NULL; }
    p = c->pool + c->used;
    c->used += n;
    return p;
}

static KS_UNUSED ks_v ks_set(ks_ctx *c, ks_v a) {
    const unsigned char *p;
    ks_v *out;
    int n = 0, len;
    if (a.t == KS_LIST) return klist(a.items, a.len, 1);
    if (a.t != KS_STR) { c->err = 1; return kmissing(); }
    /* set("xy") is the set of its characters, as in Python */
    for (p = (const unsigned char *)a.s; *p; p++) if ((*p & 0xC0) != 0x80) n++;
    out = ks_alloc(c, n);
    if (!out) return kmissing();
    n = 0;
    for (p = (const unsigned char *)a.s; *p; p += len) {
        len = 1;
        while (p[len] && (p[len] & 0xC0) == 0x80) len++;
        if (c->chars_used + len + 1 > (int)sizeof c->chars) { c->err = 1; return kmissing(); }
        memcpy(c->chars + c->chars_used, p, (size_t)len);
        c->chars[c->chars_used + len] = 0;
        out[n++] = kstr(c->chars + c->chars_used);
        c->chars_used += len + 1;
    }
    return klist(out, n, 1);
}

static KS_UNUSED ks_v ks_setop(ks_ctx *c, char op, ks_v a, ks_v b) {
    ks_v *out;
    int i, n = 0;
    if (a.t == KS_BOOL && b.t == KS_BOOL) return kb(op == '&' ? (a.n != 0 && b.n != 0) : (a.n != 0 || b.n != 0));
    if (a.t != KS_LIST || b.t != KS_LIST || !a.is_set || !b.is_set) { c->err = 1; return kmissing(); }
    out = ks_alloc(c, a.len + (op == '|' ? b.len : 0));
    if (!out) return kmissing();
    for (i = 0; i < a.len; i++) if (op == '|' || ks_has(b, a.items[i])) out[n++] = a.items[i];
    if (op == '|') for (i = 0; i < b.len; i++) out[n++] = b.items[i];
    return klist(out, n, 1);
}

static KS_UNUSED ks_v ks_len(ks_ctx *c, ks_v a) {
    int i, j, n = 0;
    const unsigned char *p;
    if (a.t == KS_STR) {
        for (p = (const unsigned char *)a.s; *p; p++) if ((*p & 0xC0) != 0x80) n++;
        return kn(n);
    }
    if (a.t != KS_LIST) { c->err = 1; return kmissing(); }
    if (!a.is_set) return kn(a.len);
    for (i = 0; i < a.len; i++) {
        for (j = 0; j < i; j++) if (ks_eq1(a.items[j], a.items[i])) break;
        if (j == i) n++;
    }
    return kn(n);
}

static KS_UNUSED ks_v ks_abs(ks_ctx *c, ks_v a) {
    if (!ks_isnum(a)) { c->err = 1; return kmissing(); }
    return kn(fabs(a.n));
}

static KS_UNUSED ks_v ks_round(ks_ctx *c, ks_v a) {
    if (!ks_isnum(a) || !isfinite(a.n)) { c->err = 1; return kmissing(); }
    return kn(nearbyint(a.n));  /* round half to even, as Python does */
}

static KS_UNUSED ks_v ks_minmax(ks_ctx *c, int want_max, const ks_v *xs, int n) {
    int i;
    ks_v best;
    if (n == 1 && xs[0].t == KS_LIST) { n = xs[0].len; xs = xs[0].items; }
    if (n < 1) { c->err = 1; return kmissing(); }
    best = xs[0];
    for (i = 0; i < n; i++) {
        if (!ks_isnum(xs[i])) { c->err = 1; return kmissing(); }
        if (want_max ? xs[i].n > best.n : xs[i].n < best.n) best = xs[i];
    }
    return best;
}

static KS_UNUSED int ks_utf8_len(const char *s) {
    int n = 0;
    const unsigned char *p;
    for (p = (const unsigned char *)s; *p; p++) if ((*p & 0xC0) != 0x80) n++;
    return n;
}

/* One argument value against its declared type and limits. 0 when it passes. */
static KS_UNUSED int ks_scalar_ok(ks_v v, int type, int has_min, double min, int has_max, double max,
                                  int max_len, const ks_v *options, int n_options) {
    int i, found;
    if (n_options > 0) {
        found = 0;
        for (i = 0; i < n_options; i++) if (ks_eq1(options[i], v)) found = 1;
        if (!found) return 1;
    }
    switch (type) {
    case 1: case 2:  /* number, integer */
        if (v.t != KS_NUM || !isfinite(v.n)) return 1;
        if (type == 2 && v.n != floor(v.n)) return 1;
        if (has_min && v.n < min) return 1;
        if (has_max && v.n > max) return 1;
        return 0;
    case 3:  /* string */
        if (v.t != KS_STR) return 1;
        if (max_len >= 0 && ks_utf8_len(v.s) > max_len) return 1;
        return 0;
    case 4:  /* boolean */
        return v.t != KS_BOOL;
    default:
        return v.t == KS_MISSING;
    }
}
'''


class _Fn:
    def __init__(self, idx, fn):
        self.idx, self.fn, self.name = idx, fn, fn.name
        self.args = list((fn.parameters.get("properties") or {}).keys())
        for a in self.args:
            if not ID.match(a):
                raise CGenError(f"{fn.name}: argument name {a!r} is not usable from C")


class Generator:
    def __init__(self, device, skip_unsupported=False):
        self.dev = device
        self.skip = skip_unsupported
        self.fields = {}  # C name -> dotted path
        self.uncovered = []
        self.fns = [_Fn(i, f) for i, f in enumerate(device.functions.values())]
        self.max_args = max([1] + [len(f.args) for f in self.fns])

    # ---- rule expressions ----
    def field(self, path):
        for seg in path:
            if not ID.match(seg):
                raise CGenError(f"status field {'.'.join(path)!r} is not usable from C")
        name = "__".join(path)
        if self.fields.get(name, ".".join(path)) != ".".join(path):
            raise CGenError(f"status fields {self.fields[name]!r} and {'.'.join(path)!r} clash in C")
        self.fields[name] = ".".join(path)
        return f"ks_get(c, c->st->{name})"

    def path(self, node):
        """['args', 'x'] / ['status', 'pos', 'x'] style path, or None when it is not a plain lookup."""
        if isinstance(node, ast.Name):
            return [node.id]
        if isinstance(node, ast.Attribute):
            base = self.path(node.value)
            return base + [node.attr] if base else None
        if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str):
            base = self.path(node.value)
            return base + [node.slice.value] if base else None
        return None

    def lookup(self, p, fn):
        if p[0] == "args":
            if len(p) != 2:
                raise CGenError("only args.<name> can be read from the arguments")
            if p[1] in fn.args:
                return f"ks_get(c, c->args[{fn.args.index(p[1])}])"
            return "ks_get(c, kmissing())"
        if p[0] == "status":
            p = p[1:]
            if not p:
                raise CGenError("the whole status cannot be used as a value")
        return self.field(p)

    def expr(self, node, fn):
        if isinstance(node, ast.Constant):
            v = node.value
            if v is None:
                return "knone()"
            if isinstance(v, bool):
                return f"kb({int(v)})"
            if isinstance(v, (int, float)):
                return f"kn({c_num(v)})"
            if isinstance(v, str):
                return f"kstr({c_str(v)})"
            raise CGenError(f"constant {v!r} is not supported")
        p = self.path(node)
        if p is not None:
            if p == ["args"]:
                raise CGenError("args can only be used as `'name' in args` or set(args)")
            return self.lookup(p, fn)
        if isinstance(node, ast.BoolOp):
            op = " && " if isinstance(node.op, ast.And) else " || "
            return "kb(" + op.join(f"ks_truth(c, {self.expr(v, fn)})" for v in node.values) + ")"
        if isinstance(node, ast.UnaryOp):
            if isinstance(node.op, ast.Not):
                inner = self.expr(node.operand, fn)
                return f"kb(!ks_truth(c, {inner if _is_none(node.operand) else f'ks_known(c, {inner})'}))"
            if isinstance(node.op, ast.USub):
                return f"ks_neg(c, {self.expr(node.operand, fn)})"
            if isinstance(node.op, ast.UAdd):
                return f"ks_arith(c, '+', kn(0), {self.expr(node.operand, fn)})"
        if isinstance(node, ast.IfExp):
            return f"(ks_truth(c, {self.expr(node.test, fn)}) ? {self.expr(node.body, fn)} : {self.expr(node.orelse, fn)})"
        if isinstance(node, ast.BinOp):
            ops = {ast.Add: "'+'", ast.Sub: "'-'", ast.Mult: "'*'", ast.Div: "'/'"}
            if type(node.op) in ops:
                return f"ks_arith(c, {ops[type(node.op)]}, {self.expr(node.left, fn)}, {self.expr(node.right, fn)})"
            if isinstance(node.op, (ast.BitAnd, ast.BitOr)):
                op = "'&'" if isinstance(node.op, ast.BitAnd) else "'|'"
                return f"ks_setop(c, {op}, {self.expr(node.left, fn)}, {self.expr(node.right, fn)})"
        if isinstance(node, ast.Compare):
            names = {ast.Eq: "KS_EQ", ast.NotEq: "KS_NE", ast.Lt: "KS_LT", ast.LtE: "KS_LE", ast.Gt: "KS_GT",
                     ast.GtE: "KS_GE", ast.In: "KS_IN", ast.NotIn: "KS_NOTIN"}
            parts, left = [], node.left
            for op, right in zip(node.ops, node.comparators):
                if isinstance(op, (ast.In, ast.NotIn)) and self.path(right) == ["args"]:
                    if not (isinstance(left, ast.Constant) and isinstance(left.value, str)):
                        raise CGenError("only a quoted argument name can be tested with `in args`")
                    present = (f"(c->args[{fn.args.index(left.value)}].t != KS_MISSING)"
                               if left.value in fn.args else "0")
                    parts.append(present if isinstance(op, ast.In) else f"!{present}")
                else:
                    a, b = self.expr(left, fn), self.expr(right, fn)
                    if isinstance(op, (ast.NotEq, ast.NotIn)) and not (_is_none(left) or _is_none(right)):
                        a, b = f"ks_known(c, {a})", f"ks_known(c, {b})"
                    parts.append(f"ks_cmp(c, {names[type(op)]}, {a}, {b})")
                left = right
            return "kb(" + " && ".join(parts) + ")"
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            is_set = int(isinstance(node, ast.Set))
            if not node.elts:
                return f"klist(NULL, 0, {is_set})"
            items = ", ".join(self.expr(e, fn) for e in node.elts)
            return f"klist((const ks_v[]){{{items}}}, {len(node.elts)}, {is_set})"
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            f, a = node.func.id, node.args
            if f == "set":
                if not a:
                    return "klist(NULL, 0, 1)"
                if len(a) == 1 and self.path(a[0]) == ["args"]:
                    return f"ks_args_set_{fn.name}(c)"
                if len(a) == 1:
                    return f"ks_set(c, {self.expr(a[0], fn)})"
            if f in ("abs", "len", "round") and len(a) == 1:
                return f"ks_{f}(c, {self.expr(a[0], fn)})"
            if f in ("min", "max") and a:
                items = ", ".join(self.expr(e, fn) for e in a)
                return f"ks_minmax(c, {int(f == 'max')}, (const ks_v[]){{{items}}}, {len(a)})"
        raise CGenError(f"{type(node).__name__} is not supported in the C core")

    # ---- output ----
    def generate(self):
        rule_fns, arg_checks, table, args_sets = [], [], [], []
        for f in self.fns:
            # set(args) builder for this function
            names = ", ".join(c_str(a) for a in f.args) or '""'
            args_sets.append(f"""static KS_UNUSED ks_v ks_args_set_{f.name}(ks_ctx *c) {{
    static const char *const names[] = {{{names}}};
    int i, n = 0;
    ks_v *out = ks_alloc(c, {len(f.args)});
    if (!out && {len(f.args)} > 0) return kmissing();
    for (i = 0; i < {len(f.args)}; i++) if (c->args[i].t != KS_MISSING) out[n++] = kstr(names[i]);
    (void)names;
    return klist(out, n, 1);
}}""")
            rules = []
            for i, (node, message) in enumerate(f.fn.requires):
                src = ast.unparse(node) if hasattr(ast, "unparse") else "rule"
                try:
                    code = self.expr(node.body if isinstance(node, ast.Expression) else node, f)
                except CGenError as e:
                    if not self.skip:
                        raise CGenError(f"{f.name}: rule {src!r}: {e}")
                    self.uncovered.append(f"{f.name}: rule {src} ({e})")
                    continue
                rules.append((i, message, src))
                rule_fns.append(f"/* {f.name}: {src.replace('*/', '* /')} */\n"
                                f"static int ks_rule_{f.name}_{i}(ks_ctx *c) {{ return ks_truth(c, {code}); }}")
            arg_checks.append(self.args_check(f))
            table.append((f, rules))
        fields = sorted(self.fields)
        for name in fields:
            if self.fields[name] in (self.dev.spec.get("derived") or {}):
                self.uncovered.append(f"derived value {self.fields[name]} (fill it in the firmware before ks_check; the C core does not vote or average)")
        return self.header(fields), self.source(rule_fns, arg_checks, table, args_sets)

    def args_check(self, f):
        props = f.fn.parameters.get("properties") or {}
        required = set(f.fn.parameters.get("required") or [])
        lines = [f"static KS_UNUSED const char *ks_args_{f.name}(const ks_v *a) {{"]
        types = {"number": 1, "integer": 2, "string": 3, "boolean": 4}
        for i, name in enumerate(f.args):
            spec = props[name] or {}
            t = spec.get("type")
            lines.append(f"    if (a[{i}].t == KS_MISSING) {{")
            lines.append(f"        if ({int(name in required)}) return {c_str('missing argument ' + name)};")
            lines.append("    } else {")
            if t == "array":
                items = spec.get("items") or {}
                lines.append(f"        if (a[{i}].t != KS_LIST) return {c_str(name + ' must be a list')};")
                if "maxItems" in spec:
                    lines.append(f"        if (a[{i}].len > {int(spec['maxItems'])}) return {c_str(name + ' has too many items')};")
                if items.get("type") == "object" or "pattern" in items:
                    self.uncovered.append(f"{f.name}: format of the items of {name} (checked by the Python runtime)")
                if items:
                    lines.append(f"        {{ int k; for (k = 0; k < a[{i}].len; k++) if ({self.scalar(items, f'a[{i}].items[k]')})"
                                 f" return {c_str(name + ' has an item out of range')}; }}")
            elif t == "object":
                self.uncovered.append(f"{f.name}: object argument {name} (checked by the Python runtime)")
            else:
                lines.append(f"        if ({self.scalar(spec, f'a[{i}]')}) return {c_str(name + ' is not allowed: wrong type or out of range')};")
            if spec.get("pattern"):
                self.uncovered.append(f"{f.name}: pattern of {name} (checked by the Python runtime)")
            lines.append("    }")
            _ = types
        lines.append("    (void)a;\n    return NULL;\n}")
        return "\n".join(lines)

    def scalar(self, spec, v):
        types = {"number": 1, "integer": 2, "string": 3, "boolean": 4}
        t = types.get(spec.get("type"), 0)
        opts = spec.get("enum") or []
        opt_c = "NULL"
        if opts:
            vals = []
            for o in opts:
                vals.append("knone()" if o is None else f"kb({int(o)})" if isinstance(o, bool) else
                            f"kn({c_num(o)})" if isinstance(o, (int, float)) else f"kstr({c_str(o)})")
            opt_c = f"(const ks_v[]){{{', '.join(vals)}}}"
        mn, mx = spec.get("minimum"), spec.get("maximum")
        return (f"ks_scalar_ok({v}, {t}, {int(mn is not None)}, {c_num(mn or 0)}, {int(mx is not None)}, "
                f"{c_num(mx or 0)}, {int(spec.get('maxLength', -1))}, {opt_c}, {len(opts)})")

    def header(self, fields):
        dev = self.dev
        canon = json.dumps(dev.spec, sort_keys=True, separators=(",", ":")).encode()
        h = [f"/* Korvena safety core for {dev.name!s}. Generated from device.json: do not edit by hand.",
             f" * device.json sha256 {hashlib.sha256(canon).hexdigest()}"]
        if self.uncovered:
            h.append(" * Left to the Python runtime (not checked here):")
            h += [f" *   - {u.replace('*/', '* /')}" for u in self.uncovered]
        h.append(" */")
        h.append("""#ifndef KORVENA_SAFETY_H
#define KORVENA_SAFETY_H

/* A value from the machine or an argument. Zero-initialised means missing, which blocks any rule that reads it. */
enum { KS_MISSING = 0, KS_NONE, KS_BOOL, KS_NUM, KS_STR, KS_LIST };
typedef struct ks_v {
    unsigned char t, is_set;
    double n;                     /* KS_NUM, and KS_BOOL as 0 or 1 */
    const char *s;                /* KS_STR, UTF-8 */
    const struct ks_v *items;     /* KS_LIST */
    int len;
} ks_v;
""")
        h.append(f"#define KS_SPEC_SHA256 \"{hashlib.sha256(canon).hexdigest()}\"")
        h.append(f"#define KS_N_FUNCTIONS {len(self.fns)}")
        h.append(f"#define KS_MAX_ARGS {self.max_args}")
        for f in self.fns:
            h.append(f"#define KS_FN_{f.name.upper()} {f.idx}")
            for i, a in enumerate(f.args):
                h.append(f"#define KS_ARG_{f.name.upper()}_{a.upper()} {i}")
        h.append("\n/* Live status: fill the fields you read from the machine; leave the rest missing. A list or set is a\n"
                 " * KS_LIST; a dictionary that a rule tests with `in` is passed as the KS_LIST of its keys. */")
        h.append("typedef struct {")
        for name in fields:
            h.append(f"    ks_v {name};  /* {self.fields[name]} */")
        if not fields:
            h.append("    int unused_;")
        h.append("} ks_status;")
        rated = [f for f in self.fns if f.fn.rate]
        h.append("\ntypedef struct {\n    int estopped;\n    int beat_seen;\n    double last_beat;")
        for f in rated:
            h.append(f"    double rate_{f.name}[{int(f.fn.rate[0]) or 1}];\n    int rate_{f.name}_head, rate_{f.name}_n;")
        h.append("} ks_core;")
        h.append("""
enum { KS_ALLOW = 0, KS_NEEDS_APPROVAL, KS_DENY_UNKNOWN, KS_DENY_NEVER, KS_DENY_ARGS, KS_DENY_STATUS,
       KS_DENY_RULE, KS_DENY_RATE, KS_DENY_STOPPED };
typedef struct { int code; const char *why; } ks_result;

void ks_init(ks_core *k);
/* Check one call. args has KS_MAX_ARGS slots indexed by KS_ARG_<FUNCTION>_<NAME>; st may be NULL
 * when the status could not be read. approved: a person approved this confirm call. */
ks_result ks_check(ks_core *k, int fn, const ks_v *args, const ks_status *st, double now_s, int approved);
void ks_estop(ks_core *k);                    /* latches until ks_reset */
void ks_reset(ks_core *k);                    /* after a person has made the machine safe */
void ks_heartbeat(ks_core *k, double now_s);  /* the supervisor is alive */
int ks_tripped(const ks_core *k, double now_s); /* 1 while acting calls are blocked by stop or watchdog */

/* Helpers for filling values. */
ks_v ks_number(double n);
ks_v ks_boolean(int b);
ks_v ks_text(const char *s);
ks_v ks_list(const ks_v *items, int n);

#endif
""")
        return "\n".join(h)

    def source(self, rule_fns, arg_checks, table, args_sets):
        dev = self.dev
        wd = float((dev.spec.get("safety_core") or {}).get("watchdog_s") or 0)
        always = [f.idx for f in self.fns if f.name in (dev.emergency_function, getattr(dev, "pause_function", None))]
        s = ["/* Generated by korvena_edge safety-core. Do not edit by hand. */", '#include "korvena_safety.h"', RUNTIME]
        s += args_sets + rule_fns + arg_checks
        s.append(f"""
ks_v ks_number(double n) {{ return kn(n); }}
ks_v ks_boolean(int b) {{ return kb(b); }}
ks_v ks_text(const char *s) {{ return kstr(s); }}
ks_v ks_list(const ks_v *items, int n) {{ return klist(items, n, 0); }}

void ks_init(ks_core *k) {{ memset(k, 0, sizeof *k); }}
void ks_estop(ks_core *k) {{ k->estopped = 1; }}
void ks_reset(ks_core *k) {{ k->estopped = 0; }}
void ks_heartbeat(ks_core *k, double now_s) {{ k->beat_seen = 1; k->last_beat = now_s; }}

int ks_tripped(const ks_core *k, double now_s) {{
    if (k->estopped) return 1;
    if ({c_num(wd)} > 0 && (!k->beat_seen || now_s - k->last_beat > {c_num(wd)})) return 1;
    return 0;
}}

static ks_result ks_res(int code, const char *why) {{ ks_result r; r.code = code; r.why = why; return r; }}

ks_result ks_check(ks_core *k, int fn, const ks_v *args, const ks_status *st, double now_s, int approved) {{
    ks_ctx c;
    const char *bad;
    int ok;
    memset(&c, 0, sizeof c);
    c.st = st;
    c.args = args;
    (void)ok; (void)now_s; (void)approved;
    switch (fn) {{""")
        for f, rules in table:
            safety = f.fn.safety
            s.append(f"    case KS_FN_{f.name.upper()}:")
            if safety == "never":
                s.append(f"        return ks_res(KS_DENY_NEVER, {c_str(f.name + ' is not available')});")
                continue
            s.append(f"        bad = ks_args_{f.name}(args);\n        if (bad) return ks_res(KS_DENY_ARGS, bad);")
            if safety in ("act", "confirm"):
                if f.idx not in always:
                    s.append("        if (ks_tripped(k, now_s)) return ks_res(KS_DENY_STOPPED, "
                             "\"stopped: emergency stop latched or the supervisor went quiet\");")
                if f.fn.requires:
                    s.append("        if (!st) return ks_res(KS_DENY_STATUS, \"could not read the device status\");")
                for i, message, _src in rules:
                    s.append(f"        c.err = 0; c.used = 0; c.chars_used = 0; ok = ks_rule_{f.name}_{i}(&c);")
                    s.append(f"        if (c.err) return ks_res(KS_DENY_RULE, {c_str('rule could not be checked: ' + message)});")
                    s.append(f"        if (!ok) return ks_res(KS_DENY_RULE, {c_str(message)});")
                if safety == "confirm":
                    s.append("        if (!approved) return ks_res(KS_NEEDS_APPROVAL, \"waiting for a person to approve\");")
                if f.fn.rate:
                    n, per = int(f.fn.rate[0]), float(f.fn.rate[1])
                    r = f"k->rate_{f.name}"
                    s.append(f"""        while ({r}_n > 0 && now_s - {r}[{r}_head] > {c_num(per)}) {{
            {r}_head = ({r}_head + 1) % {n or 1}; {r}_n--;
        }}
        if ({r}_n >= {n}) return ks_res(KS_DENY_RATE, {c_str(f'{f.name} was called too often')});
        {r}[({r}_head + {r}_n) % {n or 1}] = now_s; {r}_n++;""")
            s.append("        return ks_res(KS_ALLOW, \"\");")
        s.append("    default:\n        return ks_res(KS_DENY_UNKNOWN, \"there is no such function\");\n    }\n}\n")
        return "\n".join(s)


def build(device, skip_unsupported=False):
    """(header text, source text, list of things left to the Python runtime)."""
    g = Generator(device, skip_unsupported)
    h, c = g.generate()
    return h, c, g.uncovered


def build_spec(spec, base_dir=".", skip_unsupported=False):
    return build(Device(spec, base_dir), skip_unsupported)


_ = compile_rule  # rules are validated by Device before they reach the generator
