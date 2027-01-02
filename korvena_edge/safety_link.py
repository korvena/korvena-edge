"""The firmware link: a microcontroller next to the actuators runs the C safety core (safety_c.py)
and drives the machine; the board running the model can only ask it to act, over a serial line.

If the model, the runtime or the whole board fails, the controller still refuses calls outside the
limits, and it stops the machine when the supervisor goes quiet (the core's watchdog).

device.json:
  "safety_core": {"watchdog_s": 1.0},
  "adapter": {"type": "safety-core"}       # finds the controller on USB by itself; or "port": "/dev/ttyACM0"

Line protocol (ASCII, one line each way, "\\n" ends a line):
  V                        -> V <device.json sha256 the firmware was built from>
  H                        -> OK                         heartbeat (the runtime sends it every watchdog_s / 3)
  Q                        -> ST <path>=<value> ...      the controller's own sensor readings
  C <function> <arg>=<value> ...  -> OK | NO <code> <why> | ERR <why>
  A <function> ...         -> as C, for a call a person approved on the device
  E                        -> OK                         emergency stop (latches)
  R                        -> OK | NO ...                reset, only when the firmware allows it remotely
Values carry their type: n:12.5  b:1  b:0  s:percent%20encoded  z: (none).
The runtime checks the firmware's hash on connect and refuses a controller built from another device.json.
"""
import hashlib
import json
import os
import threading
import time
from urllib.parse import quote, unquote

from .adapters import DeviceCallError, _LineIO
from .safety_c import CGenError, Generator, c_str

PROTOCOL = 1


# What the controller enforces. The hash covers only these, so a new port, model, notes from the fleet
# or a voice setting never make a correctly flashed controller look out of date.
CHECKED_KEYS = ("functions", "status_function", "emergency", "pause", "safety_core")


def _no_text(v):
    """Descriptions are for people and the model, not checks: rewording one needs no reflash."""
    if isinstance(v, dict):
        return {k: _no_text(x) for k, x in v.items() if k not in ("description", "examples", "title")}
    if isinstance(v, list):
        return [_no_text(x) for x in v]
    return v


