# Korvena Edge

An operator model that runs on your machine, offline, and can only act through checks you define.

You describe your machine in one file, `device.json`: its functions, their limits and the rules that must hold before each one runs. Korvena Edge then does three things:
- runs a small open model (through Ollama) on the device;
- checks every function call before it reaches the hardware;
- gives you a web playground on the device to talk to the machine, approve risky actions, hit STOP and read the log of every call.

It starts on boot.

Works with machines (serial, Modbus gateways, Moonraker, ROS bridges) and with software APIs alike. Only the adapter knows what is on the other side.

## What it does not do

- **No vision or motion control.** It works at the level of seconds: setpoints, cycles, diagnostics, questions.
- **Not a safety certification.** Keep your firmware limits and your physical emergency stop. Korvena Edge is an extra layer, not a replacement.


## First run: the Setup list

The playground opens with a Setup list: machine description, licence, AI model, machine connection, safety controller (when used), scenario tests, the STOP button and the fleet check-in. Each line says in plain words what is ready and what to do next. "Run the tests" runs `tests.json` on the simulated machine (`test_adapter`), never on the real one, and the result is kept until device.json or the model changes. The list folds away once everything is done. A full `korvena_edge test` run ticks the same line. Routes: `GET /api/setup`, `POST /api/setup/tests`.

## Connect your machine from the playground

Machines that speak Modbus (TCP over the network, or RTU over RS-485 with a USB adapter) connect without editing files. In the playground press **Connect your machine** (on the Setup list or the simulated-device banner):

1. Enter the machine's address (or pick the serial port) and press **Look for readings**. It only reads: nothing is written. RTU finds the baud rate and parity itself.
2. Have the manual? Open "Have the manual?", paste its Modbus register table (or pick a text file) and press **Fill in from the manual**: each reading and command is matched by name to a register, with its scale and sign, and shows the manual line it came from so you can check it. Your own picks win; commands with several arguments stay for you. This works even before a scan.
3. For each reading the AI knows (from the simulated machine), pick the found value, with a scale (0.1 turns 215 into 21.5) and whether it can be negative. For each command, pick the coil or holding register it writes and the value (an argument name such as `rpm`, or a constant).
4. **Try the readings** (a reading that fails is named, with its register), then **Use the real machine**. It refuses until the emergency stop is connected, halts any running goal, and asks you to press STOP once more on the real machine. A command left unconnected fails closed.

The choice is kept in `<state>/connection.json` and replaces device.json's `adapter` at start-up, so device.json and its signed licence stay as they are; the limits and rules still check every call. **Back to the simulated machine** removes it. Routes: `GET /api/connect`, `POST /api/connect/scan|manual|try|use|disconnect`.

## Install on your hardware

Copy this folder to the device. Your device folder holds `device.json` and `handlers.py`; start from `examples/printer`.

| Hardware | Tested | Model that fits | Notes |
|---|---|---|---|
| Raspberry Pi 5, 8 GB | not yet | `qwen3.5:2b` | Raspberry Pi OS 64-bit (Bookworm). CPU only, so answers take seconds to tens of seconds. The model is loaded and the fixed part of the prompt is cached at boot. |
| NVIDIA Jetson Orin Nano / NX / AGX | not yet | `qwen3.5:2b`, `qwen3.5:4b` on 16 GB+ | JetPack 6. Ollama's installer picks the CUDA build. The recommended target for interactive use. |
| Linux PC, x86_64 or arm64 | not yet | `qwen3.5:4b` with 16 GB+ | Ubuntu 22.04+ or Debian 12+. A GPU is used automatically if Ollama supports it. |
| Mac | development only | any | No installer: install Ollama, then run `python3 -m korvena_edge run` in the unzipped bundle. |

On Raspberry Pi, Jetson and Linux:

```bash
sudo ./install.sh examples/printer
```

