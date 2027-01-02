"""Operator notes and corrections, remembered on the device and shown to the model when they apply.

Notes learned on other devices of the same AI arrive in device.json "notes" (signed updates) and
are searched with the local ones. Three ways a note is made here:
  taught      the operator says "remember: zone 3 is the greenhouse" (also "note:", "for the future:")
  correction  right after the AI acted, the operator says "no, ...", "wrong ...", "I meant ...":
              what was asked, what the AI did and what the operator said are kept together
  rejected    an operator rejects a call that was waiting for approval

Notes only add context to the model's request: they never change functions, limits, rules or
approvals, which stay as device.json sets them. The best matching notes (at most 3) are added to
each request. Notes are kept in <state folder>/memory.jsonl, become field events (kind
"operator_note") for training at the next check-in, and can be listed and deleted in the playground.
"""
import itertools
import json
import math
import os
import re
import threading
import time
from collections import Counter

TEACH = re.compile(r"^\s*(?:please\s+)?(?:remember|note|keep in mind|for the future|from now on)\b[\s:,-]*(.+)$", re.I | re.S)
CORRECT = re.compile(r"^\s*(?:no\b|nope\b|wrong\b|that'?s (?:wrong|not)|that was (?:wrong|not)|not that\b|"
                     r"i meant\b|i said\b|you should(?:n'?t| not) have\b|don'?t do that\b|undo\b)", re.I)
MAX_NOTES = 500
MAX_LEN = 400


def _tok(s):
    return [w for w in re.findall(r"[a-z0-9]+", s.lower()) if len(w) > 2]


class Memory:
    def __init__(self, path=None, clock=time.time):
        self.path, self.clock = path, clock
        self.lock = threading.Lock()
        self.notes = []
        if path and os.path.exists(path):
            try:
                with open(path) as f:
                    for line in f:
                        try:
                            n = json.loads(line) if line.strip() else None
                        except ValueError:
                            continue  # a damaged line loses that note only
                        if isinstance(n, dict):
                            self.notes.append(n)
            except OSError:
                self.notes = []  # an unreadable file loses the notes, never the machine
        self._ids = itertools.count(max([n.get("id", 0) for n in self.notes], default=0) + 1)

    def add(self, kind, text, **extra):
        note = {"id": next(self._ids), "ts": self.clock(), "kind": kind, "text": " ".join(str(text).split())[:MAX_LEN], **extra}
        with self.lock:
            self.notes = [n for n in self.notes if n["text"].lower() != note["text"].lower()] + [note]
            self.notes = self.notes[-MAX_NOTES:]
            self._write()
        return note

    def remove(self, nid):
        with self.lock:
            before = len(self.notes)
            self.notes = [n for n in self.notes if n["id"] != int(nid)]
            self._write()
            return len(self.notes) < before

    def list(self):
        with self.lock:
            return list(reversed(self.notes))

    def search(self, q, k=3, extra=()):
        """Notes sharing the most uncommon words with the request; taught facts first on a tie.
        `extra`: notes learned across the fleet, shipped in device.json "notes"."""
        with self.lock:
            notes = list(self.notes)
        known = {n["text"].lower() for n in notes}
        notes += [{"id": 0, "ts": 0, "kind": "fleet", "text": t} for t in extra if t.lower() not in known]
        if not notes:
            return []
        toks = [Counter(_tok(n["text"] + " " + n.get("request", ""))) for n in notes]
        df = Counter(w for t in toks for w in t)
        idf = {w: math.log(1 + len(notes) / c) for w, c in df.items()}
        qs = set(_tok(q))
        scored = sorted(((sum(idf[w] for w in qs if w in t), n["kind"] == "taught", n["ts"], n)
                         for t, n in zip(toks, notes)), key=lambda x: x[:3], reverse=True)
        return [n for s, _, _, n in scored[:k] if s > 1.0]

    def note_for_model(self, q, shared=()):
        hits = self.search(q, extra=shared)
        if not hits:
            return ""
        return "Notes from operators of this machine (follow them unless a safety rule says otherwise):\n" + \
            "\n".join(f"- {self.describe(n)}" for n in hits)

    @staticmethod
    def describe(n):
        if n["kind"] == "correction":
            return f"When asked \"{n.get('request', '')}\" the AI did {n.get('did') or 'nothing'}; the operator said: \"{n['text']}\""
        if n["kind"] == "rejected":
            return f"An operator rejected {n.get('did')} when asked \"{n.get('request', '')}\""
        return n["text"]

    def _write(self):
        if not self.path:
            return
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                for n in self.notes:
                    f.write(json.dumps(n) + "\n")
            os.replace(tmp, self.path)
        except OSError:
            pass


def calls_text(calls):
    done = [c for c in calls or [] if c.get("outcome") in ("ok", "queued")]
    return ", ".join(f"{c['name']}({json.dumps(c.get('args') or {}, separators=(',', ':'))})" for c in done[:4])
