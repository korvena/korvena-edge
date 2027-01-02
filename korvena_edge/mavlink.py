"""A multirotor drone through MAVLink (ArduPilot ArduCopter flight controllers). Standard library only.

"adapter": {"type": "mavlink", "url": "tcp:127.0.0.1:5760", "timeout_s": 5, "stale_s": 3,
            "cruise_speed_ms": 8, "mission": {"x_m": 150, "y_m": 75, "radius_m": 3, "hover_s": 0}}
url: "tcp:HOST:PORT" (SITL, mavlink-router, a companion computer), "udp:0.0.0.0:14550" (listen),
"udpout:HOST:PORT", or "serial:/dev/ttyACM0:115200" (a flight controller on USB or a UART).

The flight controller keeps doing all the flying: stabilising, the position and speed loops, its own
failsafes and geofence. Korvena only sends it high-level commands, the way a ground station does:
  arm, disarm, takeoff {altitude_m}, set_altitude {altitude_m}, goto {x_m, y_m} (metres east and north
  of home), return_home, land, hold, emergency_stop (switch to LAND: stop moving sideways and descend
  straight down; never cut the motors in the air), reset_emergency_stop, and the status function.
Device function names map to these by name, or through "functions": {"fly_to": "goto", ...}.
"return_home": "rtl" uses the autopilot's own RTL mode (it climbs, flies home and lands by itself)
instead of flying back above home at the current altitude.

The pilot and the autopilot always win: when the flight mode was changed by someone else (the pilot's
transmitter, or a failsafe such as the autopilot landing on GPS or battery loss), commands that would
take control back (takeoff, goto, set_altitude, return_home, hold) are refused with the reason. Land and
emergency_stop are always sent, since they only make the drone safer.

Status (device functions' rules use these): armed, flying, moving, altitude_m (above home), x_m (east of
home), y_m (north of home), home_offset_m, battery_pct, gps_ok (3D fix, fresh), wind_ms, mode, ready
(the autopilot's pre-arm checks pass), estop, autopilot_message (its latest text, under 30 s old), and,
with "mission": mission_x, mission_y, at_mission, visited (reached the mission point, or hovered there hover_s).
No heartbeat for stale_s makes the status fail, so every rule fails closed when the link is lost.
Korvena sends a ground-station heartbeat every second, so the autopilot's own GCS failsafe
(FS_GCS_ENABLE) can take over if this program stops.
Tested against ArduPilot SITL (ArduCopter). PX4 speaks MAVLink too but uses other flight modes, so it is
refused until it is tested.
"""
import math
import os
import select
import socket
import struct
import threading
import time

from .adapters import DeviceCallError, _LineIO, _NoReset