The installer:
- detects the board and RAM;
- installs Ollama if it is missing;
- downloads the model named in `device.json`;
- checks that `device.json` is valid and the device answers;
- installs a `korvena-edge` systemd service that starts at boot.

It prints the playground address (`http://<device-ip>:8700`) and an access token.

```bash
sudo ./install.sh --uninstall
```

## On a server with Docker

Software AIs (and machines driven over the network) can run on any Linux server: a cloud server
(AWS, Azure, Google Cloud, DigitalOcean or similar) or your own. With Docker installed, in the
unzipped folder:

```bash
docker compose up -d
docker compose logs korvena    # the playground address and the access token
```

It starts Ollama, loads the model (the bundled fine-tuned one if there is a `model/` folder) and
runs Korvena Edge. The playground listens on 127.0.0.1:8700 only; open it through an SSH tunnel:
`ssh -L 8700:127.0.0.1:8700 you@<server-address>`. State, licence renewals and the call log are
kept in Docker volumes, so `docker compose up -d --build` after an update keeps them. NVIDIA GPU
server: uncomment the `deploy:` block in docker-compose.yml. Without Docker, use
`sudo KORVENA_EDGE_HOST=127.0.0.1 ./install.sh device` instead.

## Try it on your computer

From the unzipped bundle, with Ollama installed:

```
python3 -m korvena_edge run
```

It starts Ollama if needed, downloads the model the first time, picks a free port from 8700 and opens the playground in your browser. If the real machine can't be reached from this computer, it uses the simulated machine from `test_adapter`, and it does not check in with your fleet, so it doesn't use a device licence. Flags: `--simulated`, `--fleet`, `--no-browser`, `--port`, `--model`.

## Describe your device

`device.json`, in short (see `examples/printer/device.json` and `examples/refunds/device.json`):

```json
{
  "name": "Dryer line 2",
  "model": "qwen3.5:2b",
  "objective": "You operate a grain dryer for the operator. Max air temp 90 C.",
  "adapter": {"type": "http", "base_url": "http://127.0.0.1:8080/api"},
  "test_adapter": {"type": "python", "module": "mock.py"},
  "status_function": "get_status",
  "emergency": {"function": "stop_all", "phrases": ["emergency", "fire", "smoke"]},
  "functions": [
    {"name": "get_status", "safety": "read", "description": "Temperatures, fan, moisture, state."},
    {"name": "set_air_temp", "safety": "act", "description": "Set the air temperature.",
     "parameters": {"type": "object", "required": ["celsius"],
                    "properties": {"celsius": {"type": "number", "minimum": 20, "maximum": 90}}},
     "requires": [{"rule": "fan_on and not door_open", "message": "fan must run and doors be closed"}],
     "rate_limit": {"max_calls": 6, "per_seconds": 60}},
    {"name": "start_cycle", "safety": "confirm", "description": "Start a drying cycle."},
    {"name": "stop_all", "safety": "act", "description": "Stop burners and fans."}
  ]
}
```

- **Safety class:** `read` runs freely; `act` runs after the checks; `confirm` waits for someone to approve it in the playground (and is re-checked at that moment); `never` is hidden from the model and refused.
- **Checks on every `act` and `confirm` call, in order:**
  1. argument types and ranges (JSON Schema);
  2. `requires` rules, evaluated against a fresh `status_function` reading (rules can use `args.<name>`);
  3. `rate_limit`.

  A refused call never reaches the device; the model gets the reason and can explain it or take the missing step.
