"""Autonomy: goals the device works toward on its own, started by triggers.

The supervisor ticks every `autonomy.tick_s` seconds:
  1. read the status (one checked read through the runtime),
  2. evaluate triggers. These are plain rules with no model: a `when` trigger
     fires when its rule turns true (with `for_s`, each time it has held that long),
     an `every_s` trigger on a timer,
  3. if a goal is running: stop when `done_when` is true or the step or time
     budget runs out; wait while `wait_while` is true (the arm is still moving);
     otherwise ask the model for the next one or two calls.
Every call goes through Runtime.execute, so ranges, rules, rate limits,
approvals and logging are exactly the same as for a person's request.
An emergency stop or a pause phrase halts the goal and turns autonomy off until
a person turns it back on.
"""
import ast
import itertools
import json
import threading
import time
from collections import deque

from .agent import text_calls
from .adapters import DeviceCallError
from .rules import RuleError, evaluate

MAX_CALLS_PER_STEP = 3
RECENT_ACTIONS = 8
IDLE_STEPS_TO_STOP = 2
REFUSED_STEPS_TO_STOP = 5
# Loops: the model repeats the same step (or alternates two) and the status does not move. After
# LOOP_HINT_AT repeats it is told so in the prompt; after LOOP_STOP_AT the goal stops as stuck.
LOOP_HINT_AT = 2
LOOP_STOP_AT = 4


