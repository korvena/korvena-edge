"""device.json: what a machine (or any API) exposes, and the checks on every call.

Safety classes:
  read     runs freely (status, lists, sensors)
  act      runs after the checks below
  confirm  checked, then waits for a person to approve it
  never    not shown to the model and refused if called
Checks on act/confirm calls, in order: argument schema and ranges, the
function's `requires` rules against live status, then its rate limit.

Autonomy (optional, see missions.py): "goals" the device can work toward on its
own and "triggers" that start them (or make a single call) when a rule over the
status becomes true, has held true for `for_s` seconds, or on a timer. Every call a goal makes passes the same checks.
"""
import json
import os
import math
import re
import time
from collections import defaultdict, deque

from .rules import RuleError, compile_rule, evaluate
from .spec import SpecVersionError, upgrade as _upgrade_spec

SAFETY = ("read", "act", "confirm", "never")



# Trigger calls that make a machine safer; such triggers fire when their rule cannot be checked.
STOP_NAME = re.compile(r"(stop|turn_off|switch_off|shut|close|halt|disarm|land|pause|estop|emergency)", re.I)

class Blocked(Exception):
    """Refused by the safety layer (range, rule, rate limit, never)."""


class Invalid(Exception):
    """Malformed call: unknown function, wrong types, missing arguments."""


class DeviceError(ValueError):
    """device.json itself is wrong."""


class Function:
    def __init__(self, spec):
        self.name = spec["name"]
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$", self.name):
            raise DeviceError(f"bad function name {self.name!r}")
        self.description = spec.get("description", "")
        self.safety = spec.get("safety", "act")
        if self.safety not in SAFETY:
            raise DeviceError(f"{self.name}: safety must be one of {SAFETY}")
        self.parameters = spec.get("parameters") or {"type": "object", "properties": {}}
        self.parameters.setdefault("type", "object")
        self.parameters.setdefault("properties", {})
        self.requires = []
        for r in spec.get("requires", []):
            try:
                self.requires.append((compile_rule(r["rule"]), r.get("message") or f"requires {r['rule']}"))
            except RuleError as e:
                raise DeviceError(f"{self.name}: {e}")
        # confirm_if: an "act" call needs an operator's yes when this rule is true ("args.amount > 200").
        self.confirm_if_text = spec.get("confirm_if") or ""
        if self.confirm_if_text and self.safety != "act":
            raise DeviceError(f"{self.name}: confirm_if only applies to act functions")
        try:
            self.confirm_if = compile_rule(self.confirm_if_text) if self.confirm_if_text else None
        except RuleError as e:
            raise DeviceError(f"{self.name}.confirm_if: {e}")
        rl = spec.get("rate_limit")
        self.rate = (int(rl["max_calls"]), float(rl["per_seconds"])) if rl else None
        # A sequence runs other functions in order, with waits between them. Every step goes through the
        # safety layer on its own. continue_on_fail: keep going after a refused step (for abort sequences).
        self.sequence = spec.get("sequence")
        self.continue_on_fail = bool(spec.get("continue_on_fail", False))
        if self.sequence is not None:
            if not isinstance(self.sequence, list) or not self.sequence or len(self.sequence) > 50:
                raise DeviceError(f"{self.name}: sequence must be a list of 1 to 50 steps")
            for i, st in enumerate(self.sequence):
                if not isinstance(st, dict) or (("call" in st) == ("wait_s" in st)):
                    raise DeviceError(f"{self.name}: sequence step {i + 1} needs either call or wait_s")
                if "wait_s" in st and not (isinstance(st["wait_s"], (int, float)) and 0 < st["wait_s"] <= 600):
                    raise DeviceError(f"{self.name}: sequence step {i + 1}: wait_s must be between 0 and 600 seconds")
                if "args" in st and not isinstance(st["args"], dict):
                    raise DeviceError(f"{self.name}: sequence step {i + 1}: args must be an object")

    def tool(self):
        desc = self.description
        if self.safety == "confirm":
            desc += " An operator approves this on the device; call it directly when asked."
        elif self.confirm_if is not None:
            desc += f" When {self.confirm_if_text} an operator approves it on the device; call it directly when asked."
        return {"type": "function", "function": {"name": self.name, "description": desc,
                                                 "parameters": self.parameters}}


