"""How the runtime reaches the device. The only device-specific part.

device.json "adapter":
  {"type": "python", "module": "handlers.py"}   functions in a Python file
  {"type": "http", "base_url": "http://127.0.0.1:8080/api", "headers": {...}, "timeout_s": 10}
      POST <base_url>/<function> with the arguments as JSON, expects JSON back
      "routes": {"lookup_order": {"method": "GET", "path": "/orders/{order_id}"}} maps a function to an
      existing web API instead: {name} parts come from the arguments, the rest go in the query (GET,
      DELETE) or the JSON body. "api_key" + "api_key_header" ("Authorization" sends "Bearer <key>").
  {"type": "serial", "port": "/dev/ttyUSB0", "baud": 115200, "commands": {...}}
      text commands over a serial line (G-code, GRBL, Arduino sketches); see SerialAdapter
  {"type": "modbus", "host": "192.168.1.50", "port": 502, "unit": 1, "functions": {...}}
      Modbus TCP registers and coils (PLCs, drives, RTU devices behind a gateway); see ModbusAdapter
  {"type": "modbus-rtu", "port": "/dev/ttyUSB0", "baud": 9600, "parity": "E", "unit": 1, "functions": {...}}
      Modbus RTU over RS-485 or RS-232 (a USB adapter or a Pi HAT), same "functions" as Modbus TCP
  {"type": "can", "interface": "can0", "status": {...}, "functions": {...}}
      CAN bus frames through Linux SocketCAN (Pi CAN HATs, CANable); see CanAdapter
  {"type": "ros2", "url": "ws://192.168.1.30:9090", "status": {...}, "functions": {...}}
      a ROS 2 (or ROS 1) robot through rosbridge: topics and services; see Ros2Adapter
  {"type": "mqtt", "host": "192.168.1.20", "status": {...}, "functions": {...}}
      an MQTT broker (Mosquitto, Home Assistant, Node-RED, Zigbee2MQTT, Tasmota, ESPHome); see MqttAdapter
  {"type": "mavlink", "url": "tcp:127.0.0.1:5760", "mission": {...}}
      a multirotor drone's flight controller (ArduPilot) over MAVLink; see mavlink.py
"""
import importlib.util
import json
import os
import re
import select
import socket
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request


class DeviceCallError(Exception):
    """The device (or API) itself returned an error."""


class PythonAdapter:
    def __init__(self, module_path):
        spec = importlib.util.spec_from_file_location("korvena_device_handlers", module_path)
        if spec is None or spec.loader is None:
            raise FileNotFoundError(module_path)
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)

    def call(self, name, args):
        fn = getattr(self.module, name, None)
        if not callable(fn):
            raise DeviceCallError(f"handlers file has no function {name}")
        try:
            return fn(**args)
        except DeviceCallError:
            raise
        except Exception as e:  # noqa: BLE001  the device's own error goes back to the model
            raise DeviceCallError(f"{type(e).__name__}: {e}")

    def sim_readings(self):
        """Readings the handlers let a person set while simulated ([] on the real machine)."""
        r = getattr(self.module, "SIM_READINGS", None)
        return list(r) if isinstance(r, (list, tuple)) and callable(getattr(self.module, "sim_set", None)) else []

    def sim_set(self, values):
        try:
            return self.module.sim_set(values)
        except Exception as e:  # noqa: BLE001
            raise DeviceCallError(str(e))

    def reset(self, init=None):
        """Mocks only: put the simulated device in a known state for a test."""
        fn = getattr(self.module, "reset", None)
        if not callable(fn):
            raise DeviceCallError("handlers file has no reset(init) for tests")
        fn(init or {})


class HttpAdapter:
    def __init__(self, base_url, headers=None, timeout_s=10, routes=None):
        self.base_url = base_url.rstrip("/")
        self.headers = {"Content-Type": "application/json", **(headers or {})}
        self.timeout = float(timeout_s)
        self.routes = routes or {}

    def _request(self, name, args):
        route = self.routes.get(name)
        if not route:
            return urllib.request.Request(f"{self.base_url}/{name}", json.dumps(args).encode(), self.headers)
        method = str(route.get("method") or "POST").upper()
        rest = dict(args or {})

        def fill(m):
            k = m.group(1)
            if k not in rest:
                raise DeviceCallError(f"{name}: the web address needs {k}")
            return urllib.parse.quote(str(rest.pop(k)), safe="")
        url = self.base_url + "/" + re.sub(r"\{(\w+)\}", fill, str(route.get("path") or "")).lstrip("/")
        if method in ("GET", "DELETE", "HEAD"):
            if rest:
                url += ("&" if "?" in url else "?") + urllib.parse.urlencode({k: json.dumps(v) if isinstance(v, (dict, list)) else v for k, v in rest.items()})
            return urllib.request.Request(url, None, {k: v for k, v in self.headers.items() if k != "Content-Type"}, method=method)
        return urllib.request.Request(url, json.dumps(rest).encode(), self.headers, method=method)

    def call(self, name, args):
        req = self._request(name, args)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                body = r.read()
        except urllib.error.HTTPError as e:
            raise DeviceCallError(f"device answered {e.code}: {e.read()[:300].decode(errors='replace')}")
        except (urllib.error.URLError, OSError) as e:
            raise DeviceCallError(f"could not reach the device: {e}")
        try:
            return json.loads(body) if body else None
        except ValueError:
            return body.decode(errors="replace")

    def reset(self, init=None):
        self.call("_reset", init or {})


class SimulatedAdapter:
    """A stand-in device built from device.json alone, for tests without a mock.

    "test_adapter": {"type": "simulated", "status": {...sample status...},
                     "results": {"read_function": <sample result>}}
    The status function returns the sample status (merged with a test's init).
    Other functions return their sample result or "ok" and are recorded, so
    tests check which calls were made and with what arguments.
    """
    def __init__(self, device, status=None, results=None):
        self.device = device
        self.base_status = dict(status or {})
        self.results = dict(results or {})
        self.reset({})

    def reset(self, init=None):
        import copy
        self.state = copy.deepcopy(self.base_status)
        self.state.update(copy.deepcopy(init or {}))
        self.calls = []

    def call(self, name, args):
        if name not in self.device.functions:
            raise DeviceCallError(f"no function {name}")
        if name == self.device.status_function:
            return dict(self.state)
        self.calls.append({"name": name, "args": args})
        return self.results.get(name, "ok")


class _NoReset:
    def reset(self, init=None):
        raise DeviceCallError("tests run on the test_adapter, never on the real machine")


def _arg(spec, args, name):
    """A value from the call: an argument name ("rpm") or a constant (60, true)."""
    if isinstance(spec, str):
        if spec not in args:
            raise DeviceCallError(f"{name} needs the argument {spec}")
        return args[spec]
    return spec


TIOCSRS485 = 0x542F                 # Linux: let the UART driver switch an RS-485 transceiver
SER_RS485_ENABLED, SER_RS485_RTS_ON_SEND, SER_RS485_RTS_AFTER_SEND = 1, 2, 4