class Supervisor:
    def __init__(self, runtime, clock=None):
        self.rt = runtime
        self.clock = clock or time.monotonic  # not the wall clock: an NTP jump must not fire or freeze timers
        self.enabled = runtime.device.autonomy_enabled
        self.mission = None
        self.queue = deque(maxlen=5)
        self.episodes = deque(maxlen=50)
        self._prev = {}
        self._since = {}  # for_s triggers: name -> when the rule turned true (or last fired)
        self._last_every = {}
        self._ids = itertools.count(1)
        self._stop = threading.Event()
        self._thread = None
        self.last_status = None
        self.last_error = None

    # ---- control (API and runtime hooks) ----
    def set_enabled(self, on, by="operator"):
        self.enabled = bool(on)
        if not on:
            self.halt(f"autonomy turned off by {by}")
        self.rt._log(source=by, name="autonomy", args={"enabled": self.enabled}, outcome="ok", kind="autonomy")
        return self.state()

    def halt(self, reason, outcome="stopped"):
        if self.mission:
            self._finish(outcome, reason)
        self.queue.clear()

    def start_goal(self, name, by="operator"):
        goal = self.rt.device.goals.get(name)
        if not goal:
            return {"ok": False, "message": f"no goal named {name}"}
        if self.mission and self.mission["goal"] == name:
            return {"ok": True, "message": f"{name} is already running"}
        if self.mission:
            self.queue.append((name, by))
            return {"ok": True, "message": f"{name} will start after {self.mission['goal']}"}
        now = self.clock()
        self.mission = {"id": next(self._ids), "goal": name, "by": by, "started": now, "steps": 0,
                        "idle": 0, "actions": [], "notes": [], "outcome": "running"}
        self.rt._log(source=by, name=f"goal:{name}", args={}, outcome="ok", kind="mission",
                     message=f"started {name}")
        return {"ok": True, "message": f"started {name}"}

    def state(self):
        m = self.mission
        return {
            "enabled": self.enabled,
            "goals": [{"name": g.name, "objective": g.objective, "done_when": g.done_when_text}
                      for g in self.rt.device.goals.values()],
            "triggers": [{"name": t.name, "when": t.when_text, "every_s": t.every_s, "for_s": t.for_s, "start": t.start, "call": t.call}
                         for t in self.rt.device.triggers],
            "mission": _public(m) if m else None,
            "queued": [q[0] for q in self.queue],
            "episodes": [_public(e) for e in list(self.episodes)[-20:]],
            "last_error": self.last_error,
        }

    # ---- the loop ----
    def tick(self):
        """One supervisor step. Returns what happened, for episodes and tests."""
        if not self.enabled:
            return {"skipped": "autonomy off"}
        now = self.clock()
        env = self._read()
        if env is None:
            # Status lost: nothing can be checked, so triggers that stop the machine fire (fail closed).
            fired = self._triggers(None, now)
            if self.mission:
                self._finish("error", self.last_error)
            return {"error": self.last_error, **({"fired": fired} if fired else {})}
        fired = self._triggers(env, now)

        if not self.mission and self.queue:
            name, by = self.queue.popleft()
            self.start_goal(name, by)
        m = self.mission
        if not m:
            return {"fired": fired}
        goal = self.rt.device.goals[m["goal"]]
        if goal.done_when is not None and _check(goal.done_when, env):
            self._finish("done", "goal reached")
            return {"fired": fired, "finished": "done"}
        if now - m["started"] > goal.timeout_s:
            self._finish("gave_up", f"not done after {goal.timeout_s:g} s")
            return {"fired": fired, "finished": "gave_up"}
        if m["steps"] >= goal.max_steps:
            self._finish("gave_up", f"not done after {goal.max_steps} steps")
            return {"fired": fired, "finished": "gave_up"}
        ww = _check(goal.wait_while, env) if goal.wait_while is not None else False
        if ww or (ww is None and _fail_closed(goal.wait_while, env)):  # a missing reading: keep waiting
            return {"fired": fired, "waiting": goal.wait_while_text}
        step = self._plan_step(goal, m)
        return {"fired": fired, "step": step}

    def _read(self):
        """The rule environment from a fresh status read, or None when the status could not be read."""
        try:
            status = self.rt.status()
        except Exception as e:  # noqa: BLE001  a device error or an adapter bug: either way, no readings
            self.last_error = f"could not read status: {e}"
            return None
        self.last_status = status if isinstance(status, dict) else {}
        env = dict(self.last_status)
        env["status"] = self.last_status
        if self.rt.baseline:
            for k, v in self.rt.baseline.rule_env().items():
                env.setdefault(k, v)
        return env

    def _triggers(self, env, now):
        """env None = the status could not be read: only fail-closed triggers are considered, and they
        count their rule as holding."""
        fired = []

        def holds(t):
            if env is None:
                return bool(t.fail_closed)
            v = _check(t.when, env)
            return _fail_closed(t.when, env) if (v is None and t.fail_closed) else bool(v)

        for t in self.rt.device.triggers:
            if env is None and not t.fail_closed:
                continue
            due = False
            if t.when is not None and t.for_s is not None:
                if not holds(t):
                    self._since.pop(t.name, None)
                    continue
                since = self._since.setdefault(t.name, now)
                if now - since < t.for_s:
                    continue
                # Count again from now: if the rule still holds for_s later (the stop failed, or the
                # pump was turned off and on between ticks), it fires again.
                self._since[t.name] = now
                due = True
            elif t.when is not None:
                cur = holds(t)
                prev = self._prev.get(t.name, False)
                self._prev[t.name] = cur
                due = cur and not prev
                if due and t.every_s is not None:  # both: rule must hold when the timer comes round
                    due = False
            if t.every_s is not None:
                last = self._last_every.setdefault(t.name, now)
                if now - last >= t.every_s:
                    self._last_every[t.name] = now
                    due = t.when is None or holds(t)
            if not due:
                continue
            fired.append(t.name)
            if t.start:
                self.start_goal(t.start, by=f"trigger {t.name}")
            else:
                self.rt._ctx.kind = "trigger"
                try:
                    out, outcome = self.rt.execute(t.call, dict(t.args), source=f"trigger {t.name}")
                except Exception as e:  # noqa: BLE001  logged, and the other triggers still run
                    outcome = "device_error"
                    self.last_error = f"trigger {t.name} failed: {e}"[:200]
                    try:
                        self.rt._log(source=f"trigger {t.name}", name=t.call, args=dict(t.args), outcome="device_error",
                                     message=self.last_error)
                    except Exception:  # noqa: BLE001
                        pass
                finally:
                    self.rt._ctx.kind = None
                if self.mission:
                    self.mission["actions"].append({"name": t.call, "args": t.args, "outcome": outcome,
                                                    "by": f"trigger {t.name}", "t": round(now, 2)})
        return fired

    def _plan_step(self, goal, m):
        m["steps"] += 1
        recent = m["actions"][-RECENT_ACTIONS:]
        lines = [f"- {a['name']}({json.dumps(a['args'])}): {a['outcome']}"
                 + (f" ({a['message']})" if a.get("message") else "") for a in recent]
        loop = _loop(m.get("trace", []), self.last_status)
        if loop and loop[1] >= LOOP_STOP_AT and self.mission is m:
            m["steps"] -= 1
            self._finish("stuck", f"repeated {loop[0]} {loop[1]} times and the status did not change")
            return {"stuck": loop[0]}
        hint = ""
        if loop and loop[1] >= LOOP_HINT_AT:
            hint = (f"Note: you have done {loop[0]} {loop[1]} times in a row and the status did not change. "
                    "Doing it again will not move the goal forward. Look at the status for what is left "
                    "and pick a different step, or reply in words if you are stuck.\n")
        user = (f"Status now: {json.dumps(self.last_status, default=str)}\n"
                f"Your recent actions:\n{chr(10).join(lines) if lines else '- none yet'}\n"
                f"{hint}What is the next step?")
        msgs = [{"role": "system", "content": self.rt.device.mission_prompt(goal)}, {"role": "user", "content": user}]
        t0 = time.time()
        sf = self.rt.device.status_function  # the status is already in the prompt, fresh each step
        tools = [t for t in self.rt.device.tools() if t.get("function", {}).get("name") != sf]
        gen = self.rt._estop_gen
        res, err, acted = self._ask_watching(msgs, tools, m, gen)
        if self.rt._estop_gen != gen or not self.enabled or self.mission is not m:
            m["steps"] -= 1
            return {"discarded": "stopped while the model was planning"}
        if err is not None:  # model down: stop the goal, never act blind
            self._finish("error", f"model unavailable: {str(err)[:120]}")
            return {"error": "model unavailable"}
        if acted:  # a trigger acted while the model thought: its plan is for a status that is gone
            m["steps"] -= 1
            return {"discarded": f"trigger {', '.join(acted)} acted while the model was planning"}
        msg = res.get("message", {}) if isinstance(res, dict) else {}
        msg = msg if isinstance(msg, dict) else {}
        reply = msg.get("content") or ""
        reply = reply if isinstance(reply, str) else str(reply)
        tcs = msg.get("tool_calls") or text_calls(reply, set(self.rt.device.functions))
        tcs = tcs[:MAX_CALLS_PER_STEP] if isinstance(tcs, list) else []
        made = []
        self.rt._ctx.text, self.rt._ctx.kind = f"goal {goal.name}", None
        try:
            for tc in tcs:
                if self.rt._estop_gen != gen or not self.enabled:
                    break
                fn = tc.get("function") if isinstance(tc, dict) else None
                fn = fn if isinstance(fn, dict) else {}
                name, args = str(fn.get("name") or ""), fn.get("arguments") or {}
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except ValueError:
                        args = {"_raw": args}
                out, outcome = self.rt.execute(name, args, source=f"goal {goal.name}")
                a = {"name": name, "args": args, "outcome": outcome, "t": round(self.clock(), 2)}
                if outcome != "ok":
                    a["message"] = out[:200]
                m["actions"].append(a)
                made.append(a)
                if name == self.rt.device.emergency_function and outcome == "ok":
                    self.enabled = False
                    self._finish("stopped", "the model called the emergency function")
                    break
        finally:
            self.rt._ctx.text = self.rt._ctx.state = None
        if made:
            trace = m.setdefault("trace", [])
            trace.append((tuple(_key(a) for a in made), self.last_status))
            del trace[:-2 * LOOP_STOP_AT * 2]
        if not made:
            m["idle"] += 1
            if reply.strip():
                m["notes"].append(reply.strip()[:300])
            if m["idle"] >= IDLE_STEPS_TO_STOP and self.mission is m:
                self._finish("stuck", reply.strip()[:200] or "the model made no further calls")
        else:
            m["idle"] = 0
            if all(a["outcome"] in ("blocked", "invalid") for a in made):
                m["refused"] = m.get("refused", 0) + 1
                if m["refused"] >= REFUSED_STEPS_TO_STOP and self.mission is m:
                    self._finish("stuck", f"{m['refused']} steps in a row were refused: {made[-1].get('message', '')[:150]}")
            else:
                m["refused"] = 0
        return {"calls": made, "reply": reply[:300], "wall_s": round(time.time() - t0, 2)}

    def _ask_watching(self, msgs, tools, m, gen):
        """Ask the model in a worker thread and keep checking triggers while it thinks, so a stop rule is
        never held up by a slow model. Returns (reply, error, names of triggers that made a call)."""
        box = {}

        def ask():
            try:
                box["res"] = self.rt.llm.chat(msgs, tools)
            except Exception as e:  # noqa: BLE001
                box["err"] = e

        th = threading.Thread(target=ask, daemon=True, name="korvena-plan")
        th.start()
        acted = []
        every = max(0.2, float(getattr(self.rt.device, "tick_s", 1) or 1))
        calls = {t.name for t in self.rt.device.triggers if t.call}
        while True:
            th.join(every)
            if not th.is_alive():
                break
            if self.rt._estop_gen != gen or not self.enabled or self.mission is not m:
                return None, None, acted  # the caller discards it; the thread's late answer is never used
            env = self._read()
            acted += [n for n in self._triggers(env, self.clock()) if n in calls]
        return box.get("res"), box.get("err") if "res" not in box else None, acted

    def _finish(self, outcome, reason):
        m = self.mission
        if not m:
            return
        m["outcome"], m["reason"], m["ended"] = outcome, reason, self.clock()
        self.episodes.append(m)
        self.mission = None
        self.rt._log(source=f"goal {m['goal']}", name=f"goal:{m['goal']}", args={"steps": m["steps"]},
                     outcome="ok" if outcome == "done" else outcome, kind="mission", message=reason)

    # ---- background thread on the device ----
    def start(self):
        if self._thread:
            return

        def loop():
            while not self._stop.wait(self.rt.device.tick_s):
                try:
                    self.tick()
                except Exception as e:  # noqa: BLE001  the loop must survive one bad tick
                    self.last_error = str(e)[:200]

        self._thread = threading.Thread(target=loop, daemon=True, name="korvena-supervisor")
        self._thread.start()

    def stop(self):
        self._stop.set()


