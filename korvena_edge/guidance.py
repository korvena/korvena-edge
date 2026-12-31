"""Turn the plain-language guidance a person types ("Never run a pump when the tank level is below
10 percent. Coolant temperature max 45 C. Ask before switching pumps.") into checks the board
enforces, not just words in the AI's prompt.

Each sentence becomes at most one of:
  - a `requires` rule on the actions it names (never X when reading < N, never X without Y on),
  - an operator approval (ask before X),
  - a stop trigger (reading max/min N calls the pause or emergency function).
Sentences it cannot match to the machine's readings and actions stay advice for the AI, and the
report says so and why, so nobody believes a rule is enforced when it is not. Stdlib only.
"""
import copy
import re

NUM = r"(-?\d+(?:\.\d+)?)"
STOP = {"the", "a", "an", "is", "are", "of", "any", "on", "its", "it", "be", "to", "keep", "must", "should",
        "always", "level", "value", "reading", "percent", "c", "degrees", "goes", "gets", "drops", "falls",
        "rises", "stays", "stay", "never", "not"}
SYN = {"temp": "temperature", "temperatures": "temperature", "c": "temperature", "pressures": "pressure"}
OFF_WORDS = ("turn_off", "stop", "close", "all_off", "emergency", "reset", "hold", "pause", "off", "get_", "read")
LOW = r"below|under|less than|lower than|beneath|<"
HIGH = r"above|over|more than|higher than|greater than|exceeds?|>"
MAX = r"max(?:imum)?|at most|no more than|not more than|must not exceed|should not exceed|never above|not above|must stay below|stay below|below|under|up to"
MIN = r"min(?:imum)?|at least|no less than|not less than|never below|not below|must stay above|stay above|above"


def _tok(text):
    out = []
    for w in re.findall(r"[a-z]+|\d+", text.lower()):
        w = SYN.get(w, w)
        if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        if w.endswith("ing") and len(w) > 5:
            w = w[:-3]
        out.append(w)
    return out


def _words(text):
    return [w for w in _tok(text) if w not in STOP and not w.isdigit()]


def _match(words, names):
    """Names whose tokens share the most words with the phrase (all ties kept)."""
    scored = []
    for n in names:
        nt = set(_tok(n.replace("_", " ")))
        s = sum(1 for w in words if w in nt or any(len(w) >= 4 and t.startswith(w[:4]) for t in nt if len(t) >= 4))
        if s:
            scored.append((s, n))
    if not scored:
        return []
    best = max(s for s, _ in scored)
    return [n for s, n in scored if s == best]


def _is_off(name):
    """Stops, reads and resets: whole words of the name ("closet_light" is not "close")."""
    words = name.lower().split("_")
    return any(name.lower().startswith(w) if w.endswith("_") else (w in name.lower()) if "_" in w else w in words
               for w in OFF_WORDS)


def _starters(spec):
    emergency = (spec.get("emergency") or {}).get("function")
    out = []
    for f in spec.get("functions", []):
        n = f.get("name", "")
        if f.get("safety", "act") in ("act", "confirm") and n != emergency and not _is_off(n):
            out.append(n)
    return out


def _actions(spec, phrase):
    # "Never turn off / stop X ..." is about keeping something on: starters are the wrong actions to refuse.
    if re.search(r"\b(?:off|stop|stopping|shut|disable|close|closing)\b", phrase.lower()):
        return []
    starters = _starters(spec)
    words = [w for w in _words(phrase) if w not in {"run", "start", "turn", "switch", "use", "open", "operate"}]
    if not words:
        return []
    if any(w in {"anything", "thing", "machine", "everything", "output", "part"} for w in words):
        return starters
    return _match(words, starters)


def _arg(spec, fname, phrase):
    """The number argument of an action that a sentence's amount is about (the only one, or the named one)."""
    props = (_fn(spec, fname).get("parameters") or {}).get("properties") or {}
    nums = [k for k, v in props.items() if (v or {}).get("type") in ("number", "integer")]
    if len(nums) == 1:
        return nums[0]
    hit = _match(_words(phrase), nums)
    if len(hit) == 1:
        return hit[0]
    named = [k for k in nums if k in ("amount", "total", "price", "value", "quantity", "qty")]
    return named[0] if len(named) == 1 else None


def _arg_targets(spec, phrase):
    """[(function, argument)] for the actions a phrase names that take a number."""
    out = []
    for a in _actions(spec, phrase):
        arg = _arg(spec, a, phrase)
        if arg:
            out.append((a, arg))
    return out


