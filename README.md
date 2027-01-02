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

Never used a terminal? Skip to [New to this? Start here](#new-to-this-start-here). Otherwise you need [Ollama](https://ollama.com) installed.

```bash
pipx install korvena-edge            # or: pip install korvena-edge
git clone https://github.com/korvena/korvena-edge && cd korvena-edge   # the kits
korvena-edge run --device kits/library/desk-rover/device.json
```

This downloads the default model (`qwen3.5:2b`, Apache-2.0, about 2.7 GB) the first time, starts the simulated rover and opens the playground in your browser. Ask it to drive, then set the simulated distance sensor to 12 cm in the playground and ask again.

## New to this? Start here

You do not need to know how to code, and you do not need any hardware to try it. Your computer pretends to be the machine. Plan about 20 minutes, most of it waiting for a download.

**What you need:** a Mac, a Windows PC or a Linux computer with 8 GB of memory or more, about 5 GB of free disk space, and an internet connection for the first run. After that it works offline.

### 1. Install two free programs

| | Mac | Windows |
|---|---|---|
| **Python** (runs Korvena Edge) | Already there on most Macs. If step 3 says "command not found", get it from [python.org/downloads](https://www.python.org/downloads/). | Install from [python.org/downloads](https://www.python.org/downloads/). On the first screen, tick **"Add python.exe to PATH"**. |
| **Ollama** (runs the AI model) | Download from [ollama.com/download](https://ollama.com/download), open it once. | Download from [ollama.com/download](https://ollama.com/download), open it once. |

On Linux or a Raspberry Pi, Python is already installed. For Ollama, run `curl -fsSL https://ollama.com/install.sh | sh`.

### 2. Open a terminal

A terminal is a window where you type commands and press Enter.
- **Mac:** press Cmd + Space, type `Terminal`, press Enter.
- **Windows:** press the Windows key, type `PowerShell`, press Enter.

### 3. Install Korvena Edge

Copy this line, paste it into the terminal and press Enter:

```bash
python3 -m pip install --user korvena-edge
```

On Windows, type `python` instead of `python3`. On a Mac, a box may ask to install "command line developer tools": click Install, wait, then run the line again. You will see some lines scroll by; it is done when you can type again.

### 4. Get the ready-made machines and start one

Download the kits as a zip from [github.com/korvena/korvena-edge](https://github.com/korvena/korvena-edge) (green **Code** button, then **Download ZIP**) and unzip it, for example into your Downloads folder. Then type `cd ` (with a space), drag the unzipped folder onto the terminal window and press Enter. Now start the talking plant waterer:

```bash
python3 -m korvena_edge run --device kits/library/basil-buddy/device.json
```

The first time, it downloads the AI model (about 2.7 GB, a few minutes). Then your browser opens the **playground**: a page with a chat box and the machine's readings and parts. Keep the terminal open while you use it; to stop, click in the terminal and press Ctrl + C.

### 5. Talk to it

Type in the chat box (or speak, if you set up voice). These are examples: the exact words will differ, but what the machine is allowed to do will not. In the playground you can change the pretend sensor readings, to see how the rules react.

**Talking plant waterer** (`basil-buddy`): a pump and a soil sensor.

```
you:    Water the basil                   (pretend soil sensor: wet)
board:  Refused: never turn on the pump without soil dry
basil:  The soil is still wet, so I did not water it.

you:    Water the basil                   (pretend soil sensor: dry)
board:  turn_on_pump() done
basil:  Watering now. The pump stops by itself after 20 seconds.
```

**3D printer filament dryer** (`filament-dryer`): a heater, a fan and a temperature sensor.

```
you:    Dry the PLA
board:  turn_on_heater() is waiting for your approval
        (you click Approve in the playground; the fan must already be on)
dryer:  The heater is on and the fan is running.

        (the box goes above 55 C)
board:  Limit crossed: everything off
```

**Desk rover** (`desk-rover`): two wheels and a distance sensor.

```
you:    Drive forward for two seconds     (pretend distance: 12 cm)
board:  Refused: something is closer than 20 cm in front
rover:  Something is in front of me, so I did not drive forward.

you:    Stop everything
board:  Emergency stop: all off (the AI is not asked)
```

To try another machine, stop the one running (Ctrl + C) and put another name from the `kits/library` folder in the command, for example `pet-feeder` or `greenhouse-vent`.

### If something goes wrong

| What you see | What to do |
|---|---|
| `command not found: python3` or `'python3' is not recognized` | Install Python (step 1). On Windows, use `python` instead of `python3`. |
| `externally-managed-environment` (common on a Raspberry Pi and on Linux) | Install with pipx instead: `sudo apt install pipx`, then `pipx install korvena-edge`, then use `korvena-edge run ...` in place of `python3 -m korvena_edge run ...`. |
| `Ollama is not installed` | Install Ollama (step 1), open it once, then run the command again. |
| `No such file or directory: kits/library/...` | The terminal is not in the unzipped folder. Repeat the `cd` part of step 4. |
| The browser does not open | Open the link the terminal prints (it starts with `http://127.0.0.1:`). |
| Answers take a long time | Normal on older computers and on a Raspberry Pi 4 or older. Close other programs, or run the model on a faster computer (see `--ollama`). |
| Anything else | Open an issue at [github.com/korvena/korvena-edge/issues](https://github.com/korvena/korvena-edge/issues) with what you typed and what the terminal printed. |

When you are ready for real hardware, every kit has a parts list and a wiring diagram you can try in the browser at [getkorvena.com/marketplace](https://getkorvena.com/marketplace).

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

Adapters: Python handlers, HTTP, serial, Modbus TCP/RTU, MQTT, CAN, ROS 2, MAVLink drones (ArduPilot) and a firmware safety core for microcontrollers.

## What it is not

- **Not a safety certification.** It enforces only the rules you write. Keep hardware limits, fuses and a physical emergency stop on anything that can hurt someone.
- **Not motion control.** It works at the level of seconds (start, stop, setpoints, questions), not servo loops.

## Optional: Korvena

[getkorvena.com](https://getkorvena.com) is the hosted side, free to start: describe a machine in plain words and get a `device.json` with a 3D simulator, fine-tune the model on your machine's manuals, host the model for small boards, get an email when a machine hits STOP, and share builds in the community gallery. Korvena Edge works fully without it.

## A model tuned for machines: Iyakki 1.5B (preview v2)

[Iyakki 1.5B](https://huggingface.co/arunrajiah/iyakki-1.5b) is Qwen2.5-1.5B-Instruct fine-tuned to operate machines through Korvena Edge: call the right function, read the status first, and stop with a reason when a fault leaves nothing safe to do. The 4-bit file is 986 MB, small enough for a Raspberry Pi 5. In our simulated tests it reached 5 of 5 goals where the base model reached none, and got 42 of 46 ordinary requests right (base: 38). Licence: Apache-2.0.

```bash
pip install huggingface_hub
hf download arunrajiah/iyakki-1.5b iyakki-1.5b-Q4_K_M.gguf Modelfile --local-dir iyakki
cd iyakki && ollama create iyakki -f Modelfile && cd ..
korvena-edge run --device kits/library/desk-rover/device.json --model iyakki
```

It is a preview, tested in simulation only. Your rules keep the machine safe, not the model: see the model card for what it gets wrong.

## Measured, not claimed

`eval/` runs the real runtime against simulated machines with fixed prompts. Results for the default model are in `eval/results/` and on [getkorvena.com/eval](https://getkorvena.com/eval).

## Licence

Apache License 2.0 (see LICENSE and NOTICE). Language models are downloaded separately and keep their own licences. "Korvena" is a trademark: see TRADEMARKS.md.

Security issues: see SECURITY.md, please do not open a public issue.