# name: (id, crc_extra, struct format in wire order (with extensions), field names)
MSGS = {
    "HEARTBEAT": (0, 50, "<IBBBBB", ("custom_mode", "type", "autopilot", "base_mode", "system_status", "mavlink_version")),
    "SYS_STATUS": (1, 124, "<IIIHHhHHHHHHb", ("present", "enabled", "health", "load", "voltage_battery", "current_battery",
                                             "drop_rate_comm", "errors_comm", "e1", "e2", "e3", "e4", "battery_remaining")),
    "PARAM_VALUE": (22, 220, "<fHH16sB", ("param_value", "param_count", "param_index", "param_id", "param_type")),
    "PARAM_SET": (23, 168, "<fBB16sB", ("param_value", "target_system", "target_component", "param_id", "param_type")),
    "GPS_RAW_INT": (24, 24, "<QiiiHHHHBB", ("time_usec", "lat", "lon", "alt", "eph", "epv", "vel", "cog", "fix_type",
                                          "satellites_visible")),
    "LOCAL_POSITION_NED": (32, 185, "<Iffffff", ("time_boot_ms", "x", "y", "z", "vx", "vy", "vz")),
    "GLOBAL_POSITION_INT": (33, 104, "<IiiiihhhH", ("time_boot_ms", "lat", "lon", "alt", "relative_alt", "vx", "vy", "vz", "hdg")),
    "VFR_HUD": (74, 20, "<ffffhH", ("airspeed", "groundspeed", "alt", "climb", "heading", "throttle")),
    "COMMAND_LONG": (76, 152, "<fffffffHBBB", ("param1", "param2", "param3", "param4", "param5", "param6", "param7",
                                               "command", "target_system", "target_component", "confirmation")),
    "COMMAND_ACK": (77, 143, "<HB", ("command", "result")),
    "SET_POSITION_TARGET_LOCAL_NED": (84, 143, "<IfffffffffffHBBB", (
        "time_boot_ms", "x", "y", "z", "vx", "vy", "vz", "afx", "afy", "afz", "yaw", "yaw_rate", "type_mask",
        "target_system", "target_component", "coordinate_frame")),
    "BATTERY_STATUS": (147, 154, "<iih", ("current_consumed", "energy_consumed", "temperature")),
    "WIND": (168, 1, "<fff", ("direction", "speed", "speed_z")),
    "EXTENDED_SYS_STATE": (245, 130, "<BB", ("vtol_state", "landed_state")),
    "STATUSTEXT": (253, 83, "<B50s", ("severity", "text")),
}
BY_ID = {v[0]: (k,) + v[1:] for k, v in MSGS.items()}

# ArduCopter flight modes (custom_mode)
MODES = {0: "STABILIZE", 1: "ACRO", 2: "ALT_HOLD", 3: "AUTO", 4: "GUIDED", 5: "LOITER", 6: "RTL", 7: "CIRCLE", 9: "LAND",
         11: "DRIFT", 13: "SPORT", 14: "FLIP", 15: "AUTOTUNE", 16: "POSHOLD", 17: "BRAKE", 18: "THROW", 20: "GUIDED_NOGPS",
         21: "SMART_RTL", 25: "SYSTEMID"}
GUIDED, RTL, LAND = 4, 6, 9
MULTIROTORS = {2, 3, 4, 13, 14, 15}  # quad, coaxial, helicopter, hexa, octo, tri
ACK = {0: "accepted", 1: "temporarily rejected", 2: "denied", 3: "unsupported", 4: "failed", 5: "in progress", 6: "cancelled"}
CMD_SET_MODE, CMD_ARM, CMD_TAKEOFF, CMD_SPEED, CMD_INTERVAL = 176, 400, 22, 178, 511
PREARM_OK = 0x10000000
STREAMS = {"GLOBAL_POSITION_INT": 4, "LOCAL_POSITION_NED": 4, "SYS_STATUS": 2, "GPS_RAW_INT": 2, "VFR_HUD": 4,
           "EXTENDED_SYS_STATE": 2, "WIND": 1, "BATTERY_STATUS": 1}
ACTIONS = ("status", "arm", "disarm", "takeoff", "set_altitude", "goto", "return_home", "land", "hold",
           "emergency_stop", "reset_emergency_stop")


def x25(data, crc=0xFFFF):
    for b in data:
        t = (b ^ crc) & 0xFF
        t = (t ^ (t << 4)) & 0xFF
        crc = ((crc >> 8) ^ (t << 8) ^ (t << 3) ^ (t >> 4)) & 0xFFFF
    return crc


def encode(name, seq, sysid, compid, **values):
    """One MAVLink 2 frame (unsigned; trailing zero bytes of the payload dropped, as the spec says)."""
    mid, extra, fmt, fields = MSGS[name]
    payload = struct.pack(fmt, *[values.get(f, 0) for f in fields]).rstrip(b"\0") or b"\0"
    head = bytes([len(payload), 0, 0, seq & 0xFF, sysid, compid, mid & 0xFF, (mid >> 8) & 0xFF, mid >> 16])
    crc = x25(bytes([extra]), x25(head + payload))
    return b"\xfd" + head + payload + struct.pack("<H", crc)