class _LineIO:
    """Lines over a POSIX serial port (termios) or a TCP socket ("tcp://host:port", e.g. ser2net).

    rs485: how a half-duplex RS-485 transceiver is switched to transmit, for boards that need it
    (most USB adapters switch by themselves and need nothing):
      "kernel"  the Linux driver drives RTS (TIOCSRS485), the most exact; needs driver support
      "rts"     this program raises RTS while sending and drops it once the bytes are out
      {"mode": "rts" or "kernel", "invert": true}  for transceivers that transmit on RTS low
    """
    def __init__(self, port, baud, timeout, parity="N", stopbits=1, rs485=None):
        self.port, self.baud, self.timeout = port, int(baud), timeout
        self.parity, self.stopbits = str(parity).upper()[:1], int(stopbits)
        if self.parity not in ("N", "E", "O") or self.stopbits not in (1, 2):
            raise ValueError("parity must be N, E or O and stop bits 1 or 2")
        r = rs485 if isinstance(rs485, dict) else ({"mode": rs485} if rs485 else {})
        self.rs485, self.rs485_invert = r.get("mode"), bool(r.get("invert"))
        if self.rs485 not in (None, "kernel", "rts"):
            raise ValueError('rs485 must be "kernel" or "rts"')
        self.fd = self.sock = None
        self.buf = b""

    def open(self):
        if self.fd is not None or self.sock is not None:
            return
        self.buf = b""
        if self.port.startswith(("tcp://", "socket://")):
            host, _, port = self.port.split("://", 1)[1].rpartition(":")
            self.sock = socket.create_connection((host, int(port)), timeout=self.timeout)
            return
        import termios
        speed = getattr(termios, f"B{self.baud}", None)
        if speed is None:
            raise DeviceCallError(f"baud rate {self.baud} is not supported here")
        fd = os.open(self.port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            attrs = termios.tcgetattr(fd)
        except termios.error as e:
            os.close(fd)
            raise DeviceCallError(f"{self.port} is not a serial port ({e.args[-1] if e.args else e})")
        attrs[0] = 0                                                     # iflag: raw input
        attrs[1] = 0                                                     # oflag: raw output
        attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL         # 8 data bits, no modem control
        if self.parity != "N":
            attrs[2] |= termios.PARENB | (termios.PARODD if self.parity == "O" else 0)
        if self.stopbits == 2:
            attrs[2] |= termios.CSTOPB
        attrs[3] = 0                                                     # lflag: no echo, not canonical
        attrs[4] = attrs[5] = speed
        termios.tcsetattr(fd, termios.TCSANOW, attrs)
        termios.tcflush(fd, termios.TCIOFLUSH)
        self.fd = fd
        if self.rs485 == "kernel":
            import fcntl
            on, off = SER_RS485_RTS_ON_SEND, SER_RS485_RTS_AFTER_SEND
            flags = SER_RS485_ENABLED | (off if self.rs485_invert else on)
            try:
                fcntl.ioctl(fd, TIOCSRS485, struct.pack("=8I", flags, 0, 0, 0, 0, 0, 0, 0))
            except OSError as e:
                self.close()
                raise DeviceCallError(f"{self.port} has no kernel RS-485 mode ({e}); try \"rs485\": \"rts\"")
        elif self.rs485 == "rts":
            self._rts(False)  # listen

    def _rts(self, transmit):
        import fcntl
        import termios
        bis, bic = getattr(termios, "TIOCMBIS", 0x5416), getattr(termios, "TIOCMBIC", 0x5417)
        bit = struct.pack("I", getattr(termios, "TIOCM_RTS", 0x004))
        fcntl.ioctl(self.fd, bis if transmit != self.rs485_invert else bic, bit)

    def close(self):
        try:
            if self.sock is not None:
                self.sock.close()
            if self.fd is not None:
                os.close(self.fd)
        except OSError:
            pass
        self.fd = self.sock = None

    def write(self, data):
        if self.sock is not None:
            self.sock.sendall(data)
        elif self.rs485 == "rts":
            import termios
            self._rts(True)
            try:
                os.write(self.fd, data)
                termios.tcdrain(self.fd)  # wait until the last bit is on the wire before listening again
            finally:
                self._rts(False)
        else:
            os.write(self.fd, data)

    def _fill(self, deadline):
        """Read what has arrived, waiting until the deadline. False on timeout."""
        left = deadline - time.monotonic()
        if left <= 0:
            return False
        src = self.sock if self.sock is not None else self.fd
        ready, _, _ = select.select([src], [], [], left)
        if not ready:
            return False
        chunk = self.sock.recv(4096) if self.sock is not None else os.read(self.fd, 4096)
        if not chunk:
            raise OSError("connection closed")
        self.buf += chunk
        return True

    def drain(self):
        """Drop bytes left over from an earlier exchange that timed out."""
        self.buf = b""
        while self._fill(time.monotonic() + 0.001):
            self.buf = b""

    def read_exact(self, n, deadline):
        while len(self.buf) < n:
            if not self._fill(deadline):
                return None
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def readline(self, deadline):
        while b"\n" not in self.buf:
            if not self._fill(deadline):
                return None
        line, self.buf = self.buf.split(b"\n", 1)
        return line.decode(errors="replace").strip("\r ")


class SerialAdapter(_NoReset):
    """Text commands over a serial line, one function per command.

    "adapter": {"type": "serial", "port": "/dev/ttyUSB0", "baud": 115200, "timeout_s": 5,
                "ok": "^ok", "error": "^(error|!!)",
                "commands": {
                  "home_axes": "G28",
                  "set_hotend_temp": "M104 S{temp}",
                  "move_to": ["G90", "G0 X{x} Y{y} F3000"],
                  "get_status": {"send": "M105", "parse": {"hotend": "T:([-\\d.]+)", "bed": "B:([-\\d.]+)"}}}}
    Each command line is sent and the reply is read until a line matches "ok" (done) or "error"
    (the device refused: the model is told). {name} fills in a call argument. "parse" turns the
    reply into fields (numbers become numbers); without it the reply lines come back as text.
    "port" can be "tcp://host:port" for a serial server such as ser2net.
    """
    def __init__(self, port, baud=115200, commands=None, timeout_s=5, ok="^ok", error="^(error|!!|alarm)", eol="\n",
                 rs485=None):
        self.io = _LineIO(port, baud, float(timeout_s), rs485=rs485)
        self.commands = dict(commands or {})
        self.ok, self.err = re.compile(ok, re.I), re.compile(error, re.I)
        self.eol, self.timeout = eol, float(timeout_s)
        self.lock = threading.Lock()

    def close(self):
        self.io.close()

    def _lines(self, name, args):
        c = self.commands.get(name)
        if c is None:
            raise DeviceCallError(f"no serial command for {name} in device.json")
        send = c.get("send") if isinstance(c, dict) else c
        out = []
        for tpl in [send] if isinstance(send, str) else list(send or []):
            try:
                line = tpl.format_map({k: v for k, v in args.items()})
            except (KeyError, IndexError, ValueError) as e:
                raise DeviceCallError(f"{name}: command {tpl!r} needs {e}")
            if "\n" in line or "\r" in line:
                raise DeviceCallError(f"{name}: arguments may not contain line breaks")
            out.append(line)
        return c, out

    def call(self, name, args):
        c, lines = self._lines(name, args)
        replies = []
        with self.lock:
            try:
                self.io.open()
                for line in lines:
                    self.io.write((line + self.eol).encode())
                    deadline = time.monotonic() + self.timeout
                    while True:
                        r = self.io.readline(deadline)
                        if r is None:
                            # A late reply would be read as the next command's answer: start clean next time.
                            self.io.close()
                            raise DeviceCallError(f"no reply to {line!r} within {self.timeout:g} s")
                        if not r:
                            continue
                        if self.err.search(r):
                            raise DeviceCallError(f"device refused {line!r}: {r}")
                        if self.ok.search(r):
                            rest = self.ok.sub("", r, count=1).strip()
                            if rest:
                                replies.append(rest)
                            break
                        replies.append(r)
            except OSError as e:
                self.io.close()
                raise DeviceCallError(f"could not talk to {self.io.port}: {e}")
        parse = c.get("parse") if isinstance(c, dict) else None
        if not parse:
            return "\n".join(replies) or "ok"
        text, out = "\n".join(replies), {}
        for field, rx in parse.items():
            m = re.search(rx, text)
            if m:
                v = m.group(1) if m.groups() else m.group(0)
                try:
                    out[field] = int(v) if re.fullmatch(r"-?\d+", v) else float(v)
                except ValueError:
                    out[field] = v
            else:
                out[field] = None
        return out


_MB_READ = {"coil": 1, "discrete": 2, "holding": 3, "input": 4}
_MB_ERR = {1: "illegal function", 2: "illegal data address", 3: "illegal data value", 4: "device failure",
           6: "device busy", 10: "gateway path unavailable", 11: "gateway target did not respond"}


class ModbusAdapter(_NoReset):
    """Modbus TCP: each function writes registers or coils, or reads them into a status.

    "adapter": {"type": "modbus", "host": "192.168.1.50", "port": 502, "unit": 1, "timeout_s": 3,
                "functions": {
                  "start_pump":  {"write": "coil", "address": 0, "value": true},
                  "set_speed":   {"write": "holding", "address": 100, "value": "rpm", "scale": 0.1},
                  "get_status":  {"read": {"running": {"table": "coil", "address": 0},
                                           "rpm": {"table": "holding", "address": 100, "scale": 0.1},
                                           "temp_c": {"table": "input", "address": 3, "scale": 0.1, "signed": true}}}}}
    "value" is a call argument name or a constant. The register holds value / scale (so scale 0.1
    stores 12.5 as 125); reads multiply by scale. "words": 2 uses two registers (32 bit, high word
    first). A function can list several writes: {"writes": [{...}, {...}]}. Serial (RTU) devices
    work through a Modbus TCP gateway.
    """
    def __init__(self, host, port=502, unit=1, functions=None, timeout_s=3):
        self.addr, self.unit, self.timeout = (host, int(port)), int(unit), float(timeout_s)
        self.where = f"{host}:{port}"
        self.functions = dict(functions or {})
        self.sock, self.tid = None, 0
        self.lock = threading.Lock()

    def close(self):
        if self.sock is not None:
            self.sock.close()
        self.sock = None

    def _request(self, pdu):
        if self.sock is None:
            self.sock = socket.create_connection(self.addr, timeout=self.timeout)
        self.tid = (self.tid + 1) & 0xFFFF
        self.sock.sendall(struct.pack(">HHHB", self.tid, 0, len(pdu) + 1, self.unit) + pdu)
        head = self._recv(7)
        tid, _, length, _ = struct.unpack(">HHHB", head)
        body = self._recv(length - 1)
        if tid != self.tid:
            raise OSError("reply out of order")
        if body[0] & 0x80:
            code = body[1] if len(body) > 1 else 0
            raise DeviceCallError(f"Modbus exception {code} ({_MB_ERR.get(code, 'unknown')})")
        return body

    def _recv(self, n):
        data = b""
        while len(data) < n:
            chunk = self.sock.recv(n - len(data))
            if not chunk:
                raise OSError("connection closed")
            data += chunk
        return data

    def _write(self, w, args, name):
        table, addr = w.get("write"), int(w["address"])
        v = _arg(w.get("value"), args, name)
        if table == "coil":
            self._request(struct.pack(">BHH", 5, addr, 0xFF00 if v else 0))
            return
        if table != "holding":
            raise DeviceCallError(f"{name}: can only write a coil or a holding register, not {table!r}")
        raw = int(round(float(v) / float(w.get("scale", 1))))
        words = int(w.get("words", 1))
        lo, hi = (-(1 << (16 * words - 1)), (1 << (16 * words)) - 1)
        if not lo <= raw <= hi:
            raise DeviceCallError(f"{name}: {v} does not fit in {words} register(s)")
        raw &= (1 << (16 * words)) - 1
        if words == 1:
            self._request(struct.pack(">BHH", 6, addr, raw))
        else:
            regs = [(raw >> (16 * (words - 1 - i))) & 0xFFFF for i in range(words)]
            self._request(struct.pack(">BHHB", 16, addr, words, 2 * words) + struct.pack(f">{words}H", *regs))

    def _read(self, r):
        table, addr, words = r.get("table", "holding"), int(r["address"]), int(r.get("words", 1))
        fc = _MB_READ.get(table)
        if fc is None:
            raise DeviceCallError(f"unknown Modbus table {table!r}")
        body = self._request(struct.pack(">BHH", fc, addr, 1 if fc in (1, 2) else words))
        if fc in (1, 2):
            return bool(body[2] & 1)
        raw = 0
        for (reg,) in struct.iter_unpack(">H", body[2:2 + 2 * words]):
            raw = (raw << 16) | reg
        if r.get("signed") and raw >= 1 << (16 * words - 1):
            raw -= 1 << (16 * words)
        scale = r.get("scale", 1)
        v = raw * scale
        return int(v) if isinstance(scale, int) else round(v, 6)

    def call(self, name, args):
        f = self.functions.get(name)
        if f is None:
            raise DeviceCallError(f"no Modbus mapping for {name} in device.json")
        with self.lock:
            try:
                if "read" in f:
                    return {k: self._read(r) for k, r in f["read"].items()}
                for w in f.get("writes") or [f]:
                    self._write(w, args, name)
                return "ok"
            except (OSError, struct.error, IndexError) as e:
                self.close()
                raise DeviceCallError(f"could not talk to {self.where}: {e}")
            except (ValueError, TypeError, OverflowError) as e:  # a value that cannot be written (NaN, text)
                raise DeviceCallError(f"{name}: cannot write that value ({e})")


def _crc16(data):
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


class ModbusRtuAdapter(ModbusAdapter):
    """Modbus RTU over a serial line (RS-485 or RS-232), with the same "functions" as ModbusAdapter.

    "adapter": {"type": "modbus-rtu", "port": "/dev/ttyUSB0", "baud": 9600, "parity": "E", "stopbits": 1,
                "unit": 1, "timeout_s": 1, "rs485": "kernel", "functions": {...}}
    "rs485" is only for boards whose transceiver must be told when to transmit (see _LineIO).
    Most devices use 9600 or 19200 baud, 8 data bits, even parity (the Modbus default) or none.
    Each request waits for the reply and checks its CRC. "port" can be "tcp://host:port" for a
    gateway that passes RTU frames through unchanged.
    """
    def __init__(self, port, baud=9600, parity="E", stopbits=1, unit=1, functions=None, timeout_s=1, rs485=None):
        super().__init__(port, 0, unit, functions, timeout_s)
        self.io = _LineIO(port, baud, float(timeout_s), parity, stopbits, rs485)
        self.where = port
        # 3.5 characters of silence between frames (fixed at 1.75 ms above 19200 baud)
        self.gap = 0.00175 if int(baud) > 19200 else 3.5 * 11 / int(baud)
        self.last = 0.0

    def close(self):
        self.io.close()

    def _request(self, pdu):
        self.io.open()
        self.io.drain()
        wait = self.last + self.gap - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        frame = bytes([self.unit]) + pdu
        self.io.write(frame + struct.pack("<H", _crc16(frame)))
        deadline = time.monotonic() + self.timeout
        try:
            head = self.io.read_exact(2, deadline)
            if head is None:
                raise DeviceCallError(f"no reply from unit {self.unit} within {self.timeout:g} s")
            fc = head[1]
            if fc & 0x80:
                rest = self.io.read_exact(3, deadline)
            elif fc in (1, 2, 3, 4):
                count = self.io.read_exact(1, deadline)
                rest = count and count + (self.io.read_exact(count[0] + 2, deadline) or b"")
                if rest and len(rest) < count[0] + 3:
                    rest = None
            else:
                rest = self.io.read_exact(6, deadline)
            if not rest:
                raise DeviceCallError(f"reply from unit {self.unit} was cut off")
        finally:
            self.last = time.monotonic()
        reply = head + rest
        if struct.unpack("<H", reply[-2:])[0] != _crc16(reply[:-2]):
            raise DeviceCallError(f"reply from unit {self.unit} failed its checksum (wiring, baud or parity?)")
        if reply[0] != self.unit or (fc & 0x7F) != pdu[0]:
            raise DeviceCallError(f"reply from the wrong unit or function (unit {reply[0]}, function {fc})")
        body = reply[1:-2]
        if body[0] & 0x80:
            code = body[1]
            raise DeviceCallError(f"Modbus exception {code} ({_MB_ERR.get(code, 'unknown')})")
        return body


def _vlen(n):
    out = b""
    while True:
        b, n = n % 128, n // 128
        out += bytes([b | (0x80 if n else 0)])
        if not n:
            return out


def _mstr(v):
    v = v if isinstance(v, bytes) else str(v).encode()
    return struct.pack(">H", len(v)) + v


def _parse_value(raw):
    """An MQTT payload as a status value: JSON when it is JSON, on/off/true/false as booleans, else text."""
    text = raw.decode("utf-8", "replace").strip()
    low = text.lower()
    if low in ("on", "true", "open", "yes"):
        return True
    if low in ("off", "false", "closed", "no"):
        return False
    try:
        return json.loads(text)
    except ValueError:
        return text


_TEMPLATE = re.compile(r"\{(\w+)\}")


class MqttAdapter(_NoReset):
    """An MQTT broker, MQTT 3.1.1 over TCP or TLS, standard library only.

    "adapter": {"type": "mqtt", "host": "192.168.1.20", "port": 1883, "tls": false,
                "username": "korvena", "password_env": "MQTT_PASSWORD", "timeout_s": 5, "stale_s": 120,
                "status": {"topic": "garden/status",                  JSON object, merged into the status
                           "fields": {"tank_l": "garden/tank/level",  one value per topic
                                      "pump_on": "garden/pump/state",
                                      "temp_c": {"topic": "garden/env", "key": "temperature", "scale": 1}}},
                "functions": {
                  "water_zone": {"topic": "garden/valve/{zone}/set", "payload": "ON", "qos": 1,
                                 "confirm": {"topic": "garden/valve/{zone}/state", "equals": true}},
                  "set_speed":  {"topic": "drive/speed/set", "payload": {"rpm": "{rpm}"}},
                  "read_temp":  {"read": "garden/env"}}}
    The status function returns the latest value of each status topic (retained messages count, so a
    device that only publishes on change works). Payloads that are JSON are read as JSON; ON/OFF,
    true/false and open/closed become true/false. "{arg}" in a topic or payload is the call's
    argument ("{rpm}" on its own keeps the number's type); with no "payload" the arguments are sent as
    JSON. Arguments put into a topic may not contain "/", "+" or "#". "confirm" waits for the machine
    to report the change (equals may use "{arg}" too) and fails the call if it does not, so the AI
    is never told an action worked when the machine did not do it. "stale_s" makes the status fail
    when a field has not been updated for that long. Passwords come from the environment
    ("password_env"), never from device.json.
    """
    def __init__(self, host, port=None, status=None, functions=None, status_function=None, username=None,
                 password_env=None, tls=False, ca_file=None, client_id=None, keepalive_s=30, timeout_s=5, stale_s=None):
        self.host, self.tls = host, bool(tls)
        self.port = int(port or (8883 if self.tls else 1883))
        self.where = f"{host}:{self.port}"
        self.ca_file, self.username = ca_file, username
        self.password = os.environ.get(password_env) if password_env else None
        if password_env and self.password is None:
            raise ValueError(f"MQTT password: set the environment variable {password_env}")
        self.client_id = client_id or f"korvena-{socket.gethostname()[:20]}-{os.getpid()}"
        self.keepalive, self.timeout = int(keepalive_s), float(timeout_s)
        self.stale_s = None if stale_s is None else float(stale_s)
        st = status or {}
        self.status_topic = st.get("topic")
        self.fields = {}
        for k, v in (st.get("fields") or {}).items():
            self.fields[k] = {"topic": v} if isinstance(v, str) else dict(v)
        self.functions = dict(functions or {})
        self.status_function = status_function
        topics = set(self.fields[k]["topic"] for k in self.fields) | ({self.status_topic} if self.status_topic else set())
        for f in self.functions.values():
            if isinstance(f.get("read"), str):
                topics.add(f["read"])
        for t in topics:
            if any(c in t for c in "+#"):
                raise ValueError(f"MQTT status topics must be exact (no + or #): {t}")
        self.topics = sorted(topics)
        self.values = {}            # topic -> (time, raw payload)
        self.cond = threading.Condition()
        self.send_lock = threading.Lock()
        self.acks, self.pid = {}, 0
        self.sock, self.connected, self.error = None, False, None
        self.extra = set()          # confirm topics subscribed on demand
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name="korvena-mqtt")
        self._thread.start()

    # ---- connection ----
    def _open(self):
        s = socket.create_connection((self.host, self.port), timeout=self.timeout)
        if self.tls:
            import ssl
            ctx = ssl.create_default_context(cafile=self.ca_file)
            s = ctx.wrap_socket(s, server_hostname=self.host)
        flags = 0x02 | (0x80 if self.username else 0) | (0x40 if self.password is not None else 0)
        body = _mstr("MQTT") + bytes([4, flags]) + struct.pack(">H", self.keepalive) + _mstr(self.client_id)
        if self.username:
            body += _mstr(self.username)
        if self.password is not None:
            body += _mstr(self.password)
        s.sendall(b"\x10" + _vlen(len(body)) + body)
        self.sock = s
        kind, data = self._read_packet()
        if kind != 2 or len(data) < 2:
            raise OSError("broker did not answer CONNECT")
        if data[1]:
            raise ConnectionRefusedError({1: "protocol version refused", 2: "client id refused", 3: "broker unavailable",
                                          4: "wrong username or password", 5: "not authorised"}.get(data[1], f"refused ({data[1]})"))
        self._subscribe(self.topics + sorted(self.extra))

    def _subscribe(self, topics):
        if not topics:
            return
        self.pid = self.pid % 65535 + 1
        body = struct.pack(">H", self.pid) + b"".join(_mstr(t) + b"\x00" for t in topics)
        self._send(b"\x82" + _vlen(len(body)) + body)

    def _send(self, data):
        with self.send_lock:
            if self.sock is None:
                raise OSError("not connected")
            self.sock.sendall(data)

    def _recv(self, n):
        data = b""
        while len(data) < n:
            chunk = self.sock.recv(n - len(data))
            if not chunk:
                raise OSError("connection closed by the broker")
            data += chunk
        return data

    def _remaining(self):
        n, mult = 0, 1
        for _ in range(4):
            b = self._recv(1)[0]
            n += (b & 0x7F) * mult
            mult *= 128
            if not b & 0x80:
                break
        return n

    def _read_packet(self):
        head = self._recv(1)[0]
        n = self._remaining()
        return head >> 4, self._recv(n) if n else b""

    def _run(self):
        delay = 1
        while not self._stop.is_set():
            try:
                self._open()
                with self.cond:
                    self.connected, self.error = True, None
                    self.cond.notify_all()
                delay, last_ping = 1, time.monotonic()
                self.sock.settimeout(1)
                while not self._stop.is_set():
                    if time.monotonic() - last_ping > self.keepalive / 2:
                        self._send(b"\xc0\x00")
                        last_ping = time.monotonic()
                    try:
                        head = self.sock.recv(1)
                    except socket.timeout:
                        continue
                    if not head:
                        raise OSError("connection closed by the broker")
                    self.sock.settimeout(self.timeout)
                    self._handle(head[0])
                    self.sock.settimeout(1)
            except (OSError, ValueError, struct.error) as e:
                with self.cond:
                    self.connected, self.error = False, f"{type(e).__name__}: {e}"
                    self.cond.notify_all()
                if self.sock is not None:
                    try:
                        self.sock.close()
                    except OSError:
                        pass
                    self.sock = None
                self._stop.wait(delay)
                delay = min(delay * 2, 30)

    def _handle(self, head):
        n = self._remaining()
        data = self._recv(n) if n else b""
        kind = head >> 4
        if kind == 3:  # PUBLISH
            tlen = struct.unpack(">H", data[:2])[0]
            topic = data[2:2 + tlen].decode("utf-8", "replace")
            rest = data[2 + tlen:]
            qos = (head >> 1) & 3
            if qos:
                pid, rest = rest[:2], rest[2:]
                self._send((b"\x40\x02" if qos == 1 else b"\x50\x02") + pid)
            with self.cond:
                self.values[topic] = (time.monotonic(), rest)
                self.cond.notify_all()
        elif kind == 4:  # PUBACK
            pid = struct.unpack(">H", data[:2])[0]
            with self.cond:
                self.acks[pid] = True
                self.cond.notify_all()

    def _wait_connected(self):
        with self.cond:
            if not self.cond.wait_for(lambda: self.connected, self.timeout):
                raise DeviceCallError(f"could not reach the MQTT broker at {self.where}: {self.error or 'no answer'}")

    def close(self):
        self._stop.set()
        try:
            self._send(b"\xe0\x00")
        except OSError:
            pass
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
        self._thread.join(timeout=3)

    # ---- reading ----
    def _value(self, topic, key=None, scale=None):
        got = self.values.get(topic)
        if got is None:
            return None, None
        v = _parse_value(got[1])
        if key:
            for part in key.split("."):
                v = v.get(part) if isinstance(v, dict) else None
        if scale is not None and isinstance(v, (int, float)) and not isinstance(v, bool):
            v = round(v * float(scale), 6)
        return got[0], v

    def status(self):
        self._wait_connected()
        with self.cond:
            self.cond.wait_for(lambda: all(t in self.values for t in self.topics), self.timeout)
            out, missing, stale, now = {}, [], [], time.monotonic()
            if self.status_topic:
                t, v = self._value(self.status_topic)
                if t is None:
                    missing.append(self.status_topic)
                elif isinstance(v, dict):
                    out.update(v)
                if t is not None and self.stale_s and now - t > self.stale_s:
                    stale.append(self.status_topic)
            for k, f in self.fields.items():
                t, v = self._value(f["topic"], f.get("key"), f.get("scale"))
                if t is None:
                    missing.append(f["topic"])
                    continue
                out[k] = v
                if self.stale_s and now - t > self.stale_s:
                    stale.append(f["topic"])
        if stale:
            raise DeviceCallError(f"no fresh status for over {self.stale_s:g} s on: {', '.join(stale)}")
        if missing and not out:
            raise DeviceCallError(f"no status received yet on: {', '.join(missing)}")
        return out

    # ---- acting ----
    @staticmethod
    def _fill(tpl, args, name, topic=False):
        if isinstance(tpl, dict):
            return {k: MqttAdapter._fill(v, args, name) for k, v in tpl.items()}
        if isinstance(tpl, list):
            return [MqttAdapter._fill(v, args, name) for v in tpl]
        if not isinstance(tpl, str):
            return tpl
        whole = _TEMPLATE.fullmatch(tpl)
        if whole and not topic:
            return _arg(whole.group(1), args, name)

        def sub(m):
            v = _arg(m.group(1), args, name)
            v = json.dumps(v) if isinstance(v, (bool, dict, list)) or v is None else str(v)
            if topic and (not v or any(c in v for c in "/+#\x00")):
                raise DeviceCallError(f"{name}: {m.group(1)}={v!r} cannot go into an MQTT topic")
            return v
        return _TEMPLATE.sub(sub, tpl)

    def _publish(self, topic, payload, qos, retain):
        data = payload if isinstance(payload, bytes) else (
            payload.encode() if isinstance(payload, str) else json.dumps(payload).encode())
        body = _mstr(topic)
        if qos:
            with self.cond:
                self.pid = self.pid % 65535 + 1
                pid = self.pid
                self.acks.pop(pid, None)
            body += struct.pack(">H", pid)
        body += data
        self._send(bytes([0x30 | (qos << 1) | (1 if retain else 0)]) + _vlen(len(body)) + body)
        if qos:
            with self.cond:
                if not self.cond.wait_for(lambda: self.acks.pop(pid, False), self.timeout):
                    raise DeviceCallError(f"the broker did not confirm the message on {topic}")

    def call(self, name, args):
        f = self.functions.get(name)
        if f is None:
            if name == self.status_function and (self.fields or self.status_topic):
                return self.status()
            raise DeviceCallError(f"no MQTT mapping for {name} in device.json")
        if "read" in f:
            self._wait_connected()
            with self.cond:
                self.cond.wait_for(lambda: f["read"] in self.values, self.timeout)
                t, v = self._value(f["read"], f.get("key"), f.get("scale"))
            if t is None:
                raise DeviceCallError(f"nothing received yet on {f['read']}")
            return v
        topic = self._fill(f["topic"], args, name, topic=True)
        payload = self._fill(f["payload"], args, name) if "payload" in f else dict(args)
        qos = int(f.get("qos", 1))
        if qos not in (0, 1):
            raise DeviceCallError(f"{name}: qos 0 or 1 only")
        confirm = f.get("confirm")
        self._wait_connected()
        try:
            if confirm:
                ctopic = self._fill(confirm["topic"], args, name, topic=True)
                if ctopic not in self.topics and ctopic not in self.extra:
                    self.extra.add(ctopic)
                    self._subscribe([ctopic])
                want = self._fill(confirm.get("equals"), args, name) if "equals" in confirm else None
                with self.cond:
                    before = self.values.get(ctopic, (0, None))[0]
            self._publish(topic, payload, qos, bool(f.get("retain")))
            if confirm:
                def done():
                    got = self.values.get(ctopic)
                    if got is None or (got[0] <= before and want is None):
                        return False
                    v = self._value(ctopic, confirm.get("key"))[1]
                    return want is None or v == want or str(v).lower() == str(want).lower()
                with self.cond:
                    if not self.cond.wait_for(done, float(confirm.get("timeout_s", self.timeout))):
                        got = self._value(ctopic, confirm.get("key"))[1]
                        raise DeviceCallError(f"sent, but the machine did not confirm on {ctopic} "
                                              f"(wanted {want!r}, last value {got!r})")
        except OSError as e:
            raise DeviceCallError(f"could not talk to the MQTT broker at {self.where}: {e}")
        return "ok"