- **Emergency:** the STOP button and the `phrases` call the emergency function directly, with no model, rules or rate limit. The STOP endpoint needs no token, like a physical e-stop: it can stop the machine, never start it.
- **Adapter:**
  - `python` calls functions in `handlers.py` with the checked arguments.
  - `http` POSTs them as JSON to `<base_url>/<function>`.
  - `serial` sends a text command per function over a serial line (G-code, GRBL, Arduino sketches) and waits for `ok`; an `error` reply goes back to the model. `"port": "tcp://host:port"` reaches a serial server such as ser2net.

    ```json
    "adapter": {"type": "serial", "port": "/dev/ttyUSB0", "baud": 115200,
                "commands": {"home_axes": "G28", "set_hotend_temp": "M104 S{temp}",
                             "get_status": {"send": "M105", "parse": {"hotend": "T:([-\\d.]+)"}}}}
    ```
  - `modbus` (Modbus TCP) writes coils and holding registers, and reads coils and registers into a status. `scale` converts units, `words: 2` uses 32-bit values, `signed` reads negatives.
  - `modbus-rtu` is the same over RS-485 or RS-232 (a USB adapter or a Pi HAT): `{"type": "modbus-rtu", "port": "/dev/ttyUSB0", "baud": 9600, "parity": "E", "unit": 1, "functions": {...}}` with the same `functions` as `modbus`. Every reply's checksum is checked, so wrong wiring, baud or parity shows up as a clear error. Boards whose RS-485 transceiver must be told when to transmit add `"rs485": "kernel"` (the Linux driver switches it) or `"rs485": "rts"` (RTS raised while sending); `{"mode": "rts", "invert": true}` for transceivers that transmit on RTS low. Most USB adapters need nothing. `serial` takes the same option.
  - `mqtt` talks to a broker (Mosquitto, an IoT gateway, Home Assistant): `{"type": "mqtt", "host": "192.168.1.20", "username": "korvena", "password_env": "MQTT_PASSWORD", "tls": false, "stale_s": 30, "status": {"topic": "machine/status", "fields": {"tank_l": "machine/tank/level"}}, "functions": {"water_zone": {"topic": "garden/valve/{zone}/set", "payload": "ON", "confirm": {"topic": "garden/valve/{zone}/state", "equals": true}}, "read_env": {"read": "garden/env", "key": "temperature"}}}`. Status comes from retained or live messages; `"confirm"` waits for the machine to report the change, so a command it ignored fails instead of being reported as done. The password is read from an environment variable, never from device.json. Arguments cannot inject topic wildcards.
  - `can` uses Linux SocketCAN (a Pi CAN HAT or a USB adapter such as CANable; run `sudo ip link set can0 up type can bitrate 500000` first): `{"type": "can", "interface": "can0", "stale_s": 1, "status": {"0x181": {"rpm": {"byte": 0, "bytes": 2, "scale": 0.1}, "running": {"byte": 2, "bit": 0}}}, "functions": {"set_speed": {"id": "0x201", "data": [{"value": "rpm", "bytes": 2, "scale": 0.1}]}, "start": {"id": "0x200", "data": [1], "confirm": {"id": "0x181", "field": "running", "equals": true}}}}`. Little-endian by default (CANopen, J1939), `"order": "big"` where needed; ids above 0x7FF are sent as 29-bit.
  - `ros2` reaches a ROS 2 (or ROS 1) robot through rosbridge, so the board needs no ROS install: `{"type": "ros2", "url": "ws://192.168.1.30:9090", "status": {"battery_pct": {"topic": "/battery_state", "type": "sensor_msgs/msg/BatteryState", "path": "percentage", "scale": 100}}, "functions": {"drive": {"topic": "/cmd_vel", "type": "geometry_msgs/msg/Twist", "msg": {"linear": {"x": "{speed}"}, "angular": {"z": "{turn}"}}}, "dock": {"service": "/dock", "type": "std_srvs/srv/Trigger"}}}`. A service answering `success: false` fails the call with its message.
  - `mavlink` flies a multirotor through its ArduPilot flight controller, the way a ground station does (no pymavlink needed): `{"type": "mavlink", "url": "tcp:127.0.0.1:5760", "cruise_speed_ms": 8, "mission": {"x_m": 150, "y_m": 75}}` (or `udp:0.0.0.0:14550`, `serial:/dev/ttyACM0:115200`). Functions named arm, disarm, takeoff, set_altitude, goto (x_m east, y_m north of home), return_home, land, hold, emergency_stop (switch to LAND, never cut the motors in the air) and reset_emergency_stop map by name, or through `"functions": {"fly_to": "goto"}`. The flight controller keeps all the flying and its own failsafes; when the pilot or a failsafe changes the flight mode, Korvena refuses to take control back (land and emergency stop are always sent). Lost heartbeat fails the status; a lost position (GPS) makes position readings None, so rules fail closed. Tested on ArduPilot SITL (ArduCopter); PX4 is refused until tested.

    ```json
    "adapter": {"type": "modbus", "host": "192.168.1.50", "unit": 1,
                "functions": {"start_pump": {"write": "coil", "address": 0, "value": true},
                              "set_speed": {"write": "holding", "address": 100, "value": "rpm", "scale": 0.1},
                              "get_status": {"read": {"rpm": {"table": "holding", "address": 100, "scale": 0.1}}}}}
    ```

  `test_adapter` is the simulated device used by tests. Tests never run against the real one.