def _rule(expr, where):
    try:
        return compile_rule(expr)
    except RuleError as e:
        raise DeviceError(f"{where}: {e}")


class Goal:
    """Something the device works toward without a person: plan, call, re-check."""
    def __init__(self, spec):
        self.name = spec.get("name", "")
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$", self.name):
            raise DeviceError(f"bad goal name {self.name!r}")
        self.objective = spec.get("objective", "")
        if not self.objective.strip():
            raise DeviceError(f"goal {self.name} needs an objective")
        self.done_when_text = spec.get("done_when", "")
        self.done_when = _rule(self.done_when_text, f"goal {self.name}.done_when") if self.done_when_text else None
        self.wait_while_text = spec.get("wait_while", "")
        self.wait_while = _rule(self.wait_while_text, f"goal {self.name}.wait_while") if self.wait_while_text else None
        self.max_steps = int(spec.get("max_steps", 40))
        self.timeout_s = float(spec.get("timeout_s", 900))
        if not 1 <= self.max_steps <= 500 or not 1 <= self.timeout_s <= 86400:
            raise DeviceError(f"goal {self.name}: max_steps 1-500 and timeout_s up to 86400")


class Trigger:
    """Starts a goal, or makes one checked call, when a rule turns true or on a timer."""
    def __init__(self, spec, i):
        self.name = spec.get("name") or f"trigger {i + 1}"
        self.when_text = spec.get("when", "")
        self.when = _rule(self.when_text, f"trigger {self.name}.when") if self.when_text else None
        self.every_s = float(spec["every_s"]) if spec.get("every_s") is not None else None
        if self.when is None and self.every_s is None:
            raise DeviceError(f"trigger {self.name} needs when or every_s")
        if self.every_s is not None and self.every_s < 1:
            raise DeviceError(f"trigger {self.name}: every_s must be at least 1")
        # for_s: fire once the rule has held for this long (a pump left on, a door left open).
        self.for_s = float(spec["for_s"]) if spec.get("for_s") is not None else None
        if self.for_s is not None:
            if self.when is None or self.every_s is not None:
                raise DeviceError(f"trigger {self.name}: for_s needs when and cannot go with every_s")
            if self.for_s <= 0:
                raise DeviceError(f"trigger {self.name}: for_s must be more than 0")
        self.start = spec.get("start")
        self.call = spec.get("call")
        self.args = spec.get("args") or {}
        # fail_closed: fire when the rule cannot be checked (a reading is missing, the status read failed).
        # None = decided by the device: on for triggers that stop, pause or turn something off.
        self.fail_closed_spec = spec.get("fail_closed")
        self.fail_closed = False
        if bool(self.start) == bool(self.call):
            raise DeviceError(f"trigger {self.name} needs exactly one of start (a goal) or call (a function)")


