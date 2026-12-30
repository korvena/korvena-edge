"""Find what a machine exposes and draft a device.json from it.

  korvena_edge discover modbus --host 192.168.1.50 [--units 1] [--watch 30]
  korvena_edge discover modbus-rtu --port /dev/ttyUSB0 [--baud auto] [--units 1-10]
  korvena_edge discover can --interface can0 [--watch 10]
  korvena_edge discover mqtt --host 192.168.1.20 [--watch 15]
  korvena_edge discover ros2 --url ws://192.168.1.30:9090

Discovery only reads: it never writes a register, sends a CAN frame or publishes a command. It reports
every value it found and how it behaved while it watched ("--watch": use the machine by hand meanwhile,
and the report shows which values moved). The draft device.json reads all of them in get_status with
plain names (hr_100, id181_b2, ...). Rename them, add the machine's commands and limits (from its manual,
or "korvena_edge discover" output for MQTT and ROS, which can see command topics), then run
`korvena_edge check`.
"""
import json
import re
import socket
import struct
import time

from .adapters import (_CAN_FRAME, CAN_EFF_FLAG, CAN_ERR_FLAG, CAN_RTR_FLAG, DeviceCallError, ModbusAdapter,
                       ModbusRtuAdapter, MqttAdapter, Ros2Adapter, _parse_value)

TABLES = {"coil": (1, "coil"), "discrete": (2, "di"), "holding": (3, "hr"), "input": (4, "ir")}
DRAFT_MODEL = "qwen3.5:2b"
NOTE = ("Draft made by korvena_edge discover on {when}. Every reading the machine exposed is in get_status under a "
        "plain name. Rename the ones you need, delete the rest, add the machine's commands with limits, then run "
        "korvena_edge check.")


# ---------------------------------------------------------------- how a value behaved

def behaviour(samples):
    """Sum up a list of (t, value) samples: constant, flag, counter or changing, with range and change times."""
    vals = [v for _, v in samples]
    out = {"last": vals[-1] if vals else None}
    nums = [v for v in vals if isinstance(v, (int, float)) and not isinstance(v, bool)]
    if not vals:
        return {"kind": "missing", **out}
    changes = [round(samples[i][0] - samples[0][0], 1) for i in range(1, len(vals)) if vals[i] != vals[i - 1]]
    if nums and len(nums) == len(vals):
        out.update(min=min(nums), max=max(nums))
    if not changes:
        out["kind"] = "constant"
    elif set(vals) <= {0, 1, True, False}:
        out["kind"] = "flag"
    elif nums and len(nums) == len(vals) and all(b >= a for a, b in zip(nums, nums[1:])) and len(set(nums)) >= 3:
        out["kind"] = "counter"
    else:
        out["kind"] = "changing"
    if changes:
        out["changed_at_s"] = changes[:10]
        out["changes"] = len(changes)
    return out


def _slug(text, limit=48):
    s = re.sub(r"[^a-z0-9]+", "_", str(text).lower()).strip("_")
    return (s or "value")[:limit]


def _draft(name, adapter, status_desc, report, functions=(), objective=None):
    spec = {
        "name": name,
        "model": DRAFT_MODEL,
        "objective": objective or NOTE.format(when=time.strftime("%Y-%m-%d %H:%M")),
        "status_function": "get_status",
        "adapter": adapter,
        "functions": [{"name": "get_status", "safety": "read", "description": status_desc[:400]}] + list(functions),
        "discovery": report,
    }
    return spec


def _sampler(read_all, watch_s, every_s, say):
    """Call read_all() now and every every_s for watch_s seconds. Returns {key: [(t, value)]}."""
    samples, t0 = {}, time.time()
    if watch_s:
        say(f"Watching for {watch_s:g} s. Use the machine by hand now (start it, change a setting) to see which values move.")
    while True:
        now = time.time()
        try:
            for k, v in read_all().items():
                samples.setdefault(k, []).append((now, v))
        except DeviceCallError as e:
            say(f"  a read failed: {e}")
        if now - t0 >= watch_s:
            return samples
        time.sleep(max(0.0, every_s - (time.time() - now)))