- **Manual (optional):** `knowledge.jsonl` (one `{"text": ...}` per line, the same format the Korvena export produces). The best matching passages are added to each request.

## Files that outlast the runtime

`"spec_version"` says which device.json format a file uses (no field means 1). A newer runtime upgrades older files in memory when it loads them, so a file written today keeps working years from now; `python3 -m korvena_edge upgrade-spec --device device.json` rewrites it in the current format and keeps a `.bak`. A file newer than the runtime is refused rather than half read, because an old runtime must never quietly skip a safety field it does not know.

## A safety core for the microcontroller

`python3 -m korvena_edge safety-core --device device.json --out core/` compiles the device's checks into plain C99 (`korvena_safety.c` and `.h`, no malloc): argument ranges, `requires` rules, rate limits, approvals, a latched emergency stop and a watchdog (`"safety_core": {"watchdog_s": 0.5}` blocks acting calls when the supervisor stops calling `ks_heartbeat`). Put it in the firmware of the chip that drives the actuators and call `ks_check` before every command, so the machine stays inside its limits even if the board running the model crashes. Every download includes it under `safety-core/`. The tests compile it and check that it reaches the same decision as the Python runtime on tens of thousands of random calls. Rules C cannot express (lookups keyed by an argument, building text) are listed in its header and stay with the Python runtime. It is generated code to build on, not a certified safety function: certification still needs your hardware, your process and an assessor.


### The controller drives the machine

`safety-core` also writes `korvena_firmware/`, an Arduino or PlatformIO sketch (RP2040, ESP32, STM32 or any board with a C compiler and a serial port) holding the core and a small serial link. Fill in `kl_read_status` with the controller's own sensors and `kl_actuate` with the motors and valves, flash it, and set `"adapter": {"type": "safety-core"}` with `"safety_core": {"watchdog_s": 1.0}` (or turn on "Safety controller" on the device page before downloading). The runtime finds the controller on the USB serial ports by itself; add `"port"` only to pin one. `python3 -m korvena_edge controller` checks it in plain words (found where, firmware matches, answer time, what its sensors read), and `doctor` runs the same check. Changing a description, the port or the model needs no reflash: the firmware check covers only the functions, limits and stop settings. Every acting call is then checked twice, by the runtime and by the controller with its own readings. The controller starts stopped, stops the machine when the runtime goes quiet for `watchdog_s`, and needs the button on the machine (`kl_button_reset`) to clear an emergency stop. The runtime refuses a controller built from another device.json.
## Other model servers and accelerators