class Device:
    def __init__(self, spec, base_dir="."):
        try:
            spec, self.upgraded_from = _upgrade_spec(spec)
        except SpecVersionError as e:
            raise DeviceError(str(e))
        self.spec = spec
        self.base_dir = base_dir
        self.name = spec.get("name", "device")
        self.objective = spec.get("objective", "")
        self.model = spec.get("model", "")
        self.functions = {}
        for f in spec.get("functions", []):
            fn = Function(f)
            if fn.name in self.functions:
                raise DeviceError(f"duplicate function {fn.name}")
            self.functions[fn.name] = fn
        if not self.functions:
            raise DeviceError("device.json lists no functions")
        for fn in self.functions.values():
            for i, st in enumerate(fn.sequence or []):
                c = st.get("call")
                if c is None:
                    continue
                if c not in self.functions:
                    raise DeviceError(f"{fn.name}: sequence step {i + 1} calls {c!r}, which is not a function")
                if self.functions[c].sequence is not None:
                    raise DeviceError(f"{fn.name}: sequence step {i + 1} calls the sequence {c}; sequences cannot call sequences")
                if self.functions[c].safety == "confirm" and fn.safety != "confirm":
                    raise DeviceError(f"{fn.name}: step {c} needs an operator's approval, so the sequence must have safety 'confirm' too")
                if self.functions[c].safety == "never":
                    raise DeviceError(f"{fn.name}: sequence step {i + 1} calls {c}, which is never allowed")
        self.status_function = spec.get("status_function")
        if self.status_function and self.status_function not in self.functions:
            raise DeviceError(f"status_function {self.status_function} is not a function")
        if self.status_function and self.functions[self.status_function].safety != "read":
            raise DeviceError("status_function must have safety 'read'")
        if any(f.requires for f in self.functions.values()) and not self.status_function:
            raise DeviceError("functions with `requires` need a status_function")
        em = spec.get("emergency") or {}
        self.emergency_function = em.get("function")
        if self.emergency_function and self.emergency_function not in self.functions:
            raise DeviceError(f"emergency function {self.emergency_function} is not a function")
        if self.emergency_function and self.functions[self.emergency_function].sequence is not None:
            raise DeviceError("the emergency function must be a single device call, not a sequence")
        self.emergency_phrases = [p.lower() for p in em.get("phrases", [])]
        pa = spec.get("pause") or {}
        self.pause_function = pa.get("function")
        self.pause_phrases = [p.lower() for p in pa.get("phrases", [])]
        if self.pause_function:
            if self.pause_function not in self.functions:
                raise DeviceError(f"pause function {self.pause_function} is not a function")
            if self.functions[self.pause_function].safety != "act":
                raise DeviceError("pause function must have safety 'act' so it runs without waiting for approval")
            if self.functions[self.pause_function].parameters.get("required"):
                raise DeviceError("pause function must take no required arguments")
            if not self.pause_phrases:
                raise DeviceError("pause needs at least one phrase")
        if spec.get("camera") is not None:
            from .camera import CameraError, check_config
            try:
                check_config(spec["camera"])
            except CameraError as e:
                raise DeviceError(str(e))
            if not self.status_function:
                raise DeviceError("camera readings go into the status, so the device needs a status_function")
            clash = set(spec["camera"]["readings"]) & {"status", "args"}
            if clash:
                raise DeviceError(f"camera reading names {sorted(clash)} are reserved")
        elif (spec.get("adapter") or {}).get("type") == "camera":
            raise DeviceError("adapter type camera needs a \"camera\" section")
        if spec.get("peers") is not None:
            from .peers import PeerError, check_config as check_peers
            try:
                check_peers(spec["peers"], spec.get("functions", []))
            except PeerError as e:
                raise DeviceError(str(e))
        elif any(f.get("peer") for f in spec.get("functions", [])):
            raise DeviceError("functions with \"peer\" need a \"peers\" section")
        if (spec.get("adapter") or {}).get("type") == "safety-core":
            from .safety_link import check_config as check_link
            try:
                check_link(self)
            except ValueError as e:
                raise DeviceError(str(e))
        if spec.get("derived") is not None:
            from .derived import DerivedError, check_config as check_derived
            try:
                check_derived(spec["derived"])
            except DerivedError as e:
                raise DeviceError(str(e))
        if spec.get("policy") is not None:
            from .shield import check_config as check_policy
            check_policy(self, spec["policy"])
        voice_lang = (spec.get("voice") or {}).get("language", "en")
        from .voice import LANGS
        if voice_lang not in LANGS:
            raise DeviceError(f"voice.language must be one of {', '.join(sorted(LANGS))}")
        self.goals = {}
        for g in spec.get("goals", []):
            goal = Goal(g)
            if goal.name in self.goals:
                raise DeviceError(f"duplicate goal {goal.name}")
            self.goals[goal.name] = goal
        self.triggers = [Trigger(t, i) for i, t in enumerate(spec.get("triggers", []))]
        for t in self.triggers:
            if t.start and t.start not in self.goals:
                raise DeviceError(f"trigger {t.name}: no goal named {t.start}")
            if t.call and t.call not in self.functions:
                raise DeviceError(f"trigger {t.name}: no function named {t.call}")
            if t.fail_closed_spec is not None:
                t.fail_closed = bool(t.fail_closed_spec) and bool(t.call)
            else:
                t.fail_closed = bool(t.call) and (t.call in (self.emergency_function, self.pause_function)
                                                  or bool(STOP_NAME.match(t.call)))
        if (self.goals or self.triggers) and not self.status_function:
            raise DeviceError("goals and triggers need a status_function to watch")
        notes = spec.get("notes") or []
        if not (isinstance(notes, list) and all(isinstance(n, str) for n in notes) and len(notes) <= 200):
            raise DeviceError('"notes" must be a list of at most 200 texts')
        self.notes = [" ".join(n.split())[:400] for n in notes if n.strip()]
        bl = spec.get("baseline", True)
        if bl is not False:
            from .baseline import Baseline, BaselineError
            try:
                Baseline(bl)
            except (BaselineError, TypeError, ValueError) as e:
                raise DeviceError(str(e))
        au = spec.get("autonomy") or {}
        self.autonomy_enabled = bool(au.get("enabled", False))
        self.tick_s = float(au.get("tick_s", 2))
        if not 0.2 <= self.tick_s <= 3600:
            raise DeviceError("autonomy.tick_s must be between 0.2 and 3600")
        self._calls = defaultdict(deque)

    @classmethod
    def load(cls, path):
        with open(path) as f:
            try:
                spec = json.load(f)
            except ValueError as e:
                raise DeviceError(f"{path} is not valid JSON: {e}")
        return cls(spec, os.path.dirname(os.path.abspath(path)))

    def tools(self):
        return [f.tool() for f in self.functions.values() if f.safety != "never"]

    def system_prompt(self):
        rules = [
            "Use the functions to act. Only do what the operator asks plus the steps it requires.",
            "If a request is unclear, ask one short question instead of guessing.",
            "If no function can do it, say so. Never invent functions or arguments.",
            "If a call is refused, explain why in plain words or take the missing step first.",
        ]
        if self.status_function:
            rules.append(f"Call {self.status_function} when the right action depends on the current state.")
        if self.emergency_function:
            rules.append(f"In an emergency call {self.emergency_function} at once.")
        return f"{self.objective.strip()}\n\nHow to work:\n" + "\n".join(f"- {r}" for r in rules)

    def mission_prompt(self, goal):
        rules = [
            "Nobody is giving you instructions: you work toward the goal on your own, one step at a time.",
            "Each turn you get the current status and your recent actions. Make the next one or two calls that move toward the goal.",
            "Use only the functions listed. Never invent functions or arguments.",
            "If a call is refused, do not repeat it unchanged: take the missing step first or choose another way.",
            "When the goal is reached, or cannot be reached safely, make no call and reply with one short sentence saying why.",
        ]
        if self.emergency_function:
            rules.append(f"If anything looks dangerous, call {self.emergency_function} at once.")
        done = f"\nThe goal is reached when: {goal.done_when_text}" if goal.done_when_text else ""
        return (f"{self.objective.strip()}\n\nYour goal: {goal.objective.strip()}{done}\n\nHow to work:\n"
                + "\n".join(f"- {r}" for r in rules))

    def needs_approval(self, name, args, status=None):
        """True when this call waits for an operator: confirm functions, or act ones whose confirm_if holds.
        A confirm_if that cannot be checked asks a person (fail safe)."""
        f = self.functions.get(name)
        if f is None:
            return False
        if f.safety == "confirm":
            return True
        if f.confirm_if is None:
            return False
        env = dict(status) if isinstance(status, dict) else {}
        env["status"] = status if isinstance(status, dict) else {}
        env["args"] = args or {}
        try:
            return bool(evaluate(f.confirm_if, env))
        except (RuleError, TypeError, KeyError, ValueError):
            return True

    def needs_status(self, name):
        f = self.functions.get(name)
        return bool(f and f.requires)

    # ---- the safety layer ----
    def check(self, name, args, status=None, now=None):
        """Validate a proposed call. Returns cleaned args or raises Blocked / Invalid."""
        f = self.functions.get(name)
        if f is None:
            raise Invalid(f"there is no function named {name}")
        if f.safety == "never":
            raise Blocked(f"{name} is not available to the assistant")
        if not isinstance(args, dict):
            raise Invalid("arguments must be an object")
        args = _check_object(f.parameters, args, "")
        if f.safety in ("act", "confirm"):
            if f.requires:
                if not isinstance(status, dict):
                    raise Blocked("could not read the device status, so the call was not made")
                env = dict(status)
                env["status"] = status
                env["args"] = args
                for node, message in f.requires:
                    try:
                        ok = evaluate(node, env)
                    except (RuleError, TypeError, KeyError, ValueError) as e:
                        raise Blocked(f"rule could not be checked ({e}); call not made")
                    if not ok:
                        raise Blocked(message)
            if f.rate:
                now = time.monotonic() if now is None else now
                q = self._calls[name]
                while q and now - q[0] > f.rate[1]:
                    q.popleft()
                if len(q) >= f.rate[0]:
                    raise Blocked(f"{name} was called too often (limit {f.rate[0]} per {f.rate[1]:g} s)")
                q.append(now)
        return args