# ---------------------------------------------------------------- Modbus

def _units(text):
    out = []
    for part in str(text).split(","):
        a, _, b = part.partition("-")
        out += list(range(int(a), int(b or a) + 1))
    return [u for u in out if 0 <= u <= 247][:64]


def _mb_code(e):
    m = re.search(r"Modbus exception (\d+)", str(e))
    return int(m.group(1)) if m else None


def _read_block(ad, fc, start, n):
    body = ad._request(struct.pack(">BHH", fc, start, n))
    if fc in (1, 2):
        bits = body[2:2 + body[1]]
        if len(bits) * 8 < n:
            raise DeviceCallError("short bit reply")
        return [bool(bits[i // 8] >> (i % 8) & 1) for i in range(n)]
    regs = body[2:2 + 2 * n]
    if len(regs) < 2 * n:
        raise DeviceCallError("short register reply")
    return list(struct.unpack(f">{n}H", regs))


class _Budget:
    def __init__(self, n):
        self.left = n

    def spend(self):
        self.left -= 1
        if self.left < 0:
            raise DeviceCallError("request budget used up")


def _scan_range(ad, fc, start, n, budget):
    """Valid addresses in [start, start+n), splitting blocks the device refuses (exception 2/3)."""
    budget.spend()
    try:
        return dict(zip(range(start, start + n), _read_block(ad, fc, start, n)))
    except DeviceCallError as e:
        if _mb_code(e) in (2, 3) or "short" in str(e):
            if n == 1:
                return {}
            h = n // 2
            return {**_scan_range(ad, fc, start, h, budget), **_scan_range(ad, fc, start + h, n - h, budget)}
        raise


def _runs(addrs, limit):
    """Group sorted addresses into contiguous runs of at most limit."""
    runs, cur = [], []
    for a in sorted(addrs):
        if cur and (a != cur[-1] + 1 or len(cur) >= limit):
            runs.append(cur)
            cur = []
        cur.append(a)
    return runs + ([cur] if cur else [])


def scan_modbus(ad, units, first=0, count=200, tables=("coil", "discrete", "holding", "input"), budget=3000):
    """{unit: {table: {address: value}}} for every unit that answered."""
    found, b = {}, _Budget(budget)
    for unit in units:
        ad.unit = unit
        here, alive = {}, False
        for table in tables:
            fc, _ = TABLES[table]
            block = 100 if fc in (1, 2) else 50
            got = {}
            try:
                for s in range(first, first + count, block):
                    got.update(_scan_range(ad, fc, s, min(block, first + count - s), b))
                alive = True
            except DeviceCallError as e:
                code = _mb_code(e)
                if code is not None:
                    alive = True          # it answered: this table is just not there (exception 1) or busy
                elif "budget" in str(e):
                    break
                else:
                    if not alive:
                        break             # silent unit: do not try its other tables
                    continue
            except OSError:
                ad.close()                # a timed-out TCP request leaves the socket out of step
                if not alive:
                    break
                continue
            if got:
                here[table] = got
        if alive:
            found[unit] = here
    return found


def _modbus_reader(ad, unit, tables):
    plan = []
    for table, regs in tables.items():
        fc, _ = TABLES[table]
        for run in _runs(regs, 100 if fc in (1, 2) else 50):
            plan.append((table, fc, run))

    def read_all():
        ad.unit, out = unit, {}
        for table, fc, run in plan:
            for a, v in zip(run, _read_block(ad, fc, run[0], len(run))):
                out[(table, a)] = v
        return out
    return read_all


def _signed(vals):
    return any(v > 0x7FFF for v in vals) and all(v < 2000 or v > 0xFFFF - 2000 for v in vals)


def modbus_draft(ad, adapter_base, found, watch_s=0, every_s=1.0, say=print, name="Machine (discovered over Modbus)"):
    if not found:
        raise DeviceCallError(f"no Modbus unit answered at {ad.where}")
    unit = next(iter(found))
    tables = found[unit]
    samples = _sampler(_modbus_reader(ad, unit, tables), watch_s, every_s, say) if tables else {}
    read, report_vals = {}, {}
    for table, regs in tables.items():
        _, short = TABLES[table]
        for a in sorted(regs):
            key = f"{short}_{a}"
            s = samples.get((table, a)) or [(time.time(), regs[a])]
            vals = [v for _, v in s]
            r = {"table": table, "address": a}
            if table in ("holding", "input") and _signed(vals):
                r["signed"] = True
                s = [(t, v - 0x10000 if v > 0x7FFF else v) for t, v in s]
            read[key] = r
            report_vals[key] = {"table": table, "address": a, **behaviour(s)}
    moving = [k for k, v in report_vals.items() if v["kind"] not in ("constant", "missing")]
    report = {"protocol": "modbus", "where": ad.where, "units": {str(u): {t: len(v) for t, v in tb.items()} for u, tb in found.items()},
              "unit_used": unit, "watched_s": watch_s, "values": report_vals, "moving": moving}
    if len(found) > 1:
        report["note"] = f"Units {', '.join(map(str, found))} answered; this draft reads unit {unit}. Make one device per unit or add the others by hand."
    adapter = {**adapter_base, "unit": unit, "functions": {"get_status": {"read": read}}}
    desc = (f"Readings from unit {unit}: {len(read)} values"
            + (f", of which these moved while watched: {', '.join(moving[:20])}" if moving else "") + ".")
    return _draft(name, adapter, desc, report)


def find_rtu_settings(port, units, say=print, rs485=None):
    """Try the usual serial settings until a unit answers. Returns (baud, parity, unit) or None."""
    for baud in (9600, 19200, 38400, 115200, 4800, 57600):
        for parity in ("E", "N", "O"):
            for unit in units[:4]:
                ad = ModbusRtuAdapter(port, baud, parity, unit=unit, timeout_s=0.3, rs485=rs485)
                try:
                    ad._request(struct.pack(">BHH", 3, 0, 1))
                    return baud, parity, unit
                except DeviceCallError as e:
                    if _mb_code(e) is not None:
                        return baud, parity, unit
                except OSError:
                    pass
                finally:
                    ad.close()
        say(f"  nothing at {baud} baud")
    return None


# ---------------------------------------------------------------- CAN

def listen_can(sock, watch_s):
    """{id: [(t, bytes)]} for every data frame seen in watch_s seconds."""
    seen, t_end = {}, time.time() + watch_s
    sock.settimeout(0.2)
    while time.time() < t_end:
        try:
            raw = sock.recv(_CAN_FRAME.size)
        except socket.timeout:
            continue
        if len(raw) < _CAN_FRAME.size:
            continue
        cid, dlc, data = _CAN_FRAME.unpack(raw)
        if cid & (CAN_ERR_FLAG | CAN_RTR_FLAG):
            continue
        seen.setdefault(cid & 0x1FFFFFFF if cid & CAN_EFF_FLAG else cid & 0x7FF, []).append((time.time(), data[:min(dlc, 8)]))
    return seen


def can_draft(interface, seen, watch_s, name="Machine (discovered on CAN bus)"):
    if not seen:
        raise DeviceCallError(f"no CAN frames on {interface} in {watch_s:g} s (is the interface up, and the bitrate right?)")
    status, report, rare = {}, {}, []
    for cid in sorted(seen):
        frames = seen[cid]
        rate = round(len(frames) / max(watch_s, 0.001), 2)
        dlc = max(len(d) for _, d in frames)
        entry = {"frames": len(frames), "per_s": rate, "bytes": dlc}
        if len(frames) < 3:
            rare.append(hex(cid))
            entry["note"] = "seen rarely: may be a command or an event, not a status"
            report[hex(cid)] = entry
            continue
        cols = [[(t, d[i]) for t, d in frames if len(d) > i] for i in range(dlc)]
        changes = [sum(1 for a, b in zip(c, c[1:]) if a[1] != b[1]) for c in cols]
        fields, i = {}, 0
        while i < dlc:
            if changes[i] and i + 1 < dlc and changes[i + 1] and changes[i] >= changes[i + 1]:
                # low byte changes at least as often as the next one: a 16-bit little-endian value
                vals = [(t, d[i] | d[i + 1] << 8) for t, d in frames if len(d) > i + 1]
                fields[f"id{cid:x}_b{i}"] = ({"byte": i, "bytes": 2}, behaviour(vals))
                i += 2
                continue
            if changes[i]:
                fields[f"id{cid:x}_b{i}"] = ({"byte": i}, behaviour(cols[i]))
            i += 1
        entry["fields"] = {k: {**f, **b} for k, (f, b) in fields.items()}
        entry["constant_bytes"] = [i for i in range(dlc) if not changes[i]]
        report[hex(cid)] = entry
        if fields:
            status[hex(cid)] = {k: f for k, (f, _) in fields.items()}
    stale = max(1, round(5 / max(min((report[k]["per_s"] for k in status), default=1), 0.01), 1)) if status else None
    adapter = {"type": "can", "interface": interface, "status": status, **({"stale_s": stale} if stale else {})}
    desc = (f"Values from {len(status)} CAN message(s) that change: "
            + ", ".join(f"{k} ({len(v)} field(s))" for k, v in status.items())[:300] + ".") if status else \
        "No changing CAN values were seen; add status fields by hand."
    rep = {"protocol": "can", "interface": interface, "watched_s": watch_s, "ids": report, "rare_ids": rare}
    return _draft(name, adapter, desc, rep)


# ---------------------------------------------------------------- MQTT

def _flat(payload):
    """A parsed payload as {key: value}: one value, or the top-level numbers and flags of a JSON object."""
    v = _parse_value(payload)
    if isinstance(v, dict):
        return {k: x for k, x in v.items() if isinstance(x, (int, float, bool)) or isinstance(x, str) and len(x) < 40}
    if isinstance(v, (int, float, bool)) or isinstance(v, str) and len(v) < 60:
        return {None: v}
    return {}


def _ha_functions(configs):
    """Commands from Home Assistant discovery messages (Tasmota, Zigbee2MQTT, ESPHome publish them)."""
    funcs, maps, seen = [], {}, set()
    for topic, cfg in configs.items():
        parts = topic.split("/")
        comp = parts[1] if len(parts) > 2 else ""
        cmd = cfg.get("command_topic") or cfg.get("cmd_t")
        if not cmd or comp not in ("switch", "light", "fan", "valve", "lock", "button", "number"):
            continue
        base = _slug(cfg.get("name") or cfg.get("unique_id") or parts[-2], 32)
        state = cfg.get("state_topic") or cfg.get("stat_t")
        if comp == "number":
            name = f"set_{base}"
            if name in seen:
                continue
            lo, hi = cfg.get("min", 0), cfg.get("max", 100)
            funcs.append({"name": name, "safety": "act", "description": f"Set {cfg.get('name') or base} ({lo} to {hi}).",
                          "parameters": {"type": "object", "required": ["value"],
                                         "properties": {"value": {"type": "number", "minimum": lo, "maximum": hi}}}})
            maps[name] = {"topic": cmd, "payload": "{value}"}
            seen.add(name)
            continue
        on = cfg.get("payload_on", cfg.get("pl_on", "ON" if comp != "button" else cfg.get("payload_press", "PRESS")))
        off = cfg.get("payload_off", cfg.get("pl_off", "OFF"))
        pairs = [(f"press_{base}", on, None)] if comp == "button" else [(f"{base}_on", on, True), (f"{base}_off", off, False)]
        for name, payload, want in pairs:
            if name in seen:
                continue
            m = {"topic": cmd, "payload": str(payload)}
            if state and want is not None:
                m["confirm"] = {"topic": state, "equals": cfg.get("state_on", on) if want else cfg.get("state_off", off),
                                "timeout_s": 5}
            funcs.append({"name": name, "safety": "act",
                          "description": f"{'Turn' if want is not None else 'Press'} {cfg.get('name') or base}"
                                         f"{' on' if want else ' off' if want is False else ''}."})
            maps[name] = m
            seen.add(name)
    return funcs, maps


def listen_mqtt(ad, watch_s, every_s=0.25):
    """Subscribe to everything and record each topic's payloads for watch_s seconds."""
    with ad.cond:
        if not ad.cond.wait_for(lambda: ad.connected, ad.timeout):
            raise DeviceCallError(f"could not reach the MQTT broker at {ad.where}: {ad.error or 'no answer'}")
    ad.extra.add("#")
    ad._subscribe(["#"])
    hist, t_end = {}, time.time() + max(watch_s, 1)
    while time.time() < t_end:
        with ad.cond:
            snap = dict(ad.values)
        for topic, (t, raw) in snap.items():
            h = hist.setdefault(topic, [])
            if not h or h[-1][0] != t:
                h.append((t, raw))
        time.sleep(every_s)
    return hist


def mqtt_draft(adapter_base, hist, watch_s, name="Machine (discovered over MQTT)"):
    if not hist:
        raise DeviceCallError("the broker sent no messages (nothing retained and nothing published while watching)")
    configs, fields, report, cmd_like = {}, {}, {}, []
    for topic in sorted(hist):
        if topic.startswith("$SYS"):
            continue
        msgs = hist[topic]
        if topic.startswith("homeassistant/") and topic.endswith("/config"):
            try:
                configs[topic] = json.loads(msgs[-1][1])
            except ValueError:
                pass
            continue
        if re.search(r"/(set|cmd|command|write)$", topic):
            cmd_like.append(topic)
        flats = [(t, _flat(raw)) for t, raw in msgs]
        keys = sorted({k for _, f in flats for k in f}, key=lambda k: (k is not None, k or ""))
        entry = {"messages": len(msgs), "last": msgs[-1][1][:120].decode("utf-8", "replace")}
        for k in keys:
            fname = _slug(topic if k is None else f"{topic.split('/')[-1]}_{k}")
            if fname in fields:
                fname = _slug(f"{topic}_{k}") if k else _slug(topic) + "_2"
            fields[fname] = {"topic": topic, **({"key": k} if k is not None else {})}
            entry.setdefault("fields", {})[fname] = behaviour([(t, f[k]) for t, f in flats if k in f])
        report[topic] = entry
    funcs, maps = _ha_functions(configs)
    adapter = {**adapter_base, "status": {"fields": fields}, **({"functions": maps} if maps else {})}
    moving = [f for e in report.values() for f, b in (e.get("fields") or {}).items() if b["kind"] not in ("constant", "missing")]
    desc = f"{len(fields)} values from {len(report)} topics" + (f"; moving: {', '.join(moving[:15])}" if moving else "") + "."
    rep = {"protocol": "mqtt", "where": adapter_base.get("host"), "watched_s": watch_s, "topics": report,
           "command_topics_seen": cmd_like, "home_assistant_devices": len(configs), "moving": moving}
    if funcs:
        rep["note"] = (f"{len(funcs)} command(s) came from Home Assistant discovery messages. Check each one and "
                       "add limits before you use them on a real machine.")
    return _draft(name, adapter, desc, rep, funcs)


# ---------------------------------------------------------------- ROS 2

ROS_FIELDS = {
    "sensor_msgs/msg/BatteryState": [("battery_pct", "percentage", 100), ("battery_v", "voltage", None)],
    "nav_msgs/msg/Odometry": [("x_m", "pose.pose.position.x", None), ("y_m", "pose.pose.position.y", None),
                              ("speed_m_s", "twist.twist.linear.x", None)],
    "sensor_msgs/msg/Temperature": [("temp_c", "temperature", None)],
    "sensor_msgs/msg/Range": [("range_m", "range", None)],
    "sensor_msgs/msg/RelativeHumidity": [("humidity_pct", "relative_humidity", 100)],
    "std_msgs/msg/Float32": [("", "data", None)], "std_msgs/msg/Float64": [("", "data", None)],
    "std_msgs/msg/Int32": [("", "data", None)], "std_msgs/msg/Bool": [("", "data", None)],
    "std_msgs/msg/String": [("", "data", None)],
}
ROS_SKIP = ("/rosout", "/parameter_events", "/rosapi", "/rosbridge", "/client_count", "/connected_clients", "/tf")


def _norm_type(t):
    t = str(t or "")
    return t if "/msg/" in t or "/srv/" in t or t.count("/") != 1 else t.replace("/", "/msg/")


def ros2_draft(url, timeout_s=5, name="Robot (discovered through rosbridge)"):
    probe = Ros2Adapter(url, functions={"topics": {"service": "/rosapi/topics"},
                                        "services": {"service": "/rosapi/services"},
                                        "stype": {"service": "/rosapi/service_type", "args": {"service": "{name}"}}},
                        timeout_s=timeout_s)
    try:
        tv = probe.call("topics", {})
        try:
            sv = probe.call("services", {})
        except DeviceCallError:
            sv = {}
        topics = list(zip(tv.get("topics") or [], tv.get("types") or []))
        status, funcs, maps, report = {}, [], {}, {"topics": {}, "services": {}}
        for topic, typ in topics:
            typ = _norm_type(typ)
            report["topics"][topic] = typ
            if topic.startswith(ROS_SKIP):
                continue
            if typ in ("geometry_msgs/msg/Twist", "geometry_msgs/msg/TwistStamped") and "cmd_vel" in topic:
                fn = "drive" if "drive" not in maps else _slug(f"drive_{topic}")
                stamped = typ.endswith("Stamped")
                msg = {"linear": {"x": "{speed}", "y": 0, "z": 0}, "angular": {"x": 0, "y": 0, "z": "{turn}"}}
                maps[fn] = {"topic": topic, "type": typ, "msg": {"twist": msg} if stamped else msg}
                funcs.append({"name": fn, "safety": "act",
                              "description": "Drive: speed in m/s (forward positive), turn in rad/s (left positive). "
                                             "Limits are cautious defaults; raise them only after testing.",
                              "parameters": {"type": "object", "required": ["speed", "turn"],
                                             "properties": {"speed": {"type": "number", "minimum": -0.2, "maximum": 0.2},
                                                            "turn": {"type": "number", "minimum": -0.5, "maximum": 0.5}}}})
                continue
            for key, path, scale in ROS_FIELDS.get(typ, []):
                fname = key or _slug(topic)
                if fname in status:
                    fname = _slug(f"{topic}_{key}")
                status[fname] = {"topic": topic, "type": typ, "path": path, **({"scale": scale} if scale else {})}
        for svc in (sv.get("services") or [])[:200]:
            if svc.startswith(ROS_SKIP) or re.search(r"/(get|set|list|describe)_parameters?(_types)?$|/get_type_description$", svc):
                continue
            try:
                typ = _norm_type((probe.call("stype", {"name": svc}) or {}).get("type"))
            except DeviceCallError:
                typ = ""
            report["services"][svc] = typ
            if typ in ("std_srvs/srv/Trigger", "std_srvs/srv/Empty"):
                fn = _slug(svc.strip("/").replace("/", "_"), 40)
                maps[fn] = {"service": svc, "type": typ}
                funcs.append({"name": fn, "safety": "confirm",
                              "description": f"Call the robot's {svc} service. Asks before it runs: check what it does."})
    finally:
        probe.close()
    adapter = {"type": "ros2", "url": url, "status": status, "functions": maps, "stale_s": 5}
    desc = (f"Robot state from {len({v['topic'] for v in status.values()})} topics: {', '.join(list(status)[:15])}."
            if status else "No known sensor topics were found; add status fields by hand.")
    report.update(protocol="ros2", url=url,
                  note="Commands found: " + (", ".join(maps) or "none") + ". Limits are cautious defaults; check each one.")
    return _draft(name, adapter, desc, report, funcs)


# ---------------------------------------------------------------- command line

def run(args, say=print):
    p = args.protocol
    if p == "modbus":
        port = int(args.port or 502)
        ad = ModbusAdapter(args.host, port, timeout_s=args.timeout)
        found = scan_modbus(ad, _units(args.units or "1"), args.first, args.count)
        spec = modbus_draft(ad, {"type": "modbus", "host": args.host, "port": port}, found, args.watch, say=say)
    elif p == "modbus-rtu":
        units = _units(args.units or "1-10")
        baud, parity = args.baud, args.parity
        if str(baud) == "auto":
            say(f"Looking for the serial settings on {args.port} ...")
            got = find_rtu_settings(args.port, units, say, args.rs485)
            if not got:
                raise DeviceCallError(f"no unit answered on {args.port} at any usual setting (check A/B wiring and termination)")
            baud, parity, first_unit = got
            say(f"Found a unit at {baud} baud, parity {parity}.")
            units = [first_unit] + [u for u in units if u != first_unit]
        ad = ModbusRtuAdapter(args.port, int(baud), parity, timeout_s=args.timeout, rs485=args.rs485)
        found = scan_modbus(ad, units, args.first, args.count)
        base = {"type": "modbus-rtu", "port": args.port, "baud": int(baud), "parity": parity,
                **({"rs485": args.rs485} if args.rs485 else {})}
        spec = modbus_draft(ad, base, found, args.watch, say=say)
    elif p == "can":
        if not hasattr(socket, "AF_CAN"):
            raise DeviceCallError("CAN discovery needs Linux SocketCAN (a Raspberry Pi with a CAN HAT or a USB CAN adapter)")
        s = socket.socket(socket.AF_CAN, socket.SOCK_RAW, socket.CAN_RAW)
        s.bind((args.interface,))
        watch = args.watch or 10
        say(f"Listening on {args.interface} for {watch:g} s ...")
        try:
            spec = can_draft(args.interface, listen_can(s, watch), watch)
        finally:
            s.close()
    elif p == "mqtt":
        port = int(args.port) if args.port else None
        base = {"type": "mqtt", "host": args.host, **({"port": port} if port else {}),
                **({"username": args.username} if args.username else {}),
                **({"password_env": args.password_env} if args.password_env else {}), **({"tls": True} if args.tls else {})}
        ad = MqttAdapter(args.host, port, username=args.username, password_env=args.password_env, tls=args.tls,
                         timeout_s=args.timeout)
        watch = args.watch or 15
        say(f"Listening to everything on {ad.where} for {watch:g} s ...")
        try:
            spec = mqtt_draft(base, listen_mqtt(ad, watch), watch)
        finally:
            ad.close()
    elif p == "ros2":
        spec = ros2_draft(args.url, args.timeout)
    elif p == "opcua":
        from . import opcua
        if getattr(args, "file", None):
            with open(args.file, encoding="utf-8") as f:
                spec = opcua.nodeset_spec(f.read(), args.url or "opc.tcp://MACHINE:4840")
        else:
            if not args.url:
                raise DeviceCallError("opcua needs --url opc.tcp://host:4840 or --file nodeset.xml")
            say(f"Browsing {args.url} (read-only) ...")
            c = opcua.Client(args.url, max(args.timeout, 5)).connect()
            try:
                spec = opcua.browse_spec(c)
            finally:
                c.close()
    else:
        raise DeviceCallError(f"unknown protocol {p}")
    if getattr(args, "aas", None):
        import json
        from .opcua import aas_notes
        with open(args.aas, encoding="utf-8") as f:
            got = aas_notes(json.load(f))
        if got["name"]:
            spec["name"] = got["name"]
        spec["notes"] = ((spec.get("notes") or []) + got["notes"])[:200]
    return spec


def summary(spec):
    """A few lines for the terminal."""
    r = spec.get("discovery") or {}
    lines = [f"Found: {spec['functions'][0]['description']}"]
    if len(spec["functions"]) > 1:
        lines.append("Commands drafted: " + ", ".join(f["name"] for f in spec["functions"][1:]))
    if r.get("note"):
        lines.append(r["note"])
    return "\n".join(lines)