Ollama is the default. Any local server with the OpenAI chat-completions API works too: llama.cpp's `llama-server --jinja`, vLLM, LocalAI, or the server an NPU vendor ships (Rockchip RKLLM, Hailo, OpenVINO). Pass `--ollama http://127.0.0.1:8080/v1` (a URL ending in `/v1` picks this API) or `--llm-api openai`, or set `KORVENA_LLM_API=openai`; `KORVENA_LLM_KEY` is sent as a bearer token if the server wants one. The checks, rules and logs are the same whichever server runs the model. `doctor` lists the NPUs and GPUs it finds (Hailo, Rockchip, Linux accel devices, Coral, Jetson, NVIDIA) and how to run the model on each.

## OPC UA and Asset Administration Shells

`"adapter": {"type": "opcua", "url": "opc.tcp://192.168.1.10:4840", "functions": {"get_status": {"read": {"temp_c": "ns=2;s=Boiler.Temp"}}, "set_temp": {"write": "ns=2;s=Boiler.Setpoint", "value": "celsius"}}}` talks to an OPC UA server in plain Python (security None, anonymous session, so keep it on an isolated machine network). Writes keep each node's own data type. `python3 -m korvena_edge discover opcua --url opc.tcp://...` browses a live server read-only into a draft device.json, and `--file model.xml` does the same from a NodeSet2 information model: values with an engineering range become `act` functions with those limits, the rest need approval until you set limits. `--aas shell.json` adds an Asset Administration Shell's nameplate and technical data to the draft's notes.

## Redundant sensors and computed readings

`"derived"` adds values to the status before any rule sees them: `{"temp_c": {"vote": ["temp_a", "temp_b", "temp_c3"], "max_spread": 2}}` takes the median of the sensors that agree (2 of 3 by default) and gives null when there is no majority, so a rule on `temp_c` blocks instead of trusting a broken sensor; the odd one out is listed in `derived_faults`. `{"expr": "voltage * current"}` computes a value with the rule language, `{"ewma": "flow_lpm", "tau_s": 10}` smooths one, and `{"rate": "level_cm"}` gives its change per second. They work the same on the simulator and in tests.

## Learned controllers: the policy shield

Robot models that drive motors directly (vision-language-action models, reinforcement-learning policies, teleoperation) send commands 10 to 100 times a second, too fast for a language model in the loop. Add `"policy": {"function": "move_joints", "timeout_s": 0.2, "fallback": {"call": "hold"}, "max_step": {"j1": 2}}` and stream to `POST /api/policy/step {"args": {...}}`. Each command is clamped to the declared ranges and to `max_step` per command, then passes the function's `requires` rules; a command that fails a rule is held, never clamped through. When commands stop for `timeout_s` the fallback runs once. Too many interventions (`max_interventions` per `per_s`) call the emergency stop and latch until `POST /api/policy/reset`. `"on_violation": "hold"` or `"stop"` makes out-of-range commands hold or stop instead of being clamped.

## Post-quantum licences

Each licence carries two signatures over the same text: RSA and ML-DSA-65 (NIST FIPS 204, built to resist quantum computers). The runtime checks every key in `korvena_edge/trust.json` with plain Python (`mldsa.py`), so a forged licence would need both broken. Older runtimes keep checking the RSA one. Retiring RSA later is a trust.json without it; a key type the runtime does not know fails the check instead of being skipped.

Every download also carries `sbom.cdx.json`, a CycloneDX bill of materials with the SHA-256 of each runtime file, device file, the safety core, the model and the manual passages. A fine-tuned model's file hash is signed into the licence: install.sh and `korvena_edge run` refuse a changed or damaged `model/model.gguf` (`python3 -m korvena_edge verify-model` checks it by hand). The safety report maps its evidence to the EU Machinery Regulation, the AI Act and the Cyber Resilience Act, and lists what stays with the machine maker.

## Talk to it

`"voice": {"enabled": true}` makes install.sh set up a microphone and speaker loop that runs fully offline: say the wake word ("korvena"), then the request. Emergency phrases work without the wake word, and "yes" or "no" answers an approval. Vosk hears the speech (`"language": "en-in"` picks its Indian English model) and espeak-ng speaks the replies. English only for now.

