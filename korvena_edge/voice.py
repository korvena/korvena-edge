"""Talk to the machine: microphone in, speaker out, fully offline.

Runs next to `serve` and uses its API, so voice and the web playground share one
runtime (same safety checks, rate limits, approvals and log).

- Speech to text: Vosk (small offline model). Text to speech: espeak-ng, or piper if installed.
  The installer sets these up when device.json has "voice".
- "voice": {"enabled": true, "language": "en"}: en (default) or en-in (Indian English model).
- Requests start with the wake word ("korvena, turn on the light"); "wake_word" may be a list.
- Emergency phrases work without the wake word and go straight to /api/stop.
- When an action waits for approval, "yes" approves it and "no" rejects it.
"""
import json
import os
import re
import shutil
import subprocess
import unicodedata
import urllib.request

LANGS = {
    "en": {"name": "English", "model": "vosk-model-small-en-us-0.15", "espeak": "en",
           "yes": {"yes", "yeah", "yep", "approve", "approved", "confirm", "do it", "go ahead"},
           "no": {"no", "nope", "cancel", "reject", "don't", "do not"},
           "wake": ["korvena"],
           "say": {"ready": "This machine has an AI assistant. Every request is checked against its safety limits. Say {wake}, then what you need.", "nothing": "Nothing is waiting for approval.",
                   "approve": " Say yes to approve or no to cancel.", "failed": "Sorry, that failed: {e}",
                   "done": "Done.", "cancelled": "Cancelled.", "stopping": "Stopping."}},
}
LANGS["en-in"] = {**LANGS["en"], "name": "English (India)", "model": "vosk-model-small-en-in-0.4"}
YES, NO = LANGS["en"]["yes"], LANGS["en"]["no"]


def lang(code):
    if code not in LANGS:
        raise ValueError(f"voice.language must be one of {', '.join(sorted(LANGS))}")
    return LANGS[code]


def norm(text):
    """Lower case, punctuation and symbols to spaces; letters and vowel signs of any script kept."""
    t = "".join(" " if unicodedata.category(c)[0] in "PSZC" and c != "'" else c for c in text.lower())
    return re.sub(r"\s+", " ", t).strip()


def parse(text, wake_word, emergency_phrases, yes=YES, no=NO):
    """What a heard sentence means: ("stop"|"ask"|"yes"|"no"|None, request text)."""
    t = norm(text)
    if not t:
        return None, ""
    padded = f" {t} "
    for ph in emergency_phrases:
        p = norm(ph)
        if p and f" {p} " in padded:
            return "stop", t
    wakes = [norm(w) for w in ([wake_word] if isinstance(wake_word, str) else wake_word) if norm(w)]
    rest = t
    if wakes:
        w = next((w for w in wakes if t == w or t.startswith(w + " ")), None)
        if w is None:
            return None, t
        rest = t[len(w):].strip()
    if rest in yes:
        return "yes", rest
    if rest in no:
        return "no", rest
    return ("ask", rest) if rest else (None, rest)


class Api:
    def __init__(self, base, token):
        self.base, self.token = base.rstrip("/"), token

    def _call(self, method, path, body=None):
        req = urllib.request.Request(self.base + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json",
                                              **({"Authorization": f"Bearer {self.token}"} if self.token else {})})
        with urllib.request.urlopen(req, timeout=600) as r:
            return json.loads(r.read() or b"{}")

    def chat(self, text):
        return self._call("POST", "/api/chat", {"message": text})

    def stop(self):
        return self._call("POST", "/api/stop", {})

    def pending(self):
        return self._call("GET", "/api/pending").get("pending", [])

    def decide(self, pid, approve):
        return self._call("POST", f"/api/{'approve' if approve else 'reject'}/{pid}", {})


def speak(text, espeak_voice="en"):
    text = re.sub(r"[`*_#]", "", text or "")[:400]
    if not text:
        return
    voice = os.environ.get("KORVENA_EDGE_PIPER_VOICE")
    if voice and shutil.which("piper") and shutil.which("aplay"):
        p = subprocess.Popen(["piper", "--model", voice, "--output_raw"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        a = subprocess.Popen(["aplay", "-q", "-r", "22050", "-f", "S16_LE", "-t", "raw", "-"], stdin=p.stdout)
        p.communicate(text.encode())
        a.wait()
    elif shutil.which("espeak-ng"):
        subprocess.run(["espeak-ng", "-v", espeak_voice, "-s", "160", text], check=False)
    else:
        print("SAY:", text, flush=True)


def listen(model_dir, device=None):
    """Yield sentences heard on the microphone (Vosk + arecord)."""
    from vosk import KaldiRecognizer, Model  # installed by install.sh when voice is on
    rec = KaldiRecognizer(Model(model_dir), 16000)
    cmd = ["arecord", "-q", "-f", "S16_LE", "-r", "16000", "-c", "1", "-t", "raw"] + (["-D", device] if device else [])
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE)
    try:
        while True:
            chunk = proc.stdout.read(4000)
            if not chunk:
                break
            if rec.AcceptWaveform(chunk):
                text = json.loads(rec.Result()).get("text", "")
                if text:
                    yield text
    finally:
        proc.kill()


def run(device_json, api, model_dir, mic=None, say=None, heard=None):
    with open(device_json) as f:
        d = json.load(f)
    v = d.get("voice") or {}
    code = v.get("language", "en")
    L = lang(code)
    wake = v.get("wake_word") or L["wake"]
    wakes = [wake] if isinstance(wake, str) else list(wake)
    first = wakes[0]
    phrases = (d.get("emergency") or {}).get("phrases", [])
    say = say or (lambda t: speak(t, L["espeak"]))
    talk = say if v.get("speak", True) else (lambda t: print("REPLY:", t, flush=True))
    msg = L["say"]
    say(msg["ready"].format(wake=first))
    if heard is None:
        heard = listen(model_dir, mic)
    for text in heard:
        kind, rest = parse(text, wake, phrases, L["yes"], L["no"])
        try:
            if kind == "stop":
                r = api.stop()  # always sent first, whatever the language
                talk(r.get("message") or msg["stopping"])
            elif kind in ("yes", "no"):
                p = api.pending()
                if not p:
                    talk(msg["nothing"])
                else:
                    r = api.decide(p[-1]["id"], kind == "yes")
                    talk(r.get("message") or (msg["done"] if r.get("ok") and kind == "yes" else msg["cancelled"]))
            elif kind == "ask":
                r = api.chat(rest)
                reply = r.get("reply", "")
                if r.get("pending"):
                    reply += msg["approve"]
                talk(reply)
        except Exception as e:  # noqa: BLE001  keep listening; the runtime logs details
            talk(msg["failed"].format(e=e))