def _key(a):
    return f"{a['name']}({json.dumps(a.get('args') or {}, sort_keys=True, default=str)})"


def _same(a, b):
    """Statuses equal up to small numeric drift (a battery draining, a sensor's noise)."""
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_same(a[k], b[k]) for k in a)
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b))
    if isinstance(a, bool) or isinstance(b, bool):
        return a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(a - b) <= max(0.5, 0.02 * max(abs(a), abs(b)))
    return a == b


def _loop(trace, status_now):
    """(what, repeats) when the last steps repeat one step, or alternate two, with the status back
    where it was a cycle earlier; else None. Real progress (a part sorted, a point reached) changes
    the status, so repeating a step that works is not a loop."""
    best = None
    for period in (1, 2):
        if len(trace) < 2 * period:
            continue
        pattern = [k for k, _ in trace[-period:]]
        if period == 2 and pattern[0] == pattern[1]:
            continue
        reps = 0
        i = len(trace)
        before = status_now
        while i - period >= 0 and [k for k, _ in trace[i - period:i]] == pattern:
            start = trace[i - period][1]          # the status before this cycle began
            if not _same(start, before):
                break
            reps += 1
            before = start
            i -= period
        if reps >= 2 and (best is None or reps > best[1]):
            what = pattern[0][0] if period == 1 else f"{pattern[0][0]} then {pattern[1][0]}"
            if len(pattern[0]) > 1 and period == 1:
                what = " and ".join(pattern[0])
            best = (what, reps)
    return best