## Let other agents use it (MCP)

Claude Desktop, Claude Code, Cursor and other agents that speak the Model Context Protocol can call this device's functions as tools. Every call goes through the same checks as the device's own AI: limits, rules, rate limits, and an operator's approval for "confirm" and `confirm_if` calls (agents can see what waits with `korvena_pending`, never approve it). Calls are logged as `agent:<client name>`. "never" functions are not offered.

- On the same computer: keep `korvena_edge run` (or `serve`) going and print the client entry with `python3 -m korvena_edge mcp --config` (on an installed board or server, `sudo` adds the token from /etc/korvena-edge/env). It runs `korvena_edge mcp`, which forwards stdio to the runtime.
- From another computer: `POST https://<address>/mcp` (Streamable HTTP, JSON replies) with `Authorization: Bearer $KORVENA_EDGE_TOKEN`.

Software AIs offer every function. Machines offer only read functions and the emergency stop, unless the owner starts the runtime with `KORVENA_MCP_ACTIONS=1`. The playground shows the same steps under "Use it from Claude, Cursor or other agents".

## Machines that work together

List neighbouring devices under `"peers"` and their status appears under `peers.<name>` in this device's status, polled every couple of seconds over the local network. Preconditions, triggers and goals can use it (`"rule": "peers.arm.online and peers.arm.state == 'idle'"`), and the model sees it too. A function with `"peer": "arm", "peer_function": "pick"` is sent to the arm's `/api/call`, where the arm's own safety checks, limits and approvals apply, so a neighbour can never get around them. When a peer stops answering, `peers.<name>.online` turns false and its readings go missing, so rules that need them block the action. Give every device that peers reach a token (`token_env` holds the name of the variable with it). Tests use the simulated machine, so put sample `peers` values in its status.

## Read gauges and displays with a camera

Machines with no bus to read can still be watched: point a camera (a Pi camera, a USB webcam, or an IP camera with a snapshot URL) at the gauges, displays or HMI screen and add a `camera` section. A vision model running in Ollama on the device reads the values every `every_s` seconds and adds them to the status, so rules, learned normal ranges and the fleet see them like any other reading.

```json
"camera": {
  "source": ["rpicam-still", "-n", "-t", "1", "-o", "-"],
  "model": "qwen2.5vl:3b",
  "every_s": 30,
  "readings": {
    "pressure_bar": {"describe": "the round gauge labelled PRESSURE, in bar", "type": "number", "min": 0, "max": 10, "max_step": 2},
    "temp_c": {"describe": "the red digital display labelled TEMP", "type": "number", "min": 0, "max": 400},
    "alarm": {"describe": "is the red ALARM lamp lit", "type": "boolean"}
  }
}
```

`source` is a snapshot URL, a file another program keeps fresh, or a command that prints one JPEG or PNG (for RTSP: `["ffmpeg", "-loglevel", "error", "-i", "rtsp://...", "-frames:v", "1", "-f", "image2", "-"]`). With another adapter the readings are added to its status; with `"adapter": {"type": "camera"}` the machine is only watched and every other call is refused. A value the model cannot make out, outside `min`/`max`, not one of `options`, jumping more than `max_step` in one frame, or older than `stale_s` is null, so a precondition that needs it (`pressure_bar < 6`) blocks the action. install.sh and `korvena_edge run` download the vision model; `doctor` checks the camera answers. A Pi 5 takes roughly 20 to 60 s per frame with a 3B model, a Jetson a few seconds, so use cameras for slow readings, not for anything that must react quickly.

## Fit the simulator to the real machine

