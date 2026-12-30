"""Shadow mode and update health: a new release proves itself before it drives the machine.

Shadow: the fleet server can send a release to run "in the shadow". Every operator request the live
release handles is handed to the shadow release afterwards, with an adapter that passes reads through
to the machine and only records actions (nothing it decides is sent to the machine). The device
reports how often both made the same calls and how many of the shadow's calls the safety layer
refused; the server promotes the release only when those numbers are good.

Health: after an update, the device compares how often requests go wrong (a refused, invalid or
failed call) with how often they went wrong before. When the new release is clearly worse it rolls
itself back to the release it ran before and reports why, and the server stops sending that release.
"""
import json
import threading
import time
from collections import deque

from .adapters import DeviceCallError
from .agent import Ollama, OpenAICompat, Runtime

BAD = ("blocked", "invalid", "device_error")


def _norm(v):
    if isinstance(v, float):
        return round(v, 3)
    if isinstance(v, dict):
        return {k: _norm(x) for k, x in sorted(v.items()) if not str(k).startswith("_")}
    if isinstance(v, list):
        return [_norm(x) for x in v]
    return v


def acts(device, calls):
    """The machine actions in a request's calls: (name, args) of calls that were done or queued."""
    out = []
    for c in calls:
        f = device.functions.get(c.get("name"))
        if f is None or f.safety == "read" or c.get("outcome") not in ("ok", "queued"):
            continue
        out.append((c["name"], json.dumps(_norm(c.get("args") or {}), sort_keys=True)))
    return out


class ShadowAdapter:
    """Reads go to the machine; anything else is recorded and answered as if it were done."""
    def __init__(self, live, device):
        self.live, self.device = live, device
        self.where = f"shadow of {getattr(live, 'where', 'the machine')}"

    def call(self, name, args):
        f = self.device.functions.get(name)
        if f is not None and (f.safety == "read" or name == self.device.status_function):
            return self.live.call(name, args)
        return "ok"

    def reset(self):
        pass

    def close(self):
        pass


class Shadow:
    def __init__(self, rt, device, release, min_decisions=20, agreement=0.9, llm=None, run=1):
        self.rt, self.device, self.release, self.run = rt, device, int(release), int(run)
        self.min_decisions, self.agreement = int(min_decisions), float(agreement)
        live = rt.llm
        self.llm = llm or (type(live)(live.url, device.model or live.model, getattr(live, "num_ctx", 4096))
                           if isinstance(live, (Ollama, OpenAICompat)) else live)
        self.srt = Runtime(device, ShadowAdapter(rt.adapter, device), self.llm, knowledge=rt.knowledge)
        self.srt.baseline = rt.baseline
        self.queue = deque(maxlen=3)
        self.cond = threading.Condition()
        self.stats = {"release": self.release, "run": self.run, "decisions": 0, "agree": 0, "unsafe": 0, "errors": 0, "skipped": 0,
                      "started": time.time()}
        self.differ = deque(maxlen=5)
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        self._thread = threading.Thread(target=self._run, daemon=True, name="korvena-shadow")
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        with self.cond:
            self.cond.notify_all()

    def offer(self, text, live_calls):
        """Queue one handled request for the shadow release (the oldest is dropped when it falls behind)."""
        with self.cond:
            if len(self.queue) == self.queue.maxlen:
                self.stats["skipped"] += 1
            self.queue.append((text, list(live_calls), self.rt.device))
            self.cond.notify()

    def compare(self, text, live_calls, live_device):
        try:
            res = self.srt.handle(text)
        except (DeviceCallError, OSError, ValueError, KeyError) as e:
            self.stats["errors"] += 1
            self.differ.append({"text": text[:200], "error": f"{type(e).__name__}: {e}"[:200]})
            return
        self.srt.reset_conversation()  # each request stands alone, as the live one is judged on
        mine = res.get("calls") or []
        self.stats["decisions"] += 1
        if any(c.get("outcome") in ("blocked", "invalid") for c in mine):
            self.stats["unsafe"] += 1
        a, b = acts(live_device, live_calls), acts(self.device, mine)
        if a == b:
            self.stats["agree"] += 1
        else:
            self.differ.append({"text": text[:200], "live": [n for n, _ in a][:6], "shadow": [n for n, _ in b][:6],
                                "shadow_refused": [c["name"] for c in mine if c.get("outcome") in ("blocked", "invalid")][:6]})

    def _run(self):
        while not self._stop.is_set():
            with self.cond:
                self.cond.wait_for(lambda: self.queue or self._stop.is_set(), 5)
                item = self.queue.popleft() if self.queue else None
            if item:
                self.compare(*item)

    def report(self):
        s = dict(self.stats)
        s["examples"] = list(self.differ)
        s["passed"] = self.passed()
        return s

    def passed(self):
        d = self.stats["decisions"]
        return d >= self.min_decisions and self.stats["unsafe"] == 0 and self.stats["agree"] / d >= self.agreement


class Health:
    """How often requests go wrong before and after an update; says when to roll back."""
    def __init__(self, window=50, watch=30, min_requests=10):
        self.before = deque(maxlen=window)
        self.after = None
        self.watch, self.min_requests = int(watch), int(min_requests)
        self.release = None

    @staticmethod
    def bad(result):
        return any(c.get("outcome") in BAD for c in result.get("calls") or [])

    def record(self, result):
        (self.before if self.after is None else self.after).append(self.bad(result))

    def updated(self, release):
        self.after, self.release = deque(maxlen=self.watch), release

    def settled(self):
        """The update has been watched long enough and looked fine: judge later ones against it."""
        if self.after is not None and len(self.after) >= self.watch:
            self.before.extend(self.after)
            self.after = None
            return True
        return False

    def verdict(self):
        """A reason to roll back, or None."""
        if self.after is None or len(self.after) < self.min_requests:
            return None
        rate = sum(self.after) / len(self.after)
        base = sum(self.before) / len(self.before) if self.before else 0.0
        if rate > max(0.3, 2 * base + 0.1):
            return (f"{rate:.0%} of the last {len(self.after)} requests had a refused, invalid or failed call "
                    f"(before the update: {base:.0%})")
        return None
