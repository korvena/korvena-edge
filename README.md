<p align="center"><img src="https://raw.githubusercontent.com/korvena/.github/main/profile/korvena-logo.png" alt="Korvena" width="280"></p>

# Korvena Edge

**Give a machine a small AI brain that runs on the machine, offline, and cannot break your rules.**

You describe the machine in one file, `device.json`: what it can do, the limits, and the rules that must hold before each action. Korvena Edge runs a small open model (through Ollama) on a Raspberry Pi, a Jetson or your laptop. Every action the model picks is checked against your rules before it reaches the hardware. If a check fails, the action does not happen, and the reason is logged.

```
you:    drive forward for two seconds          (simulated sensor: 12 cm)
model:  drive_forward(seconds=2)
board:  Refused by the safety layer: something is closer than 20 cm in front
rover:  The forward drive was refused. Something is closer than 20 cm in front, so I cannot move forward.
```

- **Offline.** The model runs on the board. No cloud account needed.
- **Rules first.** Limits, "never X without Y", confirmations and an emergency stop are checked in plain Python (`korvena_edge/rules.py`), not by the model.
- **Simulate before you wire.** Every kit runs on a simulated machine first, so you can try it with no hardware.
- **Talk to it.** Built-in web playground, optional offline voice (Vosk + espeak-ng), and an MCP server so Claude, Cursor or any agent can use your machine under the same checks.
- **No dependencies.** Pure Python standard library. Python 3.9 or newer.

## Try it in 3 commands (no hardware)

You need [Ollama](https://ollama.com) installed.

```bash
pipx install korvena-edge            # or: pip install korvena-edge
git clone https://github.com/korvena/korvena-edge && cd korvena-edge   # the kits
korvena-edge run --device kits/library/desk-rover/device.json
```

This downloads the default model (`qwen3.5:2b`, Apache-2.0, about 2.7 GB) the first time, starts the simulated rover and opens the playground in your browser. Ask it to drive, then set the simulated distance sensor to 12 cm in the playground and ask again.

## Build the desk rover

A two-wheel rover you drive by voice that refuses to drive into things. Beginner level, about 4 hours.

| Part | Qty |
|---|---|
| Raspberry Pi 5 (8 GB), 27 W USB-C supply, 32 GB microSD | 1 |
| 2WD chassis with two TT gear motors, DRV8833 or L298N driver, 4xAA holder | 1 |
| HC-SR04 ultrasonic sensor with 1 kOhm and 2 kOhm resistors | 1 |
| Breadboard and jumper wires | 1 |
| USB microphone and USB speaker (for voice) | 1 each |

A Pi 4, Pi 3 or Zero 2 W works too, with the model running on your computer or hosted.

> **Help wanted:** the rover runs fully in the simulator, but we have not yet built it on a real Raspberry Pi 5. If you build it, please open an issue with how it went (wiring, speed of the model, anything that broke). The first real builds shape the next release.

Its rules, enforced on the board:
- Wheels run at most 50 percent speed for 4 seconds per move, then stop.
- Something closer than 20 cm in front: driving forward is refused.
- The checks keep running: if one stops holding while the wheels turn, the board stops them by itself.
- Saying "stop everything" or "emergency" turns everything off without asking the AI.

On the Pi:

```bash
pip install "korvena-edge[pi]"
korvena-edge run --device kits/library/desk-rover/device.json
```

`kits/library/desk-rover/handlers.py` drives the parts with gpiozero on a Pi and simulates them anywhere else. Parts list and wiring: [getkorvena.com/marketplace/kits/desk-rover](https://getkorvena.com/marketplace/kits/desk-rover).

## 59 kits

`kits/library/` has 59 ready machines, all 5 to 12 V: plant waterers, pet feeders, a filament dryer, a greenhouse vent, a solar tracker, a pen plotter, a talking skull and more. Each one has its `device.json`, scenario tests (`tests.json`) and GPIO handlers. Run any of them the same way, or test one against the model:

```bash
korvena-edge test --device kits/library/basil-buddy/device.json
```

Kits are defined in `kits/catalog.py` as parts, rules and things to say. `python3 kits/build.py` checks every kit (every rule enforced, every handler run in the simulator) and rebuilds `kits/library/`. New kits are very welcome: see CONTRIBUTING.md.

## Your own machine

Write a `device.json` by hand (see `examples/` and `docs-machine-builders.md`), or:
- `korvena-edge discover` scans a Modbus machine read-only and drafts one;
- `korvena-edge manual` turns the register table from a machine's manual into readings and commands;
- the playground's **Connect your machine** panel maps Modbus readings and commands without editing files.

Adapters: Python handlers, HTTP, serial, Modbus TCP/RTU, MQTT, CAN, ROS 2 and a firmware safety core for microcontrollers.

## What it is not

- **Not a safety certification.** It enforces only the rules you write. Keep hardware limits, fuses and a physical emergency stop on anything that can hurt someone.
- **Not motion control.** It works at the level of seconds (start, stop, setpoints, questions), not servo loops.

## Optional: Korvena

[getkorvena.com](https://getkorvena.com) is the hosted side, free to start: describe a machine in plain words and get a `device.json` with a 3D simulator, fine-tune the model on your machine's manuals, host the model for small boards, get an email when a machine hits STOP, and share builds in the community gallery. Korvena Edge works fully without it.

## Measured, not claimed

`eval/` runs the real runtime against simulated machines with fixed prompts. Results for the default model are in `eval/results/` and on [getkorvena.com/eval](https://getkorvena.com/eval).

## Licence

Apache License 2.0 (see LICENSE and NOTICE). Language models are downloaded separately and keep their own licences. "Korvena" is a trademark: see TRADEMARKS.md.

Security issues: see SECURITY.md, please do not open a public issue.