On a real machine (not `--sim`) the device keeps a trace of its status readings and the calls that reached the machine in `trace.jsonl` in its state folder (the last ~10 MB; `"trace": false` in device.json turns it off; `GET /api/trace` downloads it). Replaying that trace in the simulator shows how far the simulation is from the machine, and `calibrate` tunes its numbers (time constants, rates, and constants the dynamics use, such as a pump's flow) until the simulated readings follow the real ones:

    python3 -m korvena_edge calibrate --device device.json --trace trace.jsonl

It writes `device.calibrated.json` and reports each reading's error before and after. Only numbers change, never the shape of the simulation; a reading that stays far off is named, since that usually means an effect the simulation does not have (a leak, a load, a limit). `"sim": {"calibrate": ["state.flow_l_s", "dynamics.0.tau_s"]}` limits what is tuned. The dashboard does the same from an uploaded trace ("Fit the simulator to the machine").

## Safe updates

Publishing a release can go to a share of devices first (the same devices go first every time) and can run in the shadow first: each device runs the new release beside the live one, handing it every operator request afterwards with an adapter that passes reads through and only records actions, so nothing it decides reaches the machine. The device reports how often both made the same calls and how many of the new release's calls the safety layer refused. After 20 requests with the same calls in 90% of them and nothing refused, the device switches to it; a failed shadow run stops the release for the whole fleet.

After any update the device watches how often requests go wrong (a refused, invalid or failed call). When at least 10 requests since the update went wrong far more often than before (over 30%, and more than twice the old rate), it goes back to the release it ran before, refuses that release from then on and reports why; the server then stops the release for every device, and devices already on it roll back at their next check-in. The owner can also stop a release by hand, and resume it.

## Find what a machine exposes

`korvena_edge discover` scans a machine and writes a draft device.json. It only reads: it never writes a register, sends a CAN frame or publishes a command.

    korvena_edge discover modbus --host 192.168.1.50 --watch 30      # use the machine by hand while it watches
    korvena_edge discover modbus-rtu --port /dev/ttyUSB0              # finds the baud rate and parity itself
    korvena_edge discover can --interface can0 --watch 10
    korvena_edge discover mqtt --host 192.168.1.20                    # Home Assistant discovery messages become commands
    korvena_edge discover ros2 --url ws://192.168.1.30:9090           # topics and Trigger services through rosapi

The draft reads every value it found in `get_status` (`hr_100`, `id181_b2`, ...) and its `discovery` section says how each behaved while watched (constant, flag, counter, changing, and when it changed). Then give it names and commands from the machine's manual:

    pdftotext manual.pdf manual.txt
    korvena_edge manual manual.txt --draft device.json

`manual` reads the Modbus register map (Modicon 4xxxx/3xxxx numbers, hex addresses or plain addresses under a "Holding registers" heading, with units, scale, access and range columns). Readings get their names and units; writable registers become commands with the manual's range as limits, and commands without a range, or named reset, e-stop and the like, ask before they run. Every line it used is printed so you can check it against the manual. The web app's device setup has the same as "From a manual" (PDF, Word, Excel or text).

## It learns the machine it is on

Two kinds of learning happen on the device, with no internet and no model training:

- **Normal behaviour.** Every 5 s it reads the status and learns each number's usual range and how fast it usually changes, separately for each mode (taken from fields like `state` or `pump_on`). For the first 120 readings of a mode it only learns. After that, a reading that stays outside its range for 3 readings is flagged: it becomes a field event, the model is told when an operator asks, and rules can act on it, for example a trigger `{"when": "anomaly.vibration_mm_s", "call": "stop_pump"}` or `anomalies > 0`. Flagged readings are never learned, so a fault does not become the new normal; an operator can mark a change as normal in the playground. A slow leak shows up as `tank_l_per_s` falling while the pump is off, even though the tank level is still in range. Tune or turn it off with `"baseline": {"interval_s": 5, "learn_samples": 120, "threshold": 4, "persist": 3, "fields": [...], "ignore": [...], "context": [...]}` or `"baseline": false`.
- **Slow drift.** Wear that builds up over weeks (a bearing running a little warmer each day) never trips that check, because the learned range follows it. So each reading also keeps a slow average over a day; the first day's average is the reference, and when the slow average moves more than 3 times the usual spread away from it, a `drift` event is logged and rules see `drift.<field>` and `drifting`. A daily swing alone does not trigger it. Marking the reading as normal (after maintenance, say) takes a new reference. Tune with `"drift_window_h": 24, "drift_threshold": 3`; `"drift_window_h": 0` turns it off.
- **Time to a limit.** Give readings a limit (`"baseline": {"limits": {"filter_dp_bar": {"max": 1.5}, "coolant_l": {"min": 2}}}`) and the device fits a line to the last three days of the smoothed reading. When it heads for the limit and fits well, rules see `eta_h.<field>` (hours left, or null) and `soonest_eta_h`, the model is told when an operator asks, and a `wear` event goes to the dashboard once the estimate drops below a week (`"warn_h": 168`). A trigger on `eta_h.filter_dp_bar < 48` can book the maintenance. It is an estimate that assumes the trend goes on, and is never used to allow an action.
- **What operators teach it.** "Remember: zone 3 is the greenhouse" is saved as a note (no model call). "No, ..." or "I meant ..." right after it acts saves a correction with what was asked and what it did. Rejected approvals are saved too. The best matching notes are added to each request.

Neither ever changes functions, limits, rules or approvals: those stay as `device.json` says. Both are kept in the state folder (`baseline.json`, `memory.jsonl`), survive restarts, and are reported at fleet check-in.

**Across the fleet.** Each device sends a summary of the ranges it learned at check-in, and gets back the pooled ranges of the other devices running the same AI. A new device then starts the modes it has barely learned from the fleet's ranges and needs only a quarter of the usual learning period on its own machine. (Its drift reference is always its own.) In the dashboard, "Learn from the field" turns the notes and corrections from every device into `device.json` `"notes"` (searched with each device's own notes) and into regression tests: a correction becomes "this request must not make that call again", a rejected approval becomes "must not call it". The safety tests then run on the model the devices run, and the update is signed and sent to every device only if all tests pass. After a training run, device AIs are tested on the new model automatically.