class Parser:
    """MAVLink 1 and 2 frames out of a byte stream. Frames with a bad checksum are skipped."""
    def __init__(self):
        self.buf = b""

    def feed(self, data):
        self.buf += data
        out = []
        while True:
            i = min([p for p in (self.buf.find(b"\xfd"), self.buf.find(b"\xfe")) if p >= 0], default=-1)
            if i < 0:
                self.buf = b""
                return out
            b = self.buf = self.buf[i:]
            v2 = b[0] == 0xFD
            if len(b) < (10 if v2 else 6):
                return out
            n = b[1]
            if v2:
                size = 12 + n + (13 if b[2] & 1 else 0)
                sysid, compid, mid, start = b[5], b[6], b[7] | b[8] << 8 | b[9] << 16, 10
            else:
                size, sysid, compid, mid, start = 8 + n, b[3], b[4], b[5], 6
            if len(b) < size:
                return out
            known = BY_ID.get(mid)
            if known is None:  # a message this adapter does not read: skip the whole frame
                self.buf = b[size:]
                continue
            name, extra, fmt, fields = known
            crc = x25(bytes([extra]), x25(b[1:start + n]))
            if struct.unpack_from("<H", b, start + n)[0] != crc:
                self.buf = b[1:]
                continue
            payload = b[start:start + n].ljust(struct.calcsize(fmt), b"\0")
            vals = dict(zip(fields, struct.unpack_from(fmt, payload)))
            for k, v in vals.items():
                if isinstance(v, bytes):
                    vals[k] = v.split(b"\0", 1)[0].decode(errors="replace")
            out.append((name, sysid, compid, vals))
            self.buf = b[size:]


class _Link:
    """Bytes to and from the flight controller: TCP client, UDP (listen or send) or a serial port."""
    def __init__(self, url, timeout):
        kind, _, rest = str(url).partition(":")
        self.kind, self.timeout, self.peer = kind, timeout, None
        self.sock = self.io = None
        if kind == "tcp":
            host, _, port = rest.rpartition(":")
            self.sock = socket.create_connection((host, int(port)), timeout=timeout)
        elif kind in ("udp", "udpin", "udpout"):
            host, _, port = rest.rpartition(":")
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            if kind == "udpout":
                self.peer = (host, int(port))
            else:
                self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                self.sock.bind((host or "0.0.0.0", int(port)))
        elif kind == "serial":
            port, _, baud = rest.rpartition(":")
            if not baud.isdigit():
                port, baud = rest, "115200"
            self.io = _LineIO(port, int(baud), timeout)
            self.io.open()
        else:
            raise ValueError('mavlink url must start with tcp:, udp:, udpout: or serial: (e.g. "tcp:127.0.0.1:5760")')

    def recv(self, wait):
        src = self.sock if self.sock is not None else self.io.fd
        if not select.select([src], [], [], wait)[0]:
            return b""
        if self.kind == "tcp":
            data = self.sock.recv(4096)
            if not data:
                raise OSError("the flight controller closed the connection")
            return data
        if self.sock is not None:
            data, addr = self.sock.recvfrom(4096)
            if self.kind != "udpout":
                self.peer = addr  # answer whoever talks to us (SITL, mavlink-router)
            return data
        return os.read(self.io.fd, 4096)

    def send(self, data):
        if self.io is not None:
            self.io.write(data)
        elif self.kind == "tcp":
            self.sock.sendall(data)
        elif self.peer is not None:
            self.sock.sendto(data, self.peer)

    def close(self):
        try:
            if self.sock is not None:
                self.sock.close()
            if self.io is not None:
                self.io.close()
        except OSError:
            pass


