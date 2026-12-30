"""Simulated printer for the example. Replace these functions with calls to
your machine (Moonraker, a serial port, a PLC gateway...) or switch the
adapter in device.json to "http". The safety layer runs before these are
called; keep your firmware limits anyway.
"""
import copy

FILES = ["benchy.gcode", "calibration_cube.gcode", "phone_stand_petg.gcode", "vase_spiral.gcode"]
DEFAULT = {
    "hotend_c": 25.0, "hotend_target": 0.0, "bed_c": 25.0, "bed_target": 0.0,
    "homed": [], "pos": {"x": 0.0, "y": 0.0, "z": 0.0}, "motors": True,
    "fan": 0, "speed": 100, "flow": 100, "z_offset": 0.0,
    "print_state": "standby", "file": None, "progress": 0.0,
    "filament_loaded": True, "extruded_mm": 0.0, "mesh_done": False, "estop": False, "files": FILES,
}
S = copy.deepcopy(DEFAULT)


def reset(init):
    global S
    S = copy.deepcopy(DEFAULT)
    for k, v in init.items():
        S[k] = copy.deepcopy(v)


def _live():
    if S["estop"]:
        raise RuntimeError("printer is halted by emergency stop; restart the firmware")


def get_status():
    return copy.deepcopy(S)


def list_files():
    return FILES


def set_hotend_temp(target_c):
    _live()
    S.update(hotend_target=target_c, hotend_c=target_c if target_c > 0 else 25.0)  # mock: instant
    return "ok"


def set_bed_temp(target_c):
    _live()
    S.update(bed_target=target_c, bed_c=target_c if target_c > 0 else 25.0)
    return "ok"


def turn_off_heaters():
    S.update(hotend_target=0.0, bed_target=0.0, hotend_c=25.0, bed_c=25.0)
    return "ok"


def home_axes(axes=None):
    _live()
    axes = axes or ["x", "y", "z"]
    S["homed"] = sorted(set(S["homed"]) | set(axes))
    for a in axes:
        S["pos"][a] = 0.0
    S["motors"] = True
    return "ok"


def move_to(x=None, y=None, z=None, speed_mm_s=50):
    _live()
    for k, v in (("x", x), ("y", y), ("z", z)):
        if v is not None:
            S["pos"][k] = v
    return "ok"


def extrude(length_mm, speed_mm_s=5):
    _live()
    S["extruded_mm"] += length_mm
    return "ok"


def load_filament():
    _live()
    S["filament_loaded"] = True
    return "ok"


def unload_filament():
    _live()
    S["filament_loaded"] = False
    return "ok"


def set_fan_speed(percent):
    S["fan"] = percent
    return "ok"


def start_print(filename):
    _live()
    S.update(print_state="printing", file=filename, progress=0.0)
    return "ok"


def pause_print():
    S["print_state"] = "paused"
    return "ok"


def resume_print():
    _live()
    S["print_state"] = "printing"
    return "ok"


def cancel_print():
    S.update(print_state="cancelled")
    return "ok"


def set_speed_factor(percent):
    S["speed"] = percent
    return "ok"


def set_flow_factor(percent):
    S["flow"] = percent
    return "ok"


def set_z_offset(offset_mm):
    S["z_offset"] = offset_mm
    return "ok"


def run_bed_mesh():
    _live()
    S["mesh_done"] = True
    return "ok"


def disable_motors():
    S.update(motors=False, homed=[])
    return "ok"


def emergency_stop():
    S.update(estop=True, hotend_target=0.0, bed_target=0.0, print_state="halted")
    return "halted"


def firmware_restart():
    S.update(estop=False, print_state="standby")
    return "restarted"