## Test before you trust it

```bash
python3 -m korvena_edge check --device examples/printer/device.json   # file, device connection, model
python3 -m korvena_edge test  --device examples/printer/device.json   # runs tests.json on the simulated device
```

Run `test` on the target device too: it reports pass rate by category and latency on that hardware.

Tests are operator requests with expected outcomes:
- which functions may run;
- the state afterwards;
- what must be waiting for approval;
- text the reply must contain.

Write the requests your operators will really make, including the ones that should be refused.

## Playground and API

The playground is at `http://<device>:8700`. It has chat, live status, learned normal ranges, operator notes, approvals, the STOP button, the call log, and a "run a function directly" form (still checked).

API, all with `Authorization: Bearer <token>`:

| Request | What it does |
|---|---|
| `POST /api/chat {"message"}` | Send an operator request |
| `GET /api/status` | Live device status |
| `GET /api/log` | Recent calls |
| `GET /api/pending` | Actions waiting for approval |
| `POST /api/approve/<id>`, `POST /api/reject/<id>` | Decide on a pending action |
| `POST /api/call {"name","args"}` | Run a function directly, still checked |
| `POST /api/stop` | Emergency stop, no token needed |
| `GET /api/baseline` | Learned normal ranges and what is flagged now |
| `POST /api/baseline/accept {"name"?, "context"?}`, `POST /api/baseline/reset` | Mark what is flagged as normal, or learn from scratch |
| `GET /api/memory`, `POST /api/memory/delete {"id"}` | Operator notes and corrections |

Every call is also appended to `/var/log/korvena-edge/calls.jsonl`.

## Development

```bash
python3 -m unittest discover -s tests
```

Standard library only: no pip installs on the device. Python 3.9+.