CAN_EFF_FLAG, CAN_RTR_FLAG, CAN_ERR_FLAG = 0x80000000, 0x40000000, 0x20000000
_CAN_FRAME = struct.Struct("=IB3x8s")


def _can_id(v):
    n = int(v, 0) if isinstance(v, str) else int(v)
    if not 0 <= n <= 0x1FFFFFFF:
        raise ValueError(f"CAN id {v} out of range")
    return n


class CanAdapter(_NoReset):
    """CAN bus through Linux SocketCAN (a Pi CAN HAT such as an MCP2515 board, or a USB adapter like
    CANable). Bring the interface up first: `sudo ip link set can0 up type can bitrate 500000`.

    "adapter": {"type": "can", "interface": "can0", "timeout_s": 2, "stale_s": 1,
                "status": {"0x181": {"rpm":     {"byte": 0, "bytes": 2, "scale": 0.1},
                                     "running": {"byte": 2, "bit": 0},
                                     "temp_c":  {"byte": 3, "signed": true}}},
                "functions": {
                  "set_speed": {"id": "0x201", "data": [{"value": "rpm", "bytes": 2, "scale": 0.1}, 1]},
                  "start":     {"id": "0x200", "data": [1],
                                "confirm": {"id": "0x181", "field": "running", "equals": true, "timeout_s": 1}},
                  "stop":      {"id": "0x200", "data": [0]}}}
    Status: the last frame seen with each id, decoded field by field ("byte" offset, "bytes" 1 to 8,
    "order" "little" (default, as in CANopen and J1939) or "big", "signed", "scale", "offset"; or a
    single "bit", or "bits" wide from "bit"). Functions send one frame: each "data" item is a constant
    byte or {"value": argument name or constant, "bytes", "order", "signed", "scale", "offset"};
    ids above 0x7FF (or "extended": true) are 29-bit. "confirm" waits for the machine to report the
    change, so a command the machine ignored fails instead of being reported as done. "stale_s" fails
    the status when a status frame stops arriving (a cable pulled, a controller off).
    """
    def __init__(self, interface="can0", status=None, functions=None, status_function=None, timeout_s=2,
                 stale_s=None, sock=None):
        self.where = interface
        self.timeout = float(timeout_s)
        self.stale_s = None if stale_s is None else float(stale_s)
        self.status_map = {_can_id(k): dict(v) for k, v in (status or {}).items()}
        self.functions = dict(functions or {})
        self.status_function = status_function
        if sock is None:
            if not hasattr(socket, "AF_CAN"):
                raise ValueError("the CAN adapter needs Linux SocketCAN (a Raspberry Pi with a CAN HAT or a USB CAN adapter)")
            sock = socket.socket(socket.AF_CAN, socket.SOCK_RAW, socket.CAN_RAW)
            sock.bind((interface,))
        self.sock = sock
        self.sock.settimeout(0.5)
        self.frames = {}        # id -> (time, data)
        self.cond = threading.Condition()
        self.error = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name="korvena-can")
        self._thread.start()

    def _run(self):
        while not self._stop.is_set():
            try:
                raw = self.sock.recv(_CAN_FRAME.size)
            except socket.timeout:
                continue
            except OSError as e:
                with self.cond:
                    self.error = str(e)
                    self.cond.notify_all()
                if self._stop.wait(1):
                    return
                continue
            if len(raw) < _CAN_FRAME.size:
                continue
            cid, dlc, data = _CAN_FRAME.unpack(raw)
            if cid & (CAN_ERR_FLAG | CAN_RTR_FLAG):
                continue
            with self.cond:
                self.frames[cid & 0x1FFFFFFF] = (time.monotonic(), data[:min(dlc, 8)])
                self.cond.notify_all()

    def close(self):
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2)

    @staticmethod
    def _decode(data, f):
        if "bit" in f:
            byte, bit = int(f.get("byte", 0)), int(f["bit"])
            width = int(f.get("bits", 1))
            word = int.from_bytes(data[byte:byte + 4].ljust(4, b"\x00"), "little")
            v = (word >> bit) & ((1 << width) - 1)
            return bool(v) if width == 1 else v
        start, n = int(f.get("byte", 0)), int(f.get("bytes", 1))
        chunk = data[start:start + n]
        if len(chunk) < n:
            raise DeviceCallError(f"CAN frame too short for a field at byte {start} ({len(data)} bytes)")
        v = int.from_bytes(chunk, f.get("order", "little"), signed=bool(f.get("signed")))
        scale, offset = f.get("scale", 1), f.get("offset", 0)
        v = v * scale + offset
        return v if isinstance(scale, int) and isinstance(offset, int) else round(v, 6)

    def _encode(self, items, args, name):
        out = b""
        for it in items:
            if not isinstance(it, dict):
                out += bytes([int(_arg(it, args, name)) & 0xFF])
                continue
            v = _arg(it.get("value"), args, name)
            n, signed = int(it.get("bytes", 1)), bool(it.get("signed"))
            raw = int(round((float(v) - float(it.get("offset", 0))) / float(it.get("scale", 1))))
            try:
                out += raw.to_bytes(n, it.get("order", "little"), signed=signed)
            except OverflowError:
                raise DeviceCallError(f"{name}: {v} does not fit in {n} byte(s)")
        if len(out) > 8:
            raise DeviceCallError(f"{name}: a CAN frame holds 8 bytes, this one has {len(out)}")
        return out

    def _send(self, cid, data, extended):
        if extended or cid > 0x7FF:
            cid |= CAN_EFF_FLAG
        try:
            self.sock.send(_CAN_FRAME.pack(cid, len(data), data.ljust(8, b"\x00")))
        except OSError as e:
            raise DeviceCallError(f"could not send on {self.where}: {e}")

    def status(self):
        with self.cond:
            self.cond.wait_for(lambda: all(i in self.frames for i in self.status_map), self.timeout)
            now, out, missing, stale = time.monotonic(), {}, [], []
            for cid, fields in self.status_map.items():
                got = self.frames.get(cid)
                if got is None:
                    missing.append(hex(cid))
                    continue
                if self.stale_s and now - got[0] > self.stale_s:
                    stale.append(hex(cid))
                for k, f in fields.items():
                    out[k] = self._decode(got[1], f)
        if stale:
            raise DeviceCallError(f"no CAN frame for over {self.stale_s:g} s from id {', '.join(stale)} on {self.where}")
        if missing:
            raise DeviceCallError(f"no CAN frame received yet from id {', '.join(missing)} on {self.where}"
                                  + (f" ({self.error})" if self.error else ""))
        return out

    def call(self, name, args):
        f = self.functions.get(name)
        if f is None:
            if name == self.status_function and self.status_map:
                return self.status()
            raise DeviceCallError(f"no CAN mapping for {name} in device.json")
        cid = _can_id(f["id"])
        try:
            data = self._encode(f.get("data") or [], args, name)
        except (ValueError, TypeError) as e:  # NaN or text where a number goes
            raise DeviceCallError(f"{name}: cannot send that value ({e})")
        c = f.get("confirm")
        if c:
            ccid = _can_id(c["id"])
            field = self.status_map.get(ccid, {}).get(c["field"]) or c.get("decode")
            if field is None:
                raise DeviceCallError(f"{name}: confirm field {c['field']!r} is not in the status of id {c['id']}")
            want = _arg(c["equals"], args, name) if isinstance(c.get("equals"), str) else c.get("equals")
            with self.cond:
                before = self.frames.get(ccid, (0, b""))[0]
        self._send(cid, data, bool(f.get("extended")))
        if c:
            def done():
                got = self.frames.get(ccid)
                return got is not None and got[0] > before and self._decode(got[1], field) == want
            with self.cond:
                if not self.cond.wait_for(done, float(c.get("timeout_s", self.timeout))):
                    got = self.frames.get(ccid)
                    last = self._decode(got[1], field) if got else None
                    raise DeviceCallError(f"sent, but the machine did not confirm (wanted {c['field']}={want!r}, "
                                          f"last {last!r})")
        return "ok"