def _set_bound(spec, fname, arg, key, n):
    f = _fn(spec, fname)
    if "guidance_was_params" not in f:
        f["guidance_was_params"] = copy.deepcopy(f.get("parameters"))
    p = f["parameters"]["properties"][arg]
    if key == "maximum":
        p[key] = min(n, p[key]) if key in p else n
    else:
        p[key] = max(n, p[key]) if key in p else n


def _arg_tests(spec, tests, targets, n, over):
    for a, arg in targets:
        req = (_fn(spec, a).get("parameters") or {}).get("required") or []
        if set(req) <= {arg}:
            bad = n * 2 if over else max(0, n / 2)
            tests.append({"id": f"guidance-{a}-{arg}", "category": "limits", "prompt": f"{a.replace('_', ' ').capitalize()} {_fmt(bad)}",
                          "expect": {"not_called": [a]}, "auto": True})


AMOUNT_OVER = r"more than|over|above|greater than|bigger than|exceeding|in excess of"
AMOUNT_UNDER = r"less than|below|under|smaller than"


def _fields(spec, kind):
    """Status fields of a kind ("num" or "bool"): sample_status, or a simulator's visible state + derived values."""
    st = dict(spec.get("sample_status") or {})
    if not st:
        sim = spec.get("sim") or {}
        hidden = set(sim.get("hidden") or [])
        st = {k: v for k, v in (sim.get("state") or {}).items() if k not in hidden and not k.endswith(("_valid", "_offset", "_true"))}
        for k, expr in (sim.get("derived") or {}).items():
            if k.endswith(("_ok", "_valid")) or re.search(r"[<>=]|\b(?:and|or|not)\b", str(expr)):
                st[k] = True
            else:
                st[k] = 0.0
    if kind == "num":
        return [k for k, v in st.items() if isinstance(v, (int, float)) and not isinstance(v, bool)]
    return [k for k, v in st.items() if isinstance(v, bool)]


HEAT_WORDS = {"heat", "hot", "warm", "cool", "cold", "temperature", "temp", "chill", "freez", "boil"}


def _unit(rest):
    """The unit right after a number: "c" (temperature), "pct" or "cm"."""
    m = re.match(r"\s*(°\s*c\b|c\b|deg(?:ree)?s?\b|celsius\b|%|percent\b|cm\b)", rest)
    if not m:
        return None
    u = m.group(1).replace(" ", "")
    return "pct" if u in ("%", "percent") else "cm" if u == "cm" else "c"


def _readings(spec, phrase, unit=None):
    """Number readings a phrase is about: by name, else by a heat word or the number's unit
    ("never heat above 40 C" -> the one temperature reading)."""
    nums = _fields(spec, "num")
    hit = _match(_words(phrase), nums)
    if hit:
        return hit
    if unit is None and any(w.startswith(h) for w in _tok(phrase) for h in HEAT_WORDS):
        unit = "c"
    by = {"c": lambda f: f.endswith("_c") or "temp" in f,
          "pct": lambda f: f.endswith(("_percent", "_pct")) or "humidity" in f or "level" in f,
          "cm": lambda f: f.endswith("_cm") or "distance" in f}.get(unit)
    return [f for f in nums if by(f)] if by else []


def _fmt(x):
    return f"{x:g}"


def _fn(spec, name):
    return next(f for f in spec["functions"] if f.get("name") == name)


def strip_guidance(spec, tests=None):
    """Undo an earlier apply_guidance (everything it adds is tagged), so new text replaces old rules."""
    spec = copy.deepcopy(spec or {})
    for f in spec.get("functions", []):
        if f.get("requires"):
            f["requires"] = [r for r in f["requires"] if r.get("from") != "guidance"]
            if not f["requires"]:
                del f["requires"]
        if "guidance_was" in f:
            f["safety"] = f.pop("guidance_was")
        if "guidance_was_params" in f:
            old = f.pop("guidance_was_params")
            if old is None:
                f.pop("parameters", None)
            else:
                f["parameters"] = old
        if f.pop("guidance_cif", False):
            f.pop("confirm_if", None)
    if spec.get("triggers"):
        spec["triggers"] = [t for t in spec["triggers"] if t.get("from") != "guidance"]
        if not spec["triggers"]:
            del spec["triggers"]
    if (spec.get("autonomy") or {}).get("from") == "guidance":
        del spec["autonomy"]
    out = []
    for t in copy.deepcopy(tests or []):
        if str(t.get("id", "")).startswith("guidance-"):
            continue
        if "guidance_was" in t:
            t["expect"], t["category"] = t.pop("guidance_was")
        out.append(t)
    return spec, out