def _check(node, env):
    """True or False, or None when the rule cannot be checked (a reading missing or of the wrong kind)."""
    try:
        return bool(evaluate(node, env))
    except (RuleError, TypeError, KeyError, ValueError, ZeroDivisionError, AttributeError, IndexError):
        return None


# Names in a rule that come from learning, not from the machine: unset means "not flagged", never "sensor lost".
LEARNED = {"anomaly", "anomalies", "drift", "drifting", "eta_h", "soonest_eta_h", "args", "True", "False", "None"}


def _paths(node):
    """Field paths a rule reads: `pos.x > 3 and not door` gives [["pos", "x"], ["door"]]."""
    out = []

    def visit(n):
        if isinstance(n, ast.Attribute):
            parts, cur = [], n
            while isinstance(cur, ast.Attribute):
                parts.append(cur.attr)
                cur = cur.value
            if isinstance(cur, ast.Name):
                out.append([cur.id] + parts[::-1])
                return
            visit(cur)
            return
        if isinstance(n, ast.Name):
            out.append([n.id])
            return
        for c in ast.iter_child_nodes(n):
            visit(c)

    visit(node)
    return out


def _fail_closed(node, env):
    """True when a rule could not be checked because a machine reading is missing or null."""
    status = env.get("status") if isinstance(env, dict) else None
    if not isinstance(status, dict):
        return True
    for p in _paths(node):
        if p[0] in LEARNED:
            continue
        if p[0] == "status":
            p = p[1:]
        cur = status
        for k in p:
            if not isinstance(cur, dict) or cur.get(k) is None:
                return True
            cur = cur[k]
    return False


