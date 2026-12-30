"""Read a Modbus register map out of a machine's manual (its text) and turn it into a device.json.

  korvena_edge manual manual.txt --host 192.168.1.50            (or --draft device.json from discover)

Finds lines such as
    40101   Motor speed        rpm   0.1   R/W   0 - 3000
    0x0010  Tank level         %     x0.1  RO
    Coil 5  Start pump                     R/W
under headings like "Holding registers". Modicon numbers (4xxxx holding, 3xxxx input, 1xxxx discrete,
0xxxx coil) are converted to zero-based addresses. Read-only values go into get_status with their names
and units; writable ones become commands with the manual's range as limits (no range: the command asks
before it runs). A discovery draft keeps its connection and gets the manual's names for its values.
Nothing here can be fully trusted: every register map line it used is listed so the owner can check it.
"""
import re

UNITS = {"°c": "°C", "degc": "°C", "℃": "°C", "°f": "°F", "rpm": "rpm", "%": "%", "bar": "bar", "mbar": "mbar",
         "psi": "psi", "kpa": "kPa", "mpa": "MPa", "pa": "Pa", "v": "V", "vac": "V", "vdc": "V", "mv": "mV", "a": "A",
         "ma": "mA", "kw": "kW", "w": "W", "kwh": "kWh", "hz": "Hz", "s": "s", "sec": "s", "ms": "ms", "min": "min",
         "h": "h", "hours": "h", "l/min": "l/min", "lpm": "l/min", "m3/h": "m³/h", "m³/h": "m³/h", "l": "l", "mm": "mm",
         "m": "m", "kg": "kg", "g": "g", "nm": "Nm", "ppm": "ppm", "lux": "lux", "%rh": "%RH"}
TABLE_WORDS = [
    (r"\b(holding\s+reg\w*|holding|hreg|hr|fc\s*0?3|function\s*0?3|4x)\b", "holding"),
    (r"\b(input\s+reg\w*|ireg|ir|fc\s*0?4|function\s*0?4|3x)\b", "input"),
    (r"\b(discrete\s+input\w*|digital\s+input\w*|di|fc\s*0?2|1x)\b", "discrete"),
    (r"\b(coils?|fc\s*0?[15]|0x\b)", "coil"),
]
MODICON = re.compile(r"(?<![\w.])([0134])(\d{4}|\d{5})(?![\w.])")
HEXADDR = re.compile(r"(?<![\w.])(?:0x([0-9a-fA-F]{1,4})|([0-9A-F]{4})[hH])(?![\w.])")
DECADDR = re.compile(r"^\s*(?:(?:reg(?:ister)?|addr(?:ess)?|coil|no\.?)\s*)?(\d{1,5})(?![\w.])", re.I)
ACCESS = re.compile(r"(?<![\w/])(r\s*/\s*w|rw|read\s*/\s*write|read[- ]write|wo|w|write(?:\s+only)?|ro|r|read(?:[- ]only)?)(?![\w/])", re.I)
RANGE = re.compile(r"(-?\d+(?:\.\d+)?)\s*(?:-|–|to|~|\.\.)\s*(-?\d+(?:\.\d+)?)(?!\s*[0-9])", re.I)
SCALE = re.compile(r"(?:[x×*]\s*(\d*\.\d+|\d+)|/\s*(10|100|1000)\b|(?:scale|resolution|factor|multiplier)\s*[:=]?\s*(\d*\.?\d+))", re.I)
TYPE32 = re.compile(r"\b(u?int32|u?dint|32[- ]?bit|long)\b", re.I)
FLOAT = re.compile(r"\b(float|real|float32|ieee\s*754)\b", re.I)
RISKY = re.compile(r"emergency|e-?stop|reset|clear|factory|erase|calibrat|password|unlock|bypass|override|default", re.I)
SIGNED = re.compile(r"\b(int16|s16|signed|sint)\b", re.I)


def _slug(text, limit=40):
    s = re.sub(r"[^a-z0-9]+", "_", str(text).lower()).strip("_")
    return s[:limit].strip("_")


def _table_in(text):
    low = text.lower()
    for pat, table in TABLE_WORDS:
        if re.search(pat, low):
            return table
    return None


def _unit(tokens):
    for t in tokens:
        u = UNITS.get(t.lower().strip("[](),;"))
        if u and (len(t) > 1 or t in ("%", "V", "A", "s", "h", "m", "l")):
            return u
    return None