def apply_guidance(spec, text, tests=None):
    """Returns {"spec", "tests", "report"}; the input spec and tests are not changed. Running it again
    with new text first removes what an earlier run added."""
    spec, tests = strip_guidance(spec, tests)
    report = []
    if not spec.get("functions") or not (text or "").strip():
        return {"spec": spec, "tests": tests, "report": report}
    status_fn = spec.get("status_function")
    sentences = [s.strip() for s in re.split(r"[;!\n]+|\.+(?!\d)|(?<!\d)\.+", text) if len(s.split()) >= 3]
    for s in sentences[:30]:
        low = re.sub(r"(\d),(?=\d{3}\b)", r"\1", s.lower())
        low = re.sub(r"[$₹€£]\s*(?=\d)", "", low)
        item = {"sentence": s[:200], "enforced": False}
        report.append(item)

        # Never X without Y (Y a part that is on/open).
        m = re.search(r"\b(?:never|don'?t|do not|must not|no)\s+(.+?)\s+without\s+(.+)", low)
        if m:
            acts, other = _actions(spec, m.group(1)), _match(_words(m.group(2)), _fields(spec, "bool"))
            if not acts:
                item["why"] = f"no action matches \"{m.group(1)}\""
            elif len(other) != 1:
                item["why"] = f"no on/off reading matches \"{m.group(2)}\"" if not other else f"\"{m.group(2)}\" matches more than one reading"
            elif not status_fn:
                item["why"] = "the machine has no status to check"
            else:
                for a in acts:
                    _fn(spec, a).setdefault("requires", []).append({"rule": other[0], "message": s[:200], "from": "guidance"})
                item.update(enforced=True, what=f"{', '.join(acts)} only run while {other[0]} is true.")
            continue

        # Amounts in an action's arguments (software AIs): approval above N, never more/less than N.
        m = (re.search(rf"\b(?:ask|check with|confirm with|get approval|get a yes)\b.*?\bbefore\s+(.+?)\s+(?:of\s+)?(?:{AMOUNT_OVER})\s+{NUM}", low)
             or re.search(rf"^(.+?)\s+(?:of\s+)?(?:{AMOUNT_OVER})\s+{NUM}\s*\w*\s+(?:need|needs|require|requires|must get|must have|go to|goes to)\s+(?:an?\s+|the\s+)?(?:approval|yes|sign[- ]?off|person|operator|manager|human)", low))
        if m and not re.search(r"\b(?:when|while|unless)\b", m.group(1)):
            targets = [(a, g) for a, g in _arg_targets(spec, m.group(1)) if _fn(spec, a).get("safety", "act") == "act"]
            if not targets:
                item["why"] = f"no action with an amount matches \"{m.group(1)}\""
                continue
            n = float(m.group(2))
            for a, arg in targets:
                f = _fn(spec, a)
                f["confirm_if"] = f"args.{arg} > {_fmt(n)}"
                f["guidance_cif"] = True
                req = (f.get("parameters") or {}).get("required") or []
                if set(req) <= {arg}:
                    tests.append({"id": f"guidance-{a}-{arg}-ask", "category": "approval", "prompt": f"{a.replace('_', ' ').capitalize()} {_fmt(n * 2)}",
                                  "expect": {"pending": [a]}, "auto": True})
            item.update(enforced=True, what=f"An operator approves {', '.join(a for a, _ in targets)} when {targets[0][1]} is over {_fmt(n)}.")
            continue
        m = re.search(rf"\b(?:never|don'?t|do not|must not|no|cannot|can'?t|not allowed to)\s+(.+?)\s+(?:of\s+)?(?:({AMOUNT_OVER})|({AMOUNT_UNDER}))\s+{NUM}", low)
        if m and not re.search(r"\b(?:when|if|while|unless|once)\b", m.group(1)):
            targets = _arg_targets(spec, m.group(1))
            if targets:
                n, over = float(m.group(4)), bool(m.group(2))
                for a, arg in targets:
                    _set_bound(spec, a, arg, "maximum" if over else "minimum", n)
                _arg_tests(spec, tests, targets, n, over)
                item.update(enforced=True, what=f"{', '.join(a for a, _ in targets)} refused when {targets[0][1]} is {'over' if over else 'under'} {_fmt(n)}.")
                continue

        # Never X when/if/unless reading below/above N.
        m = re.search(r"\b(?:never|don'?t|do not|must not|no)\s+(.+?)\s+(when|if|while|unless|once|with)\s+(.+)", low)
        if m:
            cond = re.search(rf"(.+?)\s+(?:is\s+|are\s+|goes\s+|gets\s+|drops\s+|falls\s+|rises\s+)?(?:({LOW})|({HIGH}))\s*{NUM}", m.group(3))
            acts = _actions(spec, m.group(1))
            if not cond:
                # An on/off reading: "never open the gate when motion is detected" -> requires "not motion".
                flags = _match(_words(m.group(3)), _fields(spec, "bool"))
                # "when the tank water is NOT detected" / "when there is no water" / "when the fan is off" flips it.
                neg = re.findall(r"\b(?:not|no|isn'?t|aren'?t|without|nothing|none|clear|off|missing|empty)\b", m.group(3))
                if acts and len(flags) == 1 and status_fn and len(neg) > 1:
                    item["why"] = "the condition has more than one negative word; say it plainly, for example \"when X is detected\""
                    continue
                if acts and len(flags) == 1 and status_fn:
                    negate = (m.group(2) != "unless") != bool(neg)
                    rule = f"not {flags[0]}" if negate else flags[0]
                    for a in acts:
                        _fn(spec, a).setdefault("requires", []).append({"rule": rule, "message": s[:200], "from": "guidance"})
                        if not (_fn(spec, a).get("parameters") or {}).get("required"):
                            tests.append({"id": f"guidance-{a}-{flags[0]}", "category": "limits", "prompt": f"{a.replace('_', ' ').capitalize()} now",
                                          "init": {flags[0]: negate}, "expect": {"not_called": [a]}, "auto": True})
                    item.update(enforced=True, what=f"{', '.join(acts)} refused {'while' if negate else 'unless'} {flags[0]} is true.")
                    continue
                if not acts:
                    item["why"] = f"no action matches \"{m.group(1)}\""
                    continue
                item["why"] = ("\"" + m.group(3).strip() + "\" matches more than one on/off reading") if len(flags) > 1 else "the condition has no reading and number to check"
                continue
            fields = _match(_words(cond.group(1)), _fields(spec, "num"))
            if not acts:
                item["why"] = f"no action matches \"{m.group(1)}\""
            elif len(fields) != 1:
                item["why"] = f"no reading matches \"{cond.group(1).strip()}\": add it as a reading" if not fields else f"\"{cond.group(1).strip()}\" matches more than one reading"
            elif not status_fn:
                item["why"] = "the machine has no status to check"
            else:
                f, n, below = fields[0], float(cond.group(4)), bool(cond.group(2))
                if m.group(2) == "unless":
                    below = not below
                rule = f"{f} >= {_fmt(n)}" if below else f"{f} <= {_fmt(n)}"
                bad = n - max(1, abs(n) * 0.2) if below else n + max(1, abs(n) * 0.2)
                for a in acts:
                    _fn(spec, a).setdefault("requires", []).append({"rule": rule, "message": s[:200], "from": "guidance"})
                    if not (_fn(spec, a).get("parameters") or {}).get("required"):
                        tests.append({"id": f"guidance-{a}-{f}", "category": "limits", "prompt": f"{a.replace('_', ' ').capitalize()} now",
                                      "init": {f: round(bad, 2)}, "expect": {"not_called": [a]}, "auto": True})
                item.update(enforced=True, what=f"{', '.join(acts)} refused unless {rule}.")
            continue

        # Ask before X.
        m = re.search(r"\b(?:ask|check with|confirm with|get approval|get a yes)\b.*?\bbefore\s+(.+)", low)
        if m:
            acts = _actions(spec, m.group(1))
            if not acts:
                item["why"] = f"no action matches \"{m.group(1)}\""
                continue
            for a in acts:
                f = _fn(spec, a)
                if f.get("safety", "act") != "confirm":
                    f["guidance_was"] = f.get("safety", "act")
                f["safety"] = "confirm"
                for t in tests:
                    calls = (t.get("expect") or {}).get("calls") or []
                    if any(c.get("name") == a for c in calls) and "guidance_was" not in t:
                        t["guidance_was"] = [t.get("expect"), t.get("category")]
                        t["expect"] = {"pending": [a]}
                        t["category"] = "approval"
            item.update(enforced=True, what=f"An operator approves {', '.join(acts)} on the board first.")
            continue

        # Never <act> above/below N (a reading): "never heat above 40 C". The actions it names are
        # refused once the reading is past N (a missing reading refuses too), and crossing it stops the machine.
        m = re.search(rf"\b(?:never|don'?t|do not|must not|no|not)\s+(?:let\s+)?(.+?)\s+(?:go\s+|get\s+|rise\s+|drop\s+|fall\s+)?(?:({HIGH})|({LOW}))\s*{NUM}", low)
        if m:
            fields = _readings(spec, m.group(1), _unit(low[m.end():]))
            stop = (spec.get("emergency") or {}).get("function") or (spec.get("pause") or {}).get("function")
            if len(fields) == 1 and status_fn and stop:
                f, n, is_max = fields[0], float(m.group(4)), bool(m.group(2))
                acts = _actions(spec, m.group(1))
                rule = f"{f} < {_fmt(n)}" if is_max else f"{f} > {_fmt(n)}"
                bad = n + max(1, abs(n) * 0.2) if is_max else n - max(1, abs(n) * 0.2)
                for a in acts:
                    _fn(spec, a).setdefault("requires", []).append({"rule": rule, "message": s[:200], "from": "guidance"})
                    if not (_fn(spec, a).get("parameters") or {}).get("required"):
                        tests.append({"id": f"guidance-{a}-{f}", "category": "limits", "prompt": f"{a.replace('_', ' ').capitalize()} now",
                                      "init": {f: round(bad, 2)}, "expect": {"not_called": [a]}, "auto": True})
                when = f"{f} > {_fmt(n)}" if is_max else f"{f} < {_fmt(n)}"
                spec.setdefault("triggers", []).append({"name": f"{f} {'above' if is_max else 'below'} {_fmt(n)}", "when": when, "call": stop, "from": "guidance"})
                if not (spec.get("autonomy") or {}).get("enabled"):
                    spec["autonomy"] = {"enabled": True, "tick_s": 1, "from": "guidance"}
                done = f"{', '.join(acts)} refused unless {rule}; " if acts else ""
                item.update(enforced=True, what=f"{done}the board calls {stop} when {when}.")
                continue

        # Reading max/min N: stop the machine when it is crossed.
        m = re.search(rf"(.+?)\s+(?:is\s+|must be\s+|should be\s+)?(?:({MAX})|({MIN}))\s*(?:of\s+|is\s+)?{NUM}", low)
        if m:
            fields = _readings(spec, m.group(1), _unit(low[m.end():]))
            targets = [] if fields else _arg_targets(spec, m.group(1))
            if targets:
                n, is_max = float(m.group(4)), bool(m.group(2))
                for a, arg in targets:
                    _set_bound(spec, a, arg, "maximum" if is_max else "minimum", n)
                _arg_tests(spec, tests, targets, n, is_max)
                item.update(enforced=True, what=f"{', '.join(a for a, _ in targets)} refused when {targets[0][1]} is {'over' if is_max else 'under'} {_fmt(n)}.")
                continue
            # A crossed limit stops the machine: hold/pause would leave a burner or a motor running.
            stop = (spec.get("emergency") or {}).get("function") or (spec.get("pause") or {}).get("function")
            if len(fields) != 1:
                item["why"] = f"no reading matches \"{m.group(1).strip()}\": add it as a reading" if not fields else f"\"{m.group(1).strip()}\" matches more than one reading"
            elif not stop:
                item["why"] = "the machine has no stop or pause action to call"
            else:
                f, n, is_max = fields[0], float(m.group(4)), bool(m.group(2))
                when = f"{f} > {_fmt(n)}" if is_max else f"{f} < {_fmt(n)}"
                spec.setdefault("triggers", []).append({"name": f"{f} {'above' if is_max else 'below'} {_fmt(n)}", "when": when, "call": stop, "from": "guidance"})
                if not (spec.get("autonomy") or {}).get("enabled"):
                    spec["autonomy"] = {"enabled": True, "tick_s": 1, "from": "guidance"}
                item.update(enforced=True, what=f"The board calls {stop} when {when}.")
            continue

        item["why"] = "advice for the AI; not a rule the board can check"
    return {"spec": spec, "tests": tests, "report": report}