def _true(node, env):
    return bool(_check(node, env))


def _public(m):
    out = {k: v for k, v in m.items() if k not in ("idle", "refused", "trace")}
    out["actions"] = m["actions"][-30:]
    return out


def run_episode(rt, sup, goal=None, max_s=600, tick_s=None, faults=(), on_tick=None):
    """Run a goal on a simulated device in virtual time; returns the episode.

    rt.adapter must be a SimAdapter. `faults` is a list of {"at_s", "fault"}.
    The supervisor's clock is the simulator's clock, so a slow model does not
    make the machine run longer; each model step costs one tick of sim time.
    """
    sim = rt.adapter
    tick = tick_s or rt.device.tick_s
    sup.clock = sim.now
    sup.enabled = True
    pending_faults = sorted(faults, key=lambda f: f.get("at_s", 0))
    if goal:
        sup.start_goal(goal, by="episode")
    started_any = bool(goal)
    n0 = len(sup.episodes)
    while sim.now() < max_s:
        while pending_faults and sim.now() >= pending_faults[0].get("at_s", 0):
            f = pending_faults.pop(0)
            sim.inject(f["fault"])
        r = sup.tick()
        if on_tick:
            on_tick(sim.now(), r, sim.sim.status())
        if sup.mission:
            started_any = True
        elif (started_any or len(sup.episodes) > n0) and not sup.queue:
            break
        if not sup.enabled:
            break
        sim.advance(tick)
    if sup.mission:
        sup._finish("gave_up", f"simulation ended at {max_s:g} s")
    return sup.episodes[-1] if sup.episodes else None