def spec_sha256(spec):
    checked = {k: _no_text(spec[k]) for k in CHECKED_KEYS if k in spec}
    return hashlib.sha256(json.dumps(checked, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def check_config(device):
    a = device.spec.get("adapter") or {}
    if a.get("type") != "safety-core":
        return
    wd = (device.spec.get("safety_core") or {}).get("watchdog_s")
    if not isinstance(wd, (int, float)) or not 0.05 <= wd <= 60:
        raise ValueError('adapter type safety-core needs "safety_core": {"watchdog_s": ...} between 0.05 and 60, '
                         "so the controller stops the machine when this board goes quiet")


# ---- C side ----
LINK_H = """/* Korvena firmware link: the supervisor (the board running the model) talks to this controller over a
 * serial line; the controller checks every call with the safety core and only then drives the machine.
 * Generated from device.json: do not edit by hand. Protocol in korvena_edge/safety_link.py. */
#ifndef KORVENA_LINK_H
#define KORVENA_LINK_H
#include "korvena_safety.h"

#ifndef KL_LINE_MAX
#define KL_LINE_MAX 256
#endif

typedef struct {
    ks_core core;
    char buf[KL_LINE_MAX];
    int len, overflow, stopped_by_watchdog;
} kl_link;

void kl_init(kl_link *l);
void kl_feed(kl_link *l, char ch);  /* every byte that arrives from the supervisor */
void kl_poll(kl_link *l);           /* call often (every loop): stops the machine when the watchdog trips */
void kl_button_stop(kl_link *l);    /* wire to a stop input if you have one (the hardwired stop stays the main one) */
void kl_button_reset(kl_link *l);   /* wire to a reset button on the machine: a person checked it is safe */

/* You write these four for your machine. */
int kl_read_status(ks_status *st);         /* fill from your own sensors; return 0 when they cannot be read */
int kl_actuate(int fn, const ks_v *args);  /* do an allowed call (KS_FN_...); fn is KL_STOP for a stop; 0 = done */
void kl_send(const char *line);            /* write this text to the supervisor as it is (it ends in a newline) */
double kl_now_s(void);                     /* seconds since boot */

/* KL_STOP is the emergency function's number, or -1 when device.json has none: then stop everything. */
"""


def _fmt_c_table(rows):
    return ",\n    ".join(rows) if rows else "{0}"


def build_link(device):
    """(korvena_link.h, korvena_link.c, firmware sketch, README text) for this device."""
    g = Generator(device, skip_unsupported=True)
    g.generate()  # fills g.fields: the status fields the C core reads
    sha = spec_sha256(device.spec)
    stop = next((f.idx for f in g.fns if f.name == device.emergency_function), -1)
    for f in g.fns:
        for a in f.args:
            t = ((f.fn.parameters.get("properties") or {}).get(a) or {}).get("type")
            if t in ("array", "object"):
                raise CGenError(f"{f.name}.{a}: list and object arguments cannot cross the firmware link")
    h = LINK_H + f"#define KL_STOP {stop}\n#define KL_SPEC_SHA256 \"{sha}\"\n#define KL_PROTOCOL {PROTOCOL}\n\n#endif\n"
    fn_names = ", ".join(c_str(f.name) for f in g.fns)
    arg_rows = ["{" + ", ".join([c_str(a) for a in f.args] + ["0"] * (g.max_args - len(f.args))) + "}" for f in g.fns]
    fields = sorted(g.fields)
    field_rows = [f"{{{c_str(g.fields[n])}, offsetof(ks_status, {n})}}" for n in fields]
    c = f"""/* Generated by korvena_edge safety-core. Do not edit by hand. */
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "korvena_link.h"

static const char *const kl_fn_names[KS_N_FUNCTIONS] = {{{fn_names}}};
static const char *const kl_arg_names[KS_N_FUNCTIONS][KS_MAX_ARGS] = {{
    {_fmt_c_table(arg_rows)}
}};
typedef struct {{ const char *path; size_t off; }} kl_field;
#define KL_N_FIELDS {len(fields)}
static const kl_field kl_fields[KL_N_FIELDS ? KL_N_FIELDS : 1] = {{
    {_fmt_c_table(field_rows)}
}};
""" + r"""
#ifndef KL_FMT_NUM  /* AVR printf has no %g: define KL_FMT_NUM(buf, size, n) with dtostrf there */
#define KL_FMT_NUM(buf, size, n) snprintf((buf), (size), "%.10g", (n))
#endif

void kl_init(kl_link *l) { memset(l, 0, sizeof *l); ks_init(&l->core); }

static int kl_hex(char c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return -1;
}

static char *kl_unescape(char *s) {
    char *o = s, *r = s;
    while (*r) {
        if (r[0] == '%' && kl_hex(r[1]) >= 0 && kl_hex(r[2]) >= 0) { *o++ = (char)(kl_hex(r[1]) * 16 + kl_hex(r[2])); r += 3; }
        else *o++ = *r++;
    }
    *o = 0;
    return s;
}

static int kl_value(char *s, ks_v *out) {
    char *v, *end;
    double d;
    if (!s[0] || s[1] != ':') return 0;
    v = s + 2;
    switch (s[0]) {
    case 'n': d = strtod(v, &end); if (end == v || *end) return 0; *out = ks_number(d); return 1;
    case 'b': if (!strcmp(v, "1") || !strcmp(v, "0")) { *out = ks_boolean(v[0] == '1'); return 1; } return 0;
    case 's': *out = ks_text(kl_unescape(v)); return 1;
    case 'z': memset(out, 0, sizeof *out); out->t = KS_NONE; return 1;
    }
    return 0;
}

static void kl_reply(const char *a, const char *b, const char *c) {
    char line[KL_LINE_MAX];
    snprintf(line, sizeof line, "%s%s%s%s%s\n", a, b ? " " : "", b ? b : "", c ? " " : "", c ? c : "");
    kl_send(line);
}

static void kl_status_line(void) {
    ks_status st;
    char line[KL_LINE_MAX * 2], val[64];
    size_t n;
    int i;
    memset(&st, 0, sizeof st);
    if (!kl_read_status(&st)) { kl_reply("NO", "5", "could not read the sensors"); return; }
    strcpy(line, "ST");
    n = strlen(line);
    for (i = 0; i < KL_N_FIELDS; i++) {
        const ks_v *v = (const ks_v *)((const char *)&st + kl_fields[i].off);
        const char *p;
        size_t k = 0;
        if (v->t == KS_NUM) { strcpy(val, "n:"); KL_FMT_NUM(val + 2, sizeof val - 2, v->n); }
        else if (v->t == KS_BOOL) strcpy(val, v->n ? "b:1" : "b:0");
        else if (v->t == KS_NONE) strcpy(val, "z:");
        else if (v->t == KS_STR && v->s) {
            strcpy(val, "s:");
            k = 2;
            for (p = v->s; *p && k + 4 < sizeof val; p++) {
                unsigned char ch = (unsigned char)*p;
                if (ch > 32 && ch < 127 && ch != '%' && ch != '=') val[k++] = (char)ch;
                else { snprintf(val + k, 4, "%%%02X", ch); k += 3; }
            }
            val[k] = 0;
        } else continue;  /* missing or a list: the supervisor sees it as unknown */
        if (n + strlen(kl_fields[i].path) + strlen(val) + 3 >= sizeof line) break;
        n += (size_t)snprintf(line + n, sizeof line - n, " %s=%s", kl_fields[i].path, val);
    }
    strcpy(line + n, "\n");
    kl_send(line);
}

static void kl_do_stop(kl_link *l) {
    ks_v none[KS_MAX_ARGS];
    memset(none, 0, sizeof none);
    ks_estop(&l->core);
    kl_actuate(KL_STOP, none);
}

static char *kl_next(char **p) {  /* the next space-separated word, or 0 */
    char *s = *p, *start;
    while (*s == ' ') s++;
    if (!*s) { *p = s; return 0; }
    start = s;
    while (*s && *s != ' ') s++;
    if (*s) *s++ = 0;
    *p = s;
    return start;
}

static void kl_call(kl_link *l, char *rest, int approved) {
    ks_v args[KS_MAX_ARGS];
    ks_status st;
    ks_result r;
    char *tok, *cur = rest, code[8];
    int fn = -1, i, have_st;
    memset(args, 0, sizeof args);
    tok = kl_next(&cur);
    for (i = 0; tok && i < KS_N_FUNCTIONS; i++) if (!strcmp(tok, kl_fn_names[i])) fn = i;
    if (fn < 0) { kl_reply("NO", "2", "unknown function"); return; }
    while ((tok = kl_next(&cur)) != 0) {
        char *eq = strchr(tok, '=');
        int a = -1;
        if (!eq) { kl_reply("NO", "4", "bad argument"); return; }
        *eq = 0;
        for (i = 0; i < KS_MAX_ARGS; i++) if (kl_arg_names[fn][i] && !strcmp(kl_arg_names[fn][i], tok)) a = i;
        if (a < 0 || !kl_value(eq + 1, &args[a])) { kl_reply("NO", "4", "bad argument"); return; }
    }
    memset(&st, 0, sizeof st);
    have_st = kl_read_status(&st);
    r = ks_check(&l->core, fn, args, have_st ? &st : 0, kl_now_s(), approved);
    if (r.code != KS_ALLOW) { snprintf(code, sizeof code, "%d", r.code); kl_reply("NO", code, r.why); return; }
    if (fn == KL_STOP) { kl_do_stop(l); kl_reply("OK", 0, 0); return; }
    if (kl_actuate(fn, args) != 0) { kl_reply("ERR", "the actuator reported a fault", 0); return; }
    kl_reply("OK", 0, 0);
}

static void kl_line(kl_link *l, char *s) {
    char *rest = s[0] && s[1] == ' ' ? s + 2 : s + 1;
    switch (s[0]) {
    case 'V': kl_reply("V", KL_SPEC_SHA256, 0); return;
    case 'H': ks_heartbeat(&l->core, kl_now_s()); l->stopped_by_watchdog = 0; kl_reply("OK", 0, 0); return;
    case 'Q': kl_status_line(); return;
    case 'C': kl_call(l, rest, 0); return;
    case 'A': kl_call(l, rest, 1); return;
    case 'E': kl_do_stop(l); kl_reply("OK", 0, 0); return;
    case 'R':
#ifdef KL_REMOTE_RESET
        ks_reset(&l->core); kl_reply("OK", 0, 0);
#else
        kl_reply("NO", "8", "reset with the button on the machine");
#endif
        return;
    }
    kl_reply("NO", "1", "unknown request");
}

void kl_feed(kl_link *l, char ch) {
    if (ch == '\r') return;
    if (ch != '\n') {
        if (l->len < KL_LINE_MAX - 1) l->buf[l->len++] = ch; else l->overflow = 1;
        return;
    }
    l->buf[l->len] = 0;
    if (l->overflow) kl_reply("NO", "4", "line too long");
    else if (l->len) kl_line(l, l->buf);
    l->len = 0;
    l->overflow = 0;
}

void kl_poll(kl_link *l) {
    /* The supervisor went quiet: stop once, and stay stopped until it is back (acting calls stay
       blocked by the core until a heartbeat arrives again). */
    if (!l->core.estopped && !l->stopped_by_watchdog && ks_tripped(&l->core, kl_now_s())) {
        ks_v none[KS_MAX_ARGS];
        memset(none, 0, sizeof none);
        l->stopped_by_watchdog = 1;
        kl_actuate(KL_STOP, none);
    }
}

void kl_button_stop(kl_link *l) { kl_do_stop(l); }
void kl_button_reset(kl_link *l) { ks_reset(&l->core); }
"""
    cases = "\n".join(f"  case KS_FN_{f.name.upper()}:  // {f.fn.safety}{': ' + ', '.join(f.args) if f.args else ''}\n"
                      f"    return -1;  // not wired yet" for f in g.fns if f.fn.safety != "read")
    status = "\n".join(f"  // st->{n} = ks_number(...);  // {g.fields[n]}" for n in fields) or "  // (no rule reads the status)"
    ino = f"""// Korvena firmware for {device.name}: copy this folder into the Arduino IDE (or PlatformIO) as a sketch.
// The safety checks are generated; you fill in the sensor reads and the actuator moves below.
extern "C" {{
#include "korvena_link.h"
}}

static kl_link link_;

extern "C" int kl_read_status(ks_status *st) {{
  (void)st;
  // Read your own sensors here, not values sent by the supervisor.
{status}
  return 1;
}}

extern "C" int kl_actuate(int fn, const ks_v *args) {{
  (void)args;  // args[KS_ARG_<FUNCTION>_<NAME>].n (numbers, true/false) or .s (text)
  if (fn == KL_STOP) {{
    // Cut drive power or hold every motor here. Keep the hardwired emergency stop as well.
    return 0;
  }}
  switch (fn) {{
{cases}
  }}
  return -1;
}}

extern "C" void kl_send(const char *line) {{ Serial.print(line); }}
extern "C" double kl_now_s(void) {{ return millis() / 1000.0; }}

void setup() {{
  Serial.begin(115200);
  kl_init(&link_);
}}

void loop() {{
  while (Serial.available()) kl_feed(&link_, (char)Serial.read());
  kl_poll(&link_);
}}
"""
    readme = f"""
## Firmware link (the controller drives the machine)

Put the controller (RP2040, ESP32, STM32, any board with a C compiler and a serial port) between the
board running the model and the actuators. Build `korvena_firmware/` as a sketch: it holds
korvena_safety.c/.h, korvena_link.c/.h and korvena_firmware.ino, where you fill in `kl_read_status`
(your own sensors) and `kl_actuate` (your motors and valves). Then set in device.json:

    "safety_core": {{"watchdog_s": 1.0}},
    "adapter": {{"type": "safety-core"}}

(or turn on "Safety controller" in the device page before downloading). The runtime finds the controller
on the USB serial ports by itself; `python3 -m korvena_edge controller` checks it in plain words.

Every acting call is checked twice: by the runtime, then by the controller with its own sensor readings.
The controller stops the machine when the runtime goes quiet for watchdog_s, and the runtime refuses a
controller built from another device.json (hash {sha[:12]}). A reset needs the button on the machine
(`kl_button_reset`) unless you build with KL_REMOTE_RESET.
"""
    return h, c, ino, readme


# ---- supervisor side ----
def enc(v):
    if v is None:
        return "z:"
    if isinstance(v, bool):
        return "b:1" if v else "b:0"
    if isinstance(v, (int, float)):
        return "n:" + repr(float(v)) if isinstance(v, float) else f"n:{v}"
    if isinstance(v, str):
        return "s:" + quote(v, safe="")
    raise DeviceCallError("only numbers, true/false, text and null can cross the firmware link")


def dec(s):
    kind, _, v = s.partition(":")
    if kind == "n":
        f = float(v)
        return int(f) if f.is_integer() and "." not in v and "e" not in v.lower() else f
    if kind == "b":
        return v == "1"
    if kind == "s":
        return unquote(v)
    return None


def _nest(flat):
    out = {}
    for path, v in flat.items():
        cur = out
        parts = path.split(".")
        for p in parts[:-1]:
            cur = cur.setdefault(p, {})
            if not isinstance(cur, dict):
                break
        else:
            cur[parts[-1]] = v
    return out


SERIAL_GLOBS = ("/dev/serial/by-id/*", "/dev/ttyACM*", "/dev/ttyUSB*", "/dev/cu.usbmodem*", "/dev/cu.usbserial*")


def serial_ports():
    """USB serial ports that could be a controller, the stable by-id names first (each port once)."""
    import glob
    seen, out = set(), []
    for g in SERIAL_GLOBS:
        for p in sorted(glob.glob(g)):
            real = os.path.realpath(p)
            if real not in seen:
                seen.add(real)
                out.append(p)
    return out


class SafetyCoreAdapter:
    """The adapter for a controller running the firmware link: every call is a request it may refuse.

    "port": "auto" (the default) finds the controller on the USB serial ports by asking each for its
    device.json hash, so nothing needs to be looked up. Boards that restart when the port opens
    (most Arduino and ESP32 boards) get a few seconds to boot."""
    def __init__(self, device, port="auto", baud=115200, timeout_s=2, io=None, heartbeat=True, boot_s=3.0):
        self.device, self.baud, self.timeout, self.boot_s = device, int(baud), float(timeout_s), float(boot_s)
        self.port = port or "auto"
        self.io = io or (None if self.port == "auto" else _LineIO(self.port, self.baud, self.timeout))
        self.lock = threading.Lock()
        self.verify_lock = threading.Lock()
        self.last_scan = 0.0
        self.sha = spec_sha256(device.spec)
        wd = float((device.spec.get("safety_core") or {}).get("watchdog_s") or 1.0)
        self.beat_s = max(0.02, wd / 3)
        self.checked = False
        self.state = {"port": None if self.port == "auto" else self.port, "verified": False, "found_sha": None,
                      "rtt_ms": None, "refused": 0, "errors": 0, "beats": 0, "missed_beats": 0, "last_error": None}
        self._stop = threading.Event()
        if heartbeat:
            threading.Thread(target=self._beat, daemon=True, name="korvena-link-heartbeat").start()

    def reset(self, *a):
        return None

    def close(self):
        self._stop.set()
        if self.io:
            self.io.close()

    def link_state(self):
        return dict(self.state)

    def _ask(self, line, timeout=None):
        with self.lock:
            if self.io is None:
                raise DeviceCallError("no safety controller found yet")
            t0 = time.monotonic()
            try:
                self.io.open()
                self.io.write((line + "\n").encode())
                got = self.io.readline(time.monotonic() + (timeout or self.timeout))
            except DeviceCallError:
                self.io.close()
                raise
            except Exception as e:  # noqa: BLE001  OSError, termios.error (not a serial device) and the like
                self.io.close()
                raise DeviceCallError(f"safety controller on {getattr(self.io, 'port', '?')}: {e}")
            if got is None:
                self.io.close()
                raise DeviceCallError("the safety controller did not answer")
            self.state["rtt_ms"] = round((time.monotonic() - t0) * 1000, 1)
            return (got.decode("utf-8", "replace") if isinstance(got, bytes) else got).strip()

    def _hello(self, io):
        """The hash a controller on this connection reports, waiting for a board that restarts on open."""
        self.io = io
        deadline = time.monotonic() + self.boot_s
        while True:
            try:
                r = self._ask("V", timeout=0.6)
                if r.startswith("V "):
                    return r.split(" ")[1]
            except DeviceCallError:
                pass
            if time.monotonic() > deadline:
                return None

    def _verify(self):
        with self.verify_lock:
            if not self.checked:
                self.last_scan = time.monotonic()
                self._find()

    def _find(self):
        candidates = [self.io] if self.port != "auto" else [_LineIO(p, self.baud, self.timeout) for p in serial_ports()]
        if not candidates:
            raise DeviceCallError("no safety controller found: plug it in over USB (nothing on " + ", ".join(SERIAL_GLOBS[1:3]) + ")")
        other = None
        for io in candidates:
            got = self._hello(io)
            if got == self.sha:
                self.checked = True
                self.state.update(port=io.port, verified=True, found_sha=got, last_error=None)
                return
            if got:
                other = (io.port, got)
            io.close()
        self.io = None if self.port == "auto" else candidates[0]
        if other:
            self.state.update(port=other[0], verified=False, found_sha=other[1],
                              last_error="firmware built from another device.json")
            raise DeviceCallError(f"the safety controller on {other[0]} was built from another device.json: "
                                  "flash safety-core/korvena_firmware from this download, then try again")
        tried = ", ".join(io.port for io in candidates)
        self.state.update(last_error="no answer")
        raise DeviceCallError(f"no safety controller answered on {tried}: check the cable and that the "
                              "firmware from safety-core/korvena_firmware is flashed")

    def _beat(self):
        while not self._stop.wait(self.beat_s):
            if not self.checked and time.monotonic() - self.last_scan < 5:
                continue  # looking for the controller is slow: at most every 5 s
            try:
                self._verify()
                self._ask("H")
                self.state["beats"] += 1
            except Exception:  # noqa: BLE001  keep trying: the controller stops the machine by itself meanwhile
                self.state["missed_beats"] += 1
                self.checked = False  # look again (the board may have been re-plugged or re-flashed)

    def call(self, name, args):
        try:
            return self._call(name, args)
        except DeviceCallError as e:
            if "refused" in str(e):
                self.state["refused"] += 1
            else:
                self.state["errors"] += 1
                self.state["last_error"] = str(e)[:200]
            raise

    def _call(self, name, args):
        self._verify()
        if name == self.device.status_function:
            r = self._ask("Q")
            if not r.startswith("ST"):
                raise DeviceCallError(f"safety controller: {r[3:] if r.startswith('NO') else r}")
            flat = {}
            for tok in r[2:].split():
                k, _, v = tok.partition("=")
                if k:
                    flat[k] = dec(v)
            return _nest(flat)
        if name == self.device.emergency_function:
            r = self._ask("E")
        else:
            approved = self.device.functions[name].safety == "confirm"  # the runtime only calls these once approved
            parts = [("A " if approved else "C ") + name] + [f"{k}={enc(v)}" for k, v in args.items()]
            r = self._ask(" ".join(parts))
        if r == "OK":
            return "ok"
        if r.startswith("NO"):
            why = r.split(" ", 2)[2] if r.count(" ") >= 2 else r
            raise DeviceCallError(f"the safety controller refused: {why}")
        raise DeviceCallError(f"safety controller: {r[4:] if r.startswith('ERR') else r}")


def diagnose(device, port=None, say=print):
    """Plain-language check of the controller for `korvena_edge controller` and doctor.
    Returns (level, message) items, level OK / WARN / FAIL."""
    a = device.spec.get("adapter") or {}
    if a.get("type") != "safety-core":
        return [("OK", "this device does not use a safety controller (turn it on in the device page, "
                       "Safety controller, then download again)")]
    ad = SafetyCoreAdapter(device, port or a.get("port", "auto"), a.get("baud", 115200), heartbeat=False)
    out = []
    try:
        say("Looking for the safety controller ...")
        try:
            ad._verify()
        except DeviceCallError as e:
            return [("FAIL", str(e))]
        st = ad.state
        out.append(("OK", f"found on {st['port']}, built from this device.json"))
        ad._ask("H")
        rtt = ad.state["rtt_ms"]
        out.append(("OK" if rtt < 100 else "WARN", f"answers in {rtt:g} ms" + ("" if rtt < 100 else ": slow, check the baud rate")))
        try:
            readings = ad.call(device.status_function, {}) if device.status_function else {}
            shown = ", ".join(f"{k}={json.dumps(v)}" for k, v in list(_flat(readings).items())[:8])
            out.append(("OK", f"its own sensors read: {shown or 'nothing (no rule reads the status)'}"))
        except DeviceCallError as e:
            out.append(("FAIL", f"could not read its sensors: {e}"))
        wd = (device.spec.get("safety_core") or {}).get("watchdog_s")
        out.append(("OK", f"it stops the machine if this board goes quiet for {wd:g} s"))
    finally:
        ad.close()
    return out


def _flat(d, prefix=""):
    out = {}
    for k, v in (d or {}).items():
        if isinstance(v, dict):
            out.update(_flat(v, f"{prefix}{k}."))
        else:
            out[f"{prefix}{k}"] = v
    return out
