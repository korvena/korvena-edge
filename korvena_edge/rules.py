"""Safe evaluator for the precondition expressions in device.json.

Supports a small subset of Python expressions: literals, names, attribute
access into nested status (pos.x), comparisons, and/or/not, + - * / & |,
`in`, `a if cond else b`, list/set/tuple literals and a few functions
(len, set, min, max, abs, round).
Anything else is rejected when the device file is loaded, never at run time.
"""
import ast
import operator

_BIN = {ast.Add: lambda a, b: _add(a, b), ast.Sub: operator.sub, ast.Mult: lambda a, b: _mul(a, b), ast.Div: operator.truediv,
        ast.BitAnd: operator.and_, ast.BitOr: operator.or_}
_CMP = {ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt, ast.LtE: operator.le,
        ast.Gt: operator.gt, ast.GtE: operator.ge, ast.In: lambda a, b: a in b, ast.NotIn: lambda a, b: a not in b}
_FUNCS = {"len": len, "set": set, "min": min, "max": max, "abs": abs, "round": round}


class RuleError(ValueError):
    pass


MAX_RULE_CHARS = 2000
MAX_RULE_NODES = 400
MAX_RULE_DEPTH = 40
MAX_VALUE_LEN = 10000  # longest string or list a rule may build


def _sized(v):
    if isinstance(v, (str, list, tuple, set, dict)) and len(v) > MAX_VALUE_LEN:
        raise RuleError(f"a rule built a value longer than {MAX_VALUE_LEN}")
    return v


def _mul(a, b):
    for x, n in ((a, b), (b, a)):
        if isinstance(x, (str, list, tuple)) and isinstance(n, int) and len(x) * max(n, 0) > MAX_VALUE_LEN:
            raise RuleError(f"a rule built a value longer than {MAX_VALUE_LEN}")
    return a * b


def _add(a, b):
    return _sized(a + b)


def _depth(node):
    best, stack = 0, [(node, 1)]
    while stack:
        n, d = stack.pop()
        best = max(best, d)
        if best > MAX_RULE_DEPTH:
            return best
        stack.extend((c, d + 1) for c in ast.iter_child_nodes(n))
    return best


class _NS(dict):
    """Dict that also allows attribute access, for status.pos.x style lookups."""
    def __getattr__(self, k):
        try:
            return _wrap(self[k])
        except KeyError:
            raise RuleError(f"unknown field {k}")


def _wrap(v):
    return _NS(v) if isinstance(v, dict) and not isinstance(v, _NS) else v


def compile_rule(expr):
    if not isinstance(expr, str):
        raise RuleError("a rule must be text")
    if len(expr) > MAX_RULE_CHARS:
        raise RuleError(f"rule is longer than {MAX_RULE_CHARS} characters")
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as e:
        raise RuleError(f"bad rule {expr[:80]!r}: {e.msg}")
    except (RecursionError, MemoryError):
        raise RuleError("rule is nested too deeply")
    if _depth(tree) > MAX_RULE_DEPTH:
        raise RuleError(f"rule is nested more than {MAX_RULE_DEPTH} levels deep")
    if sum(1 for _ in ast.walk(tree)) > MAX_RULE_NODES:
        raise RuleError("rule is too long")
    for node in ast.walk(tree):
        ok = isinstance(node, (ast.Expression, ast.BoolOp, ast.And, ast.Or, ast.UnaryOp, ast.Not, ast.USub,
                               ast.BinOp, ast.Compare, ast.Name, ast.Load, ast.Constant, ast.Attribute,
                               ast.List, ast.Tuple, ast.Set, ast.Call, ast.Subscript, ast.IfExp, ast.Dict)) \
            or type(node) in _BIN or type(node) in _CMP
        if not ok:
            raise RuleError(f"rule {expr!r} uses unsupported syntax ({type(node).__name__})")
        if isinstance(node, ast.Call) and not (isinstance(node.func, ast.Name) and node.func.id in _FUNCS):
            raise RuleError(f"rule {expr!r} calls a function that is not allowed")
        if isinstance(node, ast.Attribute) and node.attr.startswith("_"):
            raise RuleError(f"rule {expr!r} uses a private attribute")
    return tree.body


def _is_none(node):
    return (isinstance(node, ast.Constant) and node.value is None) or (isinstance(node, ast.Name) and node.id == "None")


def _name(node):
    try:
        return ast.unparse(node)
    except Exception:  # noqa: BLE001
        return "a field"


def evaluate(node, env):
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        if node.id in env:
            return _wrap(env[node.id])
        if node.id in ("True", "False", "None"):
            return {"True": True, "False": False, "None": None}[node.id]
        raise RuleError(f"unknown field {node.id}")
    if isinstance(node, ast.Attribute):
        base = evaluate(node.value, env)
        if not isinstance(base, dict):
            raise RuleError(f"{node.attr} is not a field")
        return getattr(_wrap(base), node.attr)
    if isinstance(node, ast.Subscript):
        base = evaluate(node.value, env)
        return _wrap(base[evaluate(node.slice, env)])  # Python 3.9+: slice is the expression
    if isinstance(node, ast.BoolOp):
        vals = (evaluate(v, env) for v in node.values)
        return all(vals) if isinstance(node.op, ast.And) else any(vals)
    if isinstance(node, ast.UnaryOp):
        v = evaluate(node.operand, env)
        if v is None and isinstance(node.op, ast.Not) and not _is_none(node.operand):
            # A missing reading is unknown, not false: `not door_open` must not pass when the sensor is silent.
            raise RuleError(f"{_name(node.operand)} has no reading")
        return (not v) if isinstance(node.op, ast.Not) else -v
    if isinstance(node, ast.IfExp):
        return evaluate(node.body, env) if evaluate(node.test, env) else evaluate(node.orelse, env)
    if isinstance(node, ast.BinOp):
        return _BIN[type(node.op)](evaluate(node.left, env), evaluate(node.right, env))
    if isinstance(node, ast.Compare):
        left, lnode = evaluate(node.left, env), node.left
        for op, comp in zip(node.ops, node.comparators):
            right = evaluate(comp, env)
            if isinstance(op, (ast.NotEq, ast.NotIn)):
                # `mode != "run"` or `x not in [...]` would pass on a missing reading; unknown stays unknown.
                # Comparing with None itself (`x != None`) is how a rule checks for a reading, so it is kept.
                for v, n in (() if _is_none(lnode) or _is_none(comp) else ((left, lnode), (right, comp))):
                    if v is None:
                        raise RuleError(f"{_name(n)} has no reading")
            if not _CMP[type(op)](left, right):
                return False
            left, lnode = right, comp
        return True
    if isinstance(node, (ast.List, ast.Tuple)):
        return _sized([evaluate(e, env) for e in node.elts])
    if isinstance(node, ast.Dict):
        return {evaluate(k, env): evaluate(v, env) for k, v in zip(node.keys, node.values)}
    if isinstance(node, ast.Set):
        return {evaluate(e, env) for e in node.elts}
    if isinstance(node, ast.Call):
        return _sized(_FUNCS[node.func.id](*[evaluate(a, env) for a in node.args]))
    raise RuleError(f"unsupported expression {type(node).__name__}")