class _WebSocket:
    """A minimal WebSocket client (RFC 6455): text frames, ping/pong, close. ws:// and wss://."""
    GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

    def __init__(self, url, timeout):
        import base64
        import hashlib
        import urllib.parse
        u = urllib.parse.urlsplit(url)
        if u.scheme not in ("ws", "wss"):
            raise ValueError("rosbridge url must start with ws:// or wss://")
        port = u.port or (443 if u.scheme == "wss" else 80)
        s = socket.create_connection((u.hostname, port), timeout=timeout)
        if u.scheme == "wss":
            import ssl
            s = ssl.create_default_context().wrap_socket(s, server_hostname=u.hostname)
        key = base64.b64encode(os.urandom(16)).decode()
        path = (u.path or "/") + (f"?{u.query}" if u.query else "")
        s.sendall((f"GET {path} HTTP/1.1\r\nHost: {u.hostname}:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                   f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = s.recv(1024)
            if not chunk:
                raise OSError("connection closed during the WebSocket handshake")
            head += chunk
            if len(head) > 16384:
                raise OSError("WebSocket handshake too long")
        head, self.buf = head.split(b"\r\n\r\n", 1)
        lines = head.decode("latin-1").split("\r\n")
        if " 101 " not in lines[0] + " ":
            raise OSError(f"rosbridge refused the WebSocket: {lines[0]}")
        want = base64.b64encode(hashlib.sha1((key + self.GUID).encode()).digest()).decode()
        hdrs = {ln.split(":", 1)[0].strip().lower(): ln.split(":", 1)[1].strip() for ln in lines[1:] if ":" in ln}
        if hdrs.get("sec-websocket-accept") != want:
            raise OSError("bad WebSocket handshake answer")
        self.sock = s
        self.lock = threading.Lock()

    def _recv(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise OSError("connection closed")
            self.buf += chunk
        data, self.buf = self.buf[:n], self.buf[n:]
        return data

    def _frame(self, opcode, payload):
        n = len(payload)
        head = bytes([0x80 | opcode])
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 65536:
            head += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", n)
        mask = os.urandom(4)
        with self.lock:
            self.sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def send(self, text):
        self._frame(1, text.encode())

    def recv(self):
        """The next text message (pings are answered here). Raises OSError when the server closes."""
        parts = []
        while True:
            b0, b1 = self._recv(2)
            n = b1 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._recv(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._recv(8))[0]
            if n > 64 * 1024 * 1024:
                raise OSError("WebSocket message too large")
            mask = self._recv(4) if b1 & 0x80 else None
            data = self._recv(n)
            if mask:
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            op = b0 & 0x0F
            if op == 9:
                self._frame(10, data)
                continue
            if op == 8:
                raise OSError("rosbridge closed the connection")
            if op in (0, 1, 2):
                parts.append(data)
                if b0 & 0x80:
                    return b"".join(parts).decode("utf-8", "replace")

    def close(self):
        try:
            self._frame(8, b"")
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


def _path(v, path):
    for part in str(path).split(".") if path else ():
        if isinstance(v, dict):
            v = v.get(part)
        elif isinstance(v, list) and part.lstrip("-").isdigit() and -len(v) <= int(part) < len(v):
            v = v[int(part)]
        else:
            return None
    return v


class Ros2Adapter(_NoReset):
    """A ROS 2 (or ROS 1) robot through rosbridge (`ros2 launch rosbridge_server rosbridge_websocket_launch.xml`).
    Standard library only: no ROS install is needed on the board that runs Korvena.

    "adapter": {"type": "ros2", "url": "ws://192.168.1.30:9090", "timeout_s": 5, "stale_s": 5,
                "status": {"battery_pct": {"topic": "/battery_state", "type": "sensor_msgs/msg/BatteryState",
                                           "path": "percentage", "scale": 100},
                           "x_m": {"topic": "/odom", "type": "nav_msgs/msg/Odometry", "path": "pose.pose.position.x"}},
                "functions": {
                  "drive": {"topic": "/cmd_vel", "type": "geometry_msgs/msg/Twist",
                            "msg": {"linear": {"x": "{speed}"}, "angular": {"z": "{turn}"}}},
                  "dock":  {"service": "/dock", "type": "std_srvs/srv/Trigger", "args": {}}}}
    Status: the latest message on each topic (throttled to "throttle_ms", default 100), a field picked
    by "path" ("ranges.0" picks a list item). Functions publish one message ("{arg}" fills in the
    call's arguments, typed) or call a service and wait for its answer; a service that answers
    success: false fails the call with its message. "stale_s" fails the status when a topic stops.
    """
    def __init__(self, url, status=None, functions=None, status_function=None, timeout_s=5, stale_s=None, throttle_ms=100):
        if not str(url).startswith(("ws://", "wss://")):
            raise ValueError("rosbridge url must start with ws:// or wss:// (rosbridge listens on port 9090 by default)")
        self.url, self.where = url, url
        self.timeout = float(timeout_s)
        self.stale_s = None if stale_s is None else float(stale_s)
        self.status_map = {k: dict(v) for k, v in (status or {}).items()}
        self.functions = dict(functions or {})
        self.status_function = status_function
        self.throttle = int(throttle_ms)
        self.topics = {}
        for f in self.status_map.values():
            self.topics[f["topic"]] = f.get("type")
        self.msgs, self.replies = {}, {}
        self.cond = threading.Condition()
        self.ws, self.connected, self.error = None, False, None
        self.advertised, self.n = set(), 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name="korvena-ros2")
        self._thread.start()

    def _run(self):
        delay = 1
        while not self._stop.is_set():
            try:
                ws = _WebSocket(self.url, self.timeout)
                ws.sock.settimeout(None)
                self.advertised = set()
                for t, typ in self.topics.items():
                    ws.send(json.dumps({"op": "subscribe", "topic": t, **({"type": typ} if typ else {}),
                                        "throttle_rate": self.throttle, "queue_length": 1}))
                with self.cond:
                    self.ws, self.connected, self.error = ws, True, None
                    self.cond.notify_all()
                delay = 1
                while not self._stop.is_set():
                    m = json.loads(ws.recv())
                    with self.cond:
                        if m.get("op") == "publish":
                            self.msgs[m.get("topic")] = (time.monotonic(), m.get("msg"))
                        elif m.get("op") == "service_response":
                            self.replies[m.get("id")] = m
                        elif m.get("op") == "status" and m.get("level") == "error":
                            self.error = str(m.get("msg"))[:300]
                        self.cond.notify_all()
            except (OSError, ValueError) as e:
                with self.cond:
                    self.connected = False
                    self.error = self.error or f"{type(e).__name__}: {e}"
                    self.cond.notify_all()
                if self.ws is not None:
                    self.ws.close()
                    self.ws = None
                self._stop.wait(delay)
                delay = min(delay * 2, 30)

    def close(self):
        self._stop.set()
        if self.ws is not None:
            self.ws.close()
        self._thread.join(timeout=3)

    def _ws(self):
        with self.cond:
            if not self.cond.wait_for(lambda: self.connected, self.timeout):
                raise DeviceCallError(f"could not reach rosbridge at {self.url}: {self.error or 'no answer'}")
            return self.ws

    def status(self):
        self._ws()
        with self.cond:
            self.cond.wait_for(lambda: all(t in self.msgs for t in self.topics), self.timeout)
            now, out, missing, stale = time.monotonic(), {}, [], []
            for k, f in self.status_map.items():
                got = self.msgs.get(f["topic"])
                if got is None:
                    missing.append(f["topic"])
                    continue
                if self.stale_s and now - got[0] > self.stale_s:
                    stale.append(f["topic"])
                v = _path(got[1], f.get("path"))
                if f.get("scale") is not None and isinstance(v, (int, float)) and not isinstance(v, bool):
                    v = round(v * float(f["scale"]), 6)
                out[k] = v
        if stale:
            raise DeviceCallError(f"no message for over {self.stale_s:g} s on: {', '.join(sorted(set(stale)))}")
        if missing:
            raise DeviceCallError(f"no message received yet on: {', '.join(sorted(set(missing)))}")
        return out

    def call(self, name, args):
        f = self.functions.get(name)
        if f is None:
            if name == self.status_function and self.status_map:
                return self.status()
            raise DeviceCallError(f"no ROS mapping for {name} in device.json")
        ws = self._ws()
        try:
            if "topic" in f:
                t = f["topic"]
                if t not in self.advertised:
                    ws.send(json.dumps({"op": "advertise", "topic": t, "type": f["type"]}))
                    self.advertised.add(t)
                ws.send(json.dumps({"op": "publish", "topic": t, "msg": MqttAdapter._fill(f.get("msg") or {}, args, name)}))
                return "ok"
            with self.cond:
                self.n += 1
                rid = f"korvena-{self.n}"
            ws.send(json.dumps({"op": "call_service", "service": f["service"], "id": rid,
                                **({"type": f["type"]} if f.get("type") else {}),
                                "args": MqttAdapter._fill(f.get("args") or {}, args, name)}))
        except OSError as e:
            raise DeviceCallError(f"could not talk to rosbridge at {self.url}: {e}")
        with self.cond:
            if not self.cond.wait_for(lambda: rid in self.replies, float(f.get("timeout_s", self.timeout))):
                raise DeviceCallError(f"{f['service']} did not answer within {f.get('timeout_s', self.timeout)} s")
            r = self.replies.pop(rid)
        values = r.get("values")
        if r.get("result") is False:
            raise DeviceCallError(f"{f['service']} failed: {values}")
        if isinstance(values, dict) and values.get("success") is False:
            raise DeviceCallError(f"{f['service']} said no: {values.get('message') or 'no reason given'}")
        return values if values not in (None, {}) else "ok"


def make_adapter(device, key="adapter"):
    """The adapter for `key`, with derived readings (derived.py) added to its status when the
    device declares them, for the real machine, the simulator and tests alike."""
    a = _make_outer(device, key)
    if device.spec.get("derived"):
        from .derived import DerivedAdapter
        return DerivedAdapter(device, a)
    return a


def _make_outer(device, key="adapter"):
    """key="test_adapter" gives the simulated device used by `korvena-edge test`.

    A "camera" section (camera.py) adds what a camera reads off gauges and displays to the real
    adapter's status; tests keep their simulated device and never use the camera."""
    a = device.spec.get(key) or ({"type": "python", "module": "handlers.py"} if key == "adapter" else None)
    if key == "adapter" and getattr(device, "base_dir", None):
        from .connect import saved  # connected from the playground (connect.py): replaces device.json's adapter
        a = saved(device) or a
    real = key == "adapter" and a and a.get("type") not in ("sim", "simulated")
    if real and device.spec.get("peers"):
        from .peers import Peers, PeersAdapter
        inner = _make_outer(_WithoutPeers(device), key)
        return PeersAdapter(device, Peers(device.spec["peers"], device.name).start(), inner)
    if key == "adapter" and device.spec.get("camera") and a and a.get("type") not in ("sim", "simulated"):
        from .camera import Camera, CameraAdapter
        cam = Camera(device.spec["camera"]).start()
        inner = None if a.get("type") == "camera" else _make(device, a, key)
        return CameraAdapter(device, cam, inner)
    if a and a.get("type") == "camera":
        raise ValueError("adapter type camera needs a \"camera\" section in device.json")
    return _make(device, a, key)


class _WithoutPeers:
    """The same device seen without its peers, to build the adapter they wrap."""
    def __init__(self, device):
        self._d = device
        self.spec = {k: v for k, v in device.spec.items() if k != "peers"}

    def __getattr__(self, k):
        return getattr(self._d, k)


def _make(device, a, key):
    if a is None:
        raise ValueError("tests need a simulated device: add \"test_adapter\" to device.json "
                         "(tests reset and drive the device, so they never run on the real one)")
    if a.get("type") == "simulated":
        return SimulatedAdapter(device, a.get("status"), a.get("results"))
    if a.get("type") == "sim":  # time-stepped simulator from the "sim" section (sim.py)
        from .sim import SimAdapter
        return SimAdapter(device, a.get("sim") or device.spec.get("sim"), realtime=bool(a.get("realtime")))
    if a.get("type") == "python":
        path = a.get("module", "handlers.py")
        return PythonAdapter(path if os.path.isabs(path) else os.path.join(device.base_dir, path))
    if a.get("type") == "http":
        headers = dict(a.get("headers") or {})
        token_env = a.get("token_env")
        if token_env and os.environ.get(token_env):
            headers["Authorization"] = f"Bearer {os.environ[token_env]}"
        if a.get("api_key"):
            h = a.get("api_key_header") or "Authorization"
            headers[h] = f"Bearer {a['api_key']}" if h.lower() == "authorization" else a["api_key"]
        return HttpAdapter(a["base_url"], headers, a.get("timeout_s", 10), a.get("routes"))
    if a.get("type") == "serial":
        opts = {k: a[k] for k in ("baud", "timeout_s", "ok", "error", "eol", "rs485") if k in a}
        return SerialAdapter(a["port"], commands=a.get("commands"), **opts)
    if a.get("type") == "modbus":
        return ModbusAdapter(a["host"], a.get("port", 502), a.get("unit", 1), a.get("functions"), a.get("timeout_s", 3))
    if a.get("type") == "safety-core":
        from .safety_link import SafetyCoreAdapter
        return SafetyCoreAdapter(device, a.get("port", "auto"), a.get("baud", 115200), a.get("timeout_s", 2))
    if a.get("type") == "opcua":
        from .opcua import OpcUaAdapter
        return OpcUaAdapter(a["url"], a.get("functions"), a.get("timeout_s", 5))
    if a.get("type") == "modbus-rtu":
        opts = {k: a[k] for k in ("baud", "parity", "stopbits", "unit", "timeout_s", "rs485") if k in a}
        return ModbusRtuAdapter(a["port"], functions=a.get("functions"), **opts)
    if a.get("type") == "can":
        opts = {k: a[k] for k in ("status", "functions", "timeout_s", "stale_s") if k in a}
        return CanAdapter(a.get("interface", "can0"), status_function=device.status_function, **opts)
    if a.get("type") in ("ros2", "ros", "rosbridge"):
        opts = {k: a[k] for k in ("status", "functions", "timeout_s", "stale_s", "throttle_ms") if k in a}
        return Ros2Adapter(a["url"], status_function=device.status_function, **opts)
    if a.get("type") == "mavlink":
        from .mavlink import MavlinkAdapter
        opts = {k: a[k] for k in ("functions", "timeout_s", "stale_s", "mission", "cruise_speed_ms", "return_home",
                                  "arrive_m", "sysid", "compid") if k in a}
        return MavlinkAdapter(a.get("url", "tcp:127.0.0.1:5760"), status_function=device.status_function, **opts)
    if a.get("type") == "mqtt":
        opts = {k: a[k] for k in ("port", "status", "functions", "username", "password_env", "tls", "ca_file",
                                  "client_id", "keepalive_s", "timeout_s", "stale_s") if k in a}
        return MqttAdapter(a["host"], status_function=device.status_function, **opts)
    raise ValueError(f"unknown adapter type {a.get('type')!r}")