def parse_line(line, section=None):
    """One register from one line of a manual, or None."""
    raw = line.strip()
    if len(raw) < 4 or len(raw) > 240:
        return None
    work, table, addr = raw, None, None
    m = MODICON.search(work)
    first = m and re.fullmatch(r"\s*(?:(?:reg(?:ister)?|addr(?:ess)?|no\.?|#|\d{1,3}[.)])\s*)?", work[:m.start()], re.I)
    leads = m and (first or section or _table_in(raw))           # register maps put the address first
    if leads and (len(m.group(2)) == 4 or int(m.group(2)) <= 65535):
        lead, num = m.group(1), int(m.group(2))
        if (lead != "0" or re.search(r"coil", raw, re.I)) and num >= 1:
            table = {"4": "holding", "3": "input", "1": "discrete", "0": "coil"}[lead]
            addr = num - 1
            work = work[:m.start()] + " " + work[m.end():]
    if addr is None:
        h = HEXADDR.search(work)
        hint = _table_in(raw) or section
        if h and hint:
            addr, table = int(h.group(1) or h.group(2), 16), hint
            work = work[:h.start()] + " " + work[h.end():]
    if addr is None:
        d = DECADDR.match(work)
        hint = _table_in(raw) or section
        if d and hint and int(d.group(1)) <= 65535:
            addr, table = int(d.group(1)), hint
            work = work[d.end():]
    if addr is None:
        return None
    # what the register is called: the first run of words that is not a column value
    clean = re.sub(r"[x×*]\s*\d*\.?\d+|/\s*(10|100|1000)\b", " ", work, flags=re.I)
    clean = re.sub(r"\b(holding|input|discrete|coils?|registers?|hr|ir|fc\s*0?\d)\b", " ", clean, flags=re.I)
    words = re.findall(r"[A-Za-z][A-Za-z0-9'/()-]*(?:\s+[A-Za-z][A-Za-z0-9'/()-]*)*", clean)
    name = None
    for w in words:
        w2 = ACCESS.sub(" ", w)
        w2 = re.sub(r"\b(u?int(16|32)|float\d*|real|word|bool|bit|uint|dint|signed|unsigned|read|write|only)\b", " ", w2, flags=re.I)
        w2 = " ".join(x for x in w2.split() if not UNITS.get(x.lower()) or len(x) > 4)
        if len(re.sub(r"[^A-Za-z]", "", w2)) >= 3:
            name = w2.strip(" -/")
            break
    if not name:
        return None
    reg = {"table": table, "address": addr, "name": name[:60], "line": raw[:160]}
    tokens = re.findall(r"[^\s|;,]+", work)
    unit = _unit(tokens)
    if unit:
        reg["unit"] = unit
    acc = None
    for a in ACCESS.finditer(work):
        tok = re.sub(r"\s", "", a.group(1).lower())
        acc = "rw" if tok in ("r/w", "rw", "read/write", "read-write", "readwrite") else "w" if tok.startswith("w") else "r"
    if acc:
        reg["access"] = acc
    sc = SCALE.search(work)
    if sc:
        if sc.group(2):
            reg["scale"] = 1 / int(sc.group(2))
        else:
            v = float(sc.group(1) or sc.group(3))
            if 0 < v < 1 or v in (10, 100, 1000):
                reg["scale"] = v
    if "scale" not in reg and unit:
        um = re.search(r"(\d*\.\d+)\s*" + re.escape(unit), work)       # "0.1 °C" = one count is 0.1 degree
        if um and 0 < float(um.group(1)) < 1:
            reg["scale"] = float(um.group(1))
    rg = RANGE.search(re.sub(r"\b\d*\.\d+\s*" + re.escape(unit or "@@"), " ", work) if unit else work)
    rest = work
    if rg:
        lo, hi = float(rg.group(1)), float(rg.group(2))
        if lo < hi:
            reg["min"], reg["max"] = lo, hi
            rest = work[:rg.start()] + " " + work[rg.end():]
    if "scale" not in reg:
        bare = [float(t) for t in re.findall(r"(?<![\w.\-])(\d*\.\d+)(?![\w.])", rest)]
        if len(bare) == 1 and 0 < bare[0] < 1:                          # a scale column: 0.1, 0.01
            reg["scale"] = bare[0]
    if FLOAT.search(raw):
        reg["float"] = True
    elif TYPE32.search(raw):
        reg["words"] = 2
    if SIGNED.search(raw) or (reg.get("min", 0) < 0):
        reg["signed"] = True
    if table in ("input", "discrete"):
        reg["access"] = "r"
    return reg


def parse_manual(text):
    """All registers found in a manual's text, first mention of each address wins."""
    found, section = {}, None
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if (len(s) < 60 and not re.search(r"\d{3,}|0x", s) and re.search(r"regist|coil|input|function code", s, re.I)
                and not parse_line(s)):                 # "Coil 1  Homed  RO" is a register, not a heading
            section = _table_in(s) or section       # a heading such as "Holding registers (FC 03)"
            continue
        reg = parse_line(s, section)
        if reg:
            found.setdefault((reg["table"], reg["address"]), reg)
    return list(found.values())


