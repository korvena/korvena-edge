import sys

from .runtime_update import boot

try:
    boot()  # runs a newer, verified Korvena Edge from the state folder if there is one
except Exception as e:  # noqa: BLE001  never let an update stop the installed code from starting
    print(f"korvena-edge: skipped the Korvena Edge update: {type(e).__name__}: {e}", flush=True)

from .cli import main  # noqa: E402

sys.exit(main())