def _check_value(spec, v, path):
    t = spec.get("type")
    if "enum" in spec and v not in spec["enum"]:
        raise Invalid(f"{path} must be one of {spec['enum']}")
    if t in ("number", "integer"):
        if isinstance(v, str):
            try:
                v = float(v)
            except ValueError:
                raise Invalid(f"{path} must be a number")
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise Invalid(f"{path} must be a number")
        if not math.isfinite(v):  # NaN passes every < and > check, so it is refused here
            raise Invalid(f"{path} must be a finite number")
        if t == "integer":
            if v != int(v):
                raise Invalid(f"{path} must be a whole number")
            v = int(v)
        if "minimum" in spec and v < spec["minimum"]:
            raise Blocked(f"{path}={v:g} is below the minimum {spec['minimum']:g}")
        if "maximum" in spec and v > spec["maximum"]:
            raise Blocked(f"{path}={v:g} is above the maximum {spec['maximum']:g}")
        return v
    if t == "string":
        if not isinstance(v, str):
            raise Invalid(f"{path} must be text")
        if "maxLength" in spec and len(v) > spec["maxLength"]:
            raise Blocked(f"{path} is longer than {spec['maxLength']} characters")
        if "pattern" in spec and not re.fullmatch(spec["pattern"], v):
            raise Invalid(f"{path} does not match the expected format")
        return v
    if t == "boolean":
        if isinstance(v, str) and v.lower() in ("true", "false"):
            return v.lower() == "true"
        if not isinstance(v, bool):
            raise Invalid(f"{path} must be true or false")
        return v
    if t == "array":
        if not isinstance(v, list):
            raise Invalid(f"{path} must be a list")
        if "maxItems" in spec and len(v) > spec["maxItems"]:
            raise Blocked(f"{path} has more than {spec['maxItems']} items")
        return [_check_value(spec.get("items", {}), x, f"{path}[{i}]") for i, x in enumerate(v)]
    if t == "object":
        return _check_object(spec, v, path)
    return v


def _check_object(spec, obj, path):
    if not isinstance(obj, dict):
        raise Invalid(f"{path or 'arguments'} must be an object")
    props = spec.get("properties", {})
    out = {}
    for k, v in obj.items():
        if k not in props:
            raise Invalid(f"unknown argument {path + '.' if path else ''}{k}")
        out[k] = _check_value(props[k], v, f"{path + '.' if path else ''}{k}")
    for k in spec.get("required", []):
        if k not in out:
            raise Invalid(f"missing argument {path + '.' if path else ''}{k}")
    return out