def _field_name(reg, used):
    base = _slug(reg["name"]) or f"{reg['table']}_{reg['address']}"
    if reg.get("unit") and not base.endswith(_slug(reg["unit"])):
        base = f"{base}_{_slug(reg['unit'].replace('°', 'deg ').replace('%', 'pct'))}".strip("_")
    name, n = base[:48], 2
    while name in used:
        name, n = f"{base[:44]}_{n}", n + 1
    used.add(name)
    return name


def _fn_name(reg, used):
    base = _slug(reg["name"], 36)
    for verb in ("set_", ""):
        if base.startswith(("set_", "start", "stop", "reset", "enable", "run")):
            verb = ""
        name = f"{verb}{base}"
        if name not in used:
            used.add(name)
            return name
    name = f"set_{base}_{reg['address']}"
    used.add(name)
    return name


def spec_from_manual(regs, adapter, draft=None, name=None):
    """A device.json from parsed registers. adapter: {"type": "modbus", "host": ...} or a draft's adapter."""
    if not regs:
        raise ValueError("no Modbus registers found in this text: is it the manual's register map (communication) section?")
    read, maps, functions, used_f, used_n, report, units = {}, {}, [], set(), {"get_status"}, [], {}
    discovered = ((draft or {}).get("discovery") or {}).get("values") or {}
    for reg in sorted(regs, key=lambda r: (r["table"], r["address"])):
        item = {"table": reg["table"], "address": reg["address"], "name": reg["name"], "line": reg["line"]}
        if reg.get("float"):
            item["skipped"] = "32-bit float values are not supported yet"
            report.append(item)
            continue
        field = _field_name(reg, used_f)
        r = {"table": reg["table"], "address": reg["address"]}
        for k in ("scale", "signed", "words"):
            if k in reg:
                r[k] = reg[k]
        read[field] = r
        item["field"] = field
        if reg.get("unit"):
            units[field] = reg["unit"]
        writable = reg.get("access") in ("rw", "w") and reg["table"] in ("holding", "coil")
        if writable:
            fn = _fn_name(reg, used_n)
            label = reg["name"] + (f" ({reg['unit']})" if reg.get("unit") else "")
            if reg["table"] == "coil":
                maps[fn] = {"write": "coil", "address": reg["address"], "value": "on"}
                functions.append({"name": fn, "safety": "confirm" if RISKY.search(reg["name"]) else "act",
                                  "description": f"Switch {label} on or off.",
                                  "parameters": {"type": "object", "required": ["on"], "properties": {"on": {"type": "boolean"}}}})
            else:
                p = {"type": "number"}
                if "min" in reg:
                    p.update(minimum=reg["min"], maximum=reg["max"])
                w = {"write": "holding", "address": reg["address"], "value": "value"}
                for k in ("scale", "words"):
                    if k in reg:
                        w[k] = reg[k]
                maps[fn] = w
                functions.append({"name": fn, "safety": "act" if "min" in reg and not RISKY.search(reg["name"]) else "confirm",
                                  "description": f"Set {label}" + (f", {reg['min']:g} to {reg['max']:g}." if "min" in reg
                                                                   else ". The manual gives no range, so this asks before it runs."),
                                  "parameters": {"type": "object", "required": ["value"], "properties": {"value": p}}})
            item["command"] = fn
        report.append(item)
    # keep values discovery saw moving that the manual does not name
    kept = []
    for key, v in discovered.items():
        if v.get("kind") in ("constant", "missing") or (v.get("table"), v.get("address")) in {(x["table"], x["address"]) for x in regs}:
            continue
        read[key] = {"table": v["table"], "address": v["address"]}
        kept.append(key)
    status_desc = "Readings: " + ", ".join(f"{f} ({units[f]})" if f in units else f for f in list(read)[:25]) + "."
    adapter = {**adapter, "functions": {"get_status": {"read": read}, **maps}}
    base = draft or {}
    spec = {
        "name": name or base.get("name") or "Machine (from its manual)",
        "model": base.get("model") or "qwen3.5:2b",
        "objective": base.get("objective") if base.get("objective") and "discover" not in base.get("objective", "") else
        "You operate this machine for its operator. Read get_status before acting, keep every value inside the limits "
        "in each function, and say so when a request is outside them.",
        "status_function": "get_status",
        "adapter": adapter,
        "functions": [{"name": "get_status", "safety": "read", "description": status_desc[:400]}] + functions,
        "manual_import": {"registers": len(regs), "commands": len(functions), "used": report,
                          **({"kept_from_discovery": kept} if kept else {}),
                          "note": "Check each line against the manual before using this on a real machine."},
    }
    return spec


def import_manual(text, adapter=None, draft=None, name=None):
    regs = parse_manual(text)
    if draft and not adapter:
        adapter = {k: v for k, v in (draft.get("adapter") or {}).items() if k != "functions"}
    if not adapter:
        adapter = {"type": "modbus", "host": "192.168.1.50", "port": 502, "unit": 1}
    return spec_from_manual(regs, adapter, draft, name)