class MavlinkAdapter(_NoReset):
    def __init__(self, url="tcp:127.0.0.1:5760", functions=None, status_function=None, timeout_s=5, stale_s=3,
                 mission=None, cruise_speed_ms=None, return_home="goto", arrive_m=1.5, sysid=255, compid=190):
        if not str(url).startswith(("tcp:", "udp:", "udpin:", "udpout:", "serial:")):
            raise ValueError('mavlink url must start with tcp:, udp:, udpout: or serial: (e.g. "tcp:127.0.0.1:5760")')
        self.url, self.where = url, url
        self.timeout, self.stale_s = float(timeout_s), float(stale_s)
        self.status_function = status_function
        self.functions = {n: n for n in ACTIONS}
        for k, v in (functions or {}).items():
            if v not in ACTIONS:
                raise ValueError(f"mavlink function {k} maps to {v!r}; use one of {', '.join(ACTIONS)}")
            self.functions[k] = v
        self.mission = dict(mission) if mission else None
        self.cruise = cruise_speed_ms
        self.rtl = return_home == "rtl"
        self.arrive_m = float(arrive_m)
        self.me = (int(sysid), int(compid))
        self.cond = threading.Condition()
        self.msgs, self.acks, self.params, self.texts = {}, {}, {}, []
        self.vehicle, self.link, self.error, self.seq = None, None, None, 0
        self.target, self.commanded_mode, self.estop = None, None, False
        self._hover_since, self.visited = None, False
        self._asked = 0.0
        self._stop = threading.Event()
        threading.Thread(target=self._run, daemon=True, name="korvena-mavlink").start()
        threading.Thread(target=self._beat, daemon=True, name="korvena-mavlink-hb").start()

    # ---------------------------------------------------------------- link
    def _run(self):
        delay = 1
        while not self._stop.is_set():
            try:
                link = _Link(self.url, self.timeout)
                with self.cond:
                    self.link, self.error = link, None
                parser, delay = Parser(), 1
                while not self._stop.is_set():
                    data = link.recv(0.5)
                    if data:
                        for m in parser.feed(data):
                            self._handle(*m)
                    self._keep_streams()
            except (OSError, DeviceCallError) as e:
                with self.cond:
                    self.link, self.error = None, str(e)
                    self.cond.notify_all()
                if self._stop.wait(delay):
                    return
                delay = min(delay * 2, 10)

    def _beat(self):
        while not self._stop.wait(1):
            self._send("HEARTBEAT", type=6, autopilot=8, base_mode=0, custom_mode=0, system_status=4, mavlink_version=3)

    def _send(self, name, **values):
        with self.cond:
            link = self.link
            self.seq += 1
            frame = encode(name, self.seq, *self.me, **values)
        if link is None:
            return False
        try:
            link.send(frame)
            return True
        except OSError:
            return False

    def _handle(self, name, sysid, compid, vals):
        now = time.monotonic()
        with self.cond:
            if name == "HEARTBEAT":
                if vals["autopilot"] == 8 or vals["type"] == 6:  # another ground station, not the drone
                    return
                if self.vehicle is None:
                    self.vehicle = (sysid, compid)
                    self._asked = 0.0
            if self.vehicle is None or sysid != self.vehicle[0]:
                return
            if name == "COMMAND_ACK":
                self.acks[vals["command"]] = (now, vals["result"])
            elif name == "PARAM_VALUE":
                self.params[vals["param_id"]] = (now, vals["param_value"])
            elif name == "STATUSTEXT":
                self.texts = (self.texts + [(now, vals["severity"], vals["text"])])[-10:]
            else:
                self.msgs[name] = (now, vals)
            self.cond.notify_all()

    def _keep_streams(self):
        """Ask for the messages the status needs, again every 10 s while any is missing (a rebooted autopilot)."""
        with self.cond:
            if self.vehicle is None or time.monotonic() - self._asked < 10:
                return
            missing = [n for n in STREAMS if n not in self.msgs or time.monotonic() - self.msgs[n][0] > self.stale_s]
            if self._asked and not missing:
                return
            self._asked = time.monotonic()
            tgt = self.vehicle
        for n, hz in STREAMS.items():
            self._send("COMMAND_LONG", command=CMD_INTERVAL, param1=MSGS[n][0], param2=1e6 / hz,
                       target_system=tgt[0], target_component=tgt[1])

    def close(self):
        self._stop.set()
        with self.cond:
            link = self.link
        if link:
            link.close()

    # ---------------------------------------------------------------- status
    def _wait_vehicle(self):
        with self.cond:
            if not self.cond.wait_for(lambda: self.vehicle is not None and "HEARTBEAT" in self.msgs, self.timeout):
                raise DeviceCallError(f"no heartbeat from a flight controller on {self.url}" +
                                      (f": {self.error}" if self.error else ""))
            return self.vehicle

    def _fresh(self, name):
        got = self.msgs.get(name)
        if got is None:
            raise DeviceCallError(f"no {name} from the flight controller yet")
        if time.monotonic() - got[0] > self.stale_s:
            raise DeviceCallError(f"lost the link to the flight controller: no {name} for over {self.stale_s:g} s")
        return got[1]

    def _state(self):
        self._wait_vehicle()
        with self.cond:
            self.cond.wait_for(lambda: all(n in self.msgs for n in ("GLOBAL_POSITION_INT", "LOCAL_POSITION_NED", "SYS_STATUS")),
                               self.timeout)
            now = time.monotonic()
            hb = self._fresh("HEARTBEAT")
            if hb["autopilot"] == 12:
                raise DeviceCallError("this is a PX4 flight controller; the Korvena MAVLink adapter is tested with ArduPilot only")
            if hb["type"] not in MULTIROTORS:
                raise DeviceCallError(f"MAVLink vehicle type {hb['type']} is not a multirotor; only multirotors are supported")
            ss = self._fresh("SYS_STATUS")
            # Without a position estimate (GPS lost) ArduPilot stops sending position: the link is fine, the
            # position is unknown, so those readings become None and rules that need them fail closed.
            gp, lp = (self.msgs[n][1] if n in self.msgs and now - self.msgs[n][0] <= self.stale_s else None
                      for n in ("GLOBAL_POSITION_INT", "LOCAL_POSITION_NED"))
            gps = self.msgs.get("GPS_RAW_INT")
            es = self.msgs.get("EXTENDED_SYS_STATE")
            wind = self.msgs.get("WIND")
            text = next((t for t in reversed(self.texts) if now - t[0] < 30), None)
        return hb, gp, lp, ss, gps, es, wind, text, now

    def status(self):
        hb, gp, lp, ss, gps, es, wind, text, now = self._state()
        armed = bool(hb["base_mode"] & 128)
        mode = hb["custom_mode"]
        alt = gp["relative_alt"] / 1000.0 if gp else None
        north, east = (lp["x"], lp["y"]) if lp else (None, None)
        speed, climb = (math.hypot(lp["vx"], lp["vy"]), -lp["vz"]) if lp else (None, None)
        if es and now - es[0] <= self.stale_s:
            flying = armed and es[1]["landed_state"] in (2, 3, 4)
        else:
            flying = armed and (alt is None or alt > 0.5)  # no altitude: assume it is in the air
        t = self.target
        if t and (mode != GUIDED or not armed or lp is None or alt is None):
            t = self.target = None
        arrived = t is None or math.dist((north, east, alt), t) < self.arrive_m
        if t and arrived and speed < 0.5 and abs(climb) < 0.3:
            self.target = None
        # busy with a command (a take-off spooling up counts) or still in motion; unknown motion counts as moving
        motion = speed is None or speed > 0.5 or abs(climb) > 0.3
        moving = armed and (not arrived or (flying and (motion or mode in (LAND, RTL, 21))))
        r1 = (lambda v: None if v is None else round(v, 1))
        st = {
            "armed": armed, "flying": flying, "moving": moving, "mode": MODES.get(mode, str(mode)),
            "altitude_m": r1(alt), "x_m": r1(east), "y_m": r1(north),
            "home_offset_m": None if lp is None else round(math.hypot(east, north), 1),
            "battery_pct": ss["battery_remaining"] if ss["battery_remaining"] >= 0 else None,
            "gps_ok": bool(gps and now - gps[0] <= self.stale_s and gps[1]["fix_type"] >= 3),
            "wind_ms": round(wind[1]["speed"], 1) if wind and now - wind[0] <= 10 else None,
            "ready": bool(ss["health"] & PREARM_OK), "estop": self.estop,
            "autopilot_message": text[2] if text else "",
        }
        if self.mission:
            mx, my = float(self.mission.get("x_m", 0)), float(self.mission.get("y_m", 0))
            at = bool(flying and lp is not None and math.hypot(east - mx, north - my) < float(self.mission.get("radius_m", 3)))
            hover = float(self.mission.get("hover_s", 0))
            if at and (hover <= 0 or not moving):
                self._hover_since = self._hover_since or now
                if now - self._hover_since >= hover:
                    self.visited = True
            else:
                self._hover_since = None
            st.update(mission_x=mx, mission_y=my, at_mission=at, visited=self.visited)
        return st

    # ---------------------------------------------------------------- commands
    def _command(self, what, command, *params, timeout=None):
        tgt = self._wait_vehicle()
        p = list(params) + [0.0] * (7 - len(params))
        sent = time.monotonic()
        for attempt in range(2):
            self._send("COMMAND_LONG", command=command, target_system=tgt[0], target_component=tgt[1], confirmation=attempt,
                       **{f"param{i + 1}": float(v) for i, v in enumerate(p)})
            with self.cond:
                if self.cond.wait_for(lambda: self.acks.get(command, (0,))[0] >= sent, (timeout or self.timeout) / 2):
                    result = self.acks[command][1]
                    if result in (0, 5):
                        return
                    text = next((t[2] for t in reversed(self.texts) if t[0] >= sent - 2), "")
                    raise DeviceCallError(f"the flight controller refused to {what}: {ACK.get(result, result)}" +
                                          (f" ({text})" if text else ""))
        raise DeviceCallError(f"the flight controller did not answer the command to {what}")

    def _seen(self, check, what, wait=3.0):
        """Wait until the heartbeat shows what an accepted command did (it comes once a second)."""
        with self.cond:
            if not self.cond.wait_for(lambda: check(self.msgs["HEARTBEAT"][1]), wait):
                raise DeviceCallError(f"the flight controller accepted the command to {what} but its status did not change")

    def _set_mode(self, mode):
        self._command(f"switch to {MODES[mode]}", CMD_SET_MODE, 1, mode)
        self.commanded_mode = mode
        self._seen(lambda hb: hb["custom_mode"] == mode, f"switch to {MODES[mode]}")

    def _take_control(self, what, st):
        """GUIDED for a command that moves the drone, unless the pilot or the autopilot chose another mode."""
        mode = {v: k for k, v in MODES.items()}.get(st["mode"])
        if mode == GUIDED:
            return
        if st["armed"] and mode != self.commanded_mode:
            why = st["autopilot_message"]
            raise DeviceCallError(f"not sending {what}: the flight mode is {st['mode']}, set by the pilot or the autopilot"
                                  f"{f' ({why})' if why else ''}; Korvena does not take control back")
        self._set_mode(GUIDED)

    def _position(self, north, east, alt):
        tgt = self._wait_vehicle()
        self._send("SET_POSITION_TARGET_LOCAL_NED", time_boot_ms=0, x=north, y=east, z=-alt, type_mask=0x0DF8,
                   target_system=tgt[0], target_component=tgt[1], coordinate_frame=1)
        self.target = (north, east, alt)

    def _num(self, args, name):
        try:
            v = float((args or {})[name])
        except (KeyError, TypeError, ValueError):
            raise DeviceCallError(f"{name} must be a number")
        if not math.isfinite(v):
            raise DeviceCallError(f"{name} must be a number")
        return v

    def call(self, name, args):
        action = "status" if name == self.status_function else self.functions.get(name)
        if action is None:
            raise DeviceCallError(f"no MAVLink action for {name}; map it in adapter.functions to one of {', '.join(ACTIONS)}")
        if action == "status":
            return self.status()
        if action == "emergency_stop":
            # Never wait on a fresh status to stop: with the link stale, land (which is also safe on the
            # ground) and disarm, and let the autopilot's own failsafe do the rest.
            self.estop = True
            try:
                st = self.status()
            except DeviceCallError:
                st = None
            if st is None or st.get("flying"):
                self._set_mode(LAND)
                return "emergency: landing straight down now" if st else "emergency: no fresh status, LAND sent"
            if st.get("armed"):
                self._command("disarm", CMD_ARM, 0)
            return "emergency stop on: the drone is on the ground and disarmed"
        st = self.status()
        cur_alt = self.target[2] if self.target else st["altitude_m"]
        if action in ("takeoff", "set_altitude", "goto", "hold") or (action == "return_home" and not self.rtl):
            if st["x_m"] is None or st["altitude_m"] is None:
                raise DeviceCallError(f"not sending {action.replace('_', ' ')}: the flight controller has no position estimate "
                                      "(GPS lost?); land, or let the autopilot's failsafe act")
        if action == "reset_emergency_stop":
            self.estop = False
            return "emergency stop cleared"
        if action == "land":
            self._set_mode(LAND)
            self.target = None
            return "landing"
        if action == "disarm":
            self._command("disarm", CMD_ARM, 0)
            self._seen(lambda hb: not hb["base_mode"] & 128, "disarm")
            return "disarmed"
        if action == "arm":
            self._take_control("arm", st)
            self._command("arm", CMD_ARM, 1)
            self._seen(lambda hb: hb["base_mode"] & 128, "arm")
            return "armed: take off within a few seconds or the autopilot disarms again"
        if action == "return_home" and self.rtl:
            self._set_mode(RTL)
            self.target = None
            return "returning home: the autopilot flies back and lands by itself"
        self._take_control(action.replace("_", " "), st)
        if action == "takeoff":
            alt = self._num(args, "altitude_m")
            self._command("take off", CMD_TAKEOFF, 0, 0, 0, 0, 0, 0, alt)
            self.target = (st["y_m"], st["x_m"], alt)
            return f"taking off to {alt:g} m"
        if action == "set_altitude":
            alt = self._num(args, "altitude_m")
            n, e = (self.target[0], self.target[1]) if self.target else (st["y_m"], st["x_m"])
            self._position(n, e, alt)
            return f"{'climbing' if alt > st['altitude_m'] else 'descending'} to {alt:g} m"
        if action in ("goto", "return_home"):
            x, y = (0.0, 0.0) if action == "return_home" else (self._num(args, "x_m"), self._num(args, "y_m"))
            if self.cruise:
                self._command("set the speed", CMD_SPEED, 1, float(self.cruise), -1)
            self._position(y, x, cur_alt)
            return "flying home" if action == "return_home" else f"flying to {x:g} m east, {y:g} m north at {cur_alt:g} m"
        if action == "hold":
            self._position(st["y_m"], st["x_m"], st["altitude_m"])
            return "holding position"
        raise DeviceCallError(f"unknown MAVLink action {action}")

    # ---------------------------------------------------------------- for tests and simulators
    def set_param(self, name, value, timeout=5):
        """Set an autopilot parameter (used to inject faults into SITL). Not a device function."""
        tgt = self._wait_vehicle()
        sent = time.monotonic()
        self._send("PARAM_SET", param_value=float(value), target_system=tgt[0], target_component=tgt[1],
                   param_id=name.encode()[:16], param_type=9)
        with self.cond:
            if not self.cond.wait_for(lambda: self.params.get(name, (0,))[0] >= sent, timeout):
                raise DeviceCallError(f"no answer setting {name}")
            return self.params[name][1]

    def latest(self, name):
        with self.cond:
            got = self.msgs.get(name)
            return dict(got[1]) if got else None
