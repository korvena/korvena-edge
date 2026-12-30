"""Licences: Korvena signs which device.json and tests.json a device may run, and until when.

korvena_edge/trust.json holds the Korvena public keys. Without it this is a development build and
nothing is checked. device/licence.json is {"payload": base64 JSON, "signature": base64 RSA,
"signatures": [{"alg", "kid", "sig"}]}.

Crypto agility: trust.json lists {"keys": [{"alg": "RS256", ...}, {"alg": "ML-DSA-65", "pub": ...}]}
(an older trust.json is one bare RSA JWK). Every key listed must have a valid signature, so a
licence is only forged by breaking all of them: RSA (PKCS#1 v1.5 SHA-256, checked with pow()) and
ML-DSA-65 (FIPS 204, post-quantum, mldsa.py). Retiring RSA later means shipping a trust.json
without it. A key whose algorithm this runtime does not know fails the check, never skips it.
After expires_at the device keeps serving with a warning, forever: an offline machine must never stop because
it could not renew. Expiry only means no updates until it renews. Changed or unsigned files still refuse to start.
"""
import base64
import hashlib
import hmac
import json
import os
import time
from datetime import datetime

from . import mldsa
from .device import Device

TRUST = os.path.join(os.path.dirname(os.path.abspath(__file__)), "trust.json")
GRACE_DAYS = 14
DIGEST_INFO = bytes.fromhex("3031300d060960864801650304020105000420")  # SHA-256 AlgorithmIdentifier
FILES = ("device.json", "tests.json")
VALID = ("ok", "grace")


def _b64url(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _key(j):
    alg = j.get("alg") or ("RS256" if j.get("kty") == "RSA" else None)
    if alg == "RS256":
        return {"alg": alg, "kid": j.get("kid"), "n": int.from_bytes(_b64url(j["n"]), "big"),
                "e": int.from_bytes(_b64url(j["e"]), "big")}
    if alg == "ML-DSA-65":
        return {"alg": alg, "kid": j.get("kid"), "pub": _b64url(j["pub"])}
    return {"alg": str(alg), "kid": j.get("kid"), "unknown": True}


def load_key(path=TRUST):
    """The trusted keys (a list of dicts with "alg"), or None for a development build."""
    if not os.path.exists(path):
        return None
    with open(path) as f:
        j = json.load(f)
    return [_key(k) for k in j["keys"]] if isinstance(j.get("keys"), list) and j["keys"] else [_key(j)]


def _keys(key):
    if isinstance(key, tuple):  # (n, e), as older callers pass it
        return [{"alg": "RS256", "n": key[0], "e": key[1]}]
    return key


def verify_all(keys, msg, lic):
    """'' when every trusted key has a valid signature over msg, else what failed."""
    sigs = lic.get("signatures") if isinstance(lic.get("signatures"), list) else []
    for k in _keys(keys):
        if k.get("unknown"):
            return f"this runtime cannot check {k['alg']} signatures: update it"
        cands = [x for x in sigs if isinstance(x, dict) and x.get("alg") == k["alg"]
                 and (not k.get("kid") or not x.get("kid") or x["kid"] == k["kid"])]
        try:
            raw = [base64.b64decode(x.get("sig", ""), validate=True) for x in cands]
            if k["alg"] == "RS256" and lic.get("signature"):
                raw.append(base64.b64decode(lic["signature"], validate=True))
        except (TypeError, ValueError):
            return f"a {k['alg']} signature is not readable"
        if k["alg"] == "RS256":
            ok = any(verify((k["n"], k["e"]), msg, sig) for sig in raw)
        else:
            ok = any(mldsa.verify(k["pub"], msg, sig) for sig in raw)
        if not ok:
            return f"the {k['alg']} licence signature does not match" if raw else f"the licence has no {k['alg']} signature"
    return ""


def verify(key, msg, sig):
    n, e = key
    k = (n.bit_length() + 7) // 8
    t = DIGEST_INFO + hashlib.sha256(msg).digest()
    if len(sig) != k or k < len(t) + 11:
        return False
    s = int.from_bytes(sig, "big")
    if s >= n:
        return False
    want = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
    return hmac.compare_digest(pow(s, e, n).to_bytes(k, "big"), want)


def verify_bundle(root, trust=None):
    """(ok, lines): SHA256SUMS in the bundle folder is signed by a trusted RSA key and every file it
    lists is unchanged. Files the bundle did not ship (state, logs, __pycache__) are not checked.
    The same check with plain tools: openssl dgst -sha256 -verify signing-key.pem -signature
    SHA256SUMS.sig SHA256SUMS && sha256sum -c SHA256SUMS."""
    root = os.path.abspath(root)
    sums_p, sig_p = os.path.join(root, "SHA256SUMS"), os.path.join(root, "SHA256SUMS.sig")
    if not os.path.exists(sums_p) or not os.path.exists(sig_p):
        return False, ["no SHA256SUMS and SHA256SUMS.sig here: run this in the bundle folder (bundles before January 2027 have none)"]
    keys = load_key(trust or os.path.join(root, "korvena_edge", "trust.json"))
    if not keys:
        return False, ["no korvena_edge/trust.json: this is a development build, there is nothing to check against"]
    with open(sums_p, "rb") as f:
        sums = f.read()
    with open(sig_p, "rb") as f:
        sig = f.read()
    rsa = [k for k in _keys(keys) if k.get("alg") == "RS256"]
    if not any(verify((k["n"], k["e"]), sums, sig) for k in rsa):
        return False, ["SHA256SUMS is not signed by the Korvena key: do not install this bundle"]
    lines, bad = [f"signature: ok (Korvena key {', '.join(k.get('kid') or '?' for k in rsa)})"], 0
    for row in sums.decode("utf-8").splitlines():
        want, _, rel = row.partition("  ")
        if not rel:
            continue
        path = os.path.normpath(os.path.join(root, rel))
        if not path.startswith(root + os.sep):
            bad += 1
            lines.append(f"BAD path {rel}")
            continue
        try:
            h = hashlib.sha256()
            with open(path, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
            if h.hexdigest() != want:
                bad += 1
                lines.append(f"CHANGED {rel}")
        except OSError:
            bad += 1
            lines.append(f"MISSING {rel}")
    n = sum(1 for r in sums.decode("utf-8").splitlines() if "  " in r)
    lines.append(f"files: {n - bad} of {n} match" + ("" if not bad else ": do not install this bundle"))
    return bad == 0, lines


def check(key, lic, files, now=None):
    """lic is {"payload", "signature"}; files maps device.json and tests.json to their bytes.
    Returns a dict: state ok | grace | expired | invalid, release, licence_id, expires_at, days_left."""
    try:
        raw = base64.b64decode(lic["payload"], validate=True)
    except (KeyError, TypeError, ValueError):
        return {"state": "invalid", "message": "licence.json is not readable"}
    bad = verify_all(key, raw, lic) if isinstance(lic, dict) else "licence.json is not readable"
    if bad:
        return {"state": "invalid", "message": bad}
    try:
        p = json.loads(raw)
        exp = datetime.fromisoformat(p["expires_at"].replace("Z", "+00:00")).timestamp()
        release, want = int(p["release"]), p["files"]
    except (ValueError, KeyError, TypeError, AttributeError):
        return {"state": "invalid", "message": "the licence payload is malformed"}
    for name in FILES:
        got = hashlib.sha256(files.get(name) or b"").hexdigest()
        if not hmac.compare_digest(got, str(want.get(name, ""))):
            return {"state": "invalid", "message": f"{name} does not match the licence"}
    algs = sorted({k["alg"] for k in _keys(key)})
    model_sha = want.get("model.gguf") if isinstance(want.get("model.gguf"), str) else None
    return refresh({"algs": algs, "model_sha256": model_sha, "release": release, "licence_id": p.get("licence_id"), "expires_at": p["expires_at"],
                    "expires_ts": exp, "plan": p.get("plan"), "model_id": p.get("model_id"), "message": "",
                    "unit": p.get("unit") if isinstance(p.get("unit"), str) else None,
                    "units": p.get("units") if isinstance(p.get("units"), int) else None}, now)


def refresh(info, now=None):
    """Recompute days_left and ok / grace / expired: a running device crosses these lines."""
    if "expires_ts" in info:
        left = (info["expires_ts"] - (time.time() if now is None else now)) / 86400
        info["days_left"] = round(left, 1)
        info["state"] = "ok" if left >= 0 else "grace" if left >= -GRACE_DAYS else "expired"
    return info


def bundle_dir(device_path):
    return os.path.dirname(os.path.abspath(device_path))


def state_dir(device_path):
    """KORVENA_EDGE_STATE, else /var/lib/korvena-edge if writable, else <bundle root>/state."""
    d = os.environ.get("KORVENA_EDGE_STATE")
    if not d:
        d = "/var/lib/korvena-edge" if os.access("/var/lib/korvena-edge", os.W_OK) else \
            os.path.join(os.path.dirname(bundle_dir(device_path)), "state")
    return os.path.abspath(d)


def _read(path):
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return None


def select(device_path, state=None, trust=TRUST, now=None):
    """Pick what to run: the bundle's device files or the last applied update (state/current),
    whichever has a valid licence with the higher release. Returns (Device, info).
    The Device's base_dir is always the bundle's folder, where handlers.py and knowledge.jsonl live."""
    bundle = bundle_dir(device_path)
    key = load_key(trust)
    if key is None:
        return Device.load(device_path), {"state": "dev", "dir": bundle, "source": "bundle"}
    cur = os.path.join(state or state_dir(device_path), "current")
    cands = []
    for d, dev_file in ((bundle, device_path), (cur, os.path.join(cur, "device.json"))):
        if d == cur and not os.path.isdir(cur):
            continue
        files = {"device.json": _read(dev_file), "tests.json": _read(os.path.join(d, "tests.json"))}
        raw = _read(os.path.join(d, "licence.json"))
        try:
            info = check(key, json.loads(raw), files, now) if raw else \
                {"state": "invalid", "message": f"there is no licence.json in {d}"}
        except ValueError:
            info = {"state": "invalid", "message": "licence.json is not valid JSON"}
        info.update(dir=d, files=files, source="bundle" if d == bundle else "update")
        cands.append(info)
    # An update only counts if its licence is for the same model as the bundle's, so a
    # licence and files from another model (or another customer's) can't be swapped in.
    own = next((i.get("model_id") for i in cands if i["dir"] == bundle and i["state"] != "invalid"), None)
    for info in cands:
        if own and info["dir"] != bundle and info["state"] != "invalid" and info.get("model_id") != own:
            info.update(state="invalid", message="the update's licence is for a different model")
    cands.sort(key=lambda i: (i["state"] in VALID, i["state"] != "invalid", i.get("release") or 0,
                              i.get("expires_ts") or 0, i["dir"] == bundle), reverse=True)
    for info in cands:
        if info["dir"] == bundle:
            return Device.load(device_path), info
        try:
            return Device(json.loads(info["files"]["device.json"]), bundle), info
        except (ValueError, TypeError):  # DeviceError is a ValueError
            continue


def model_check(device_path, info):
    """(ok, message) for the bundle's model/model.gguf against the hash its licence signs.
    No model file, or a licence from before model hashes: ok. A mismatch: not ok, do not load it."""
    path = os.path.join(os.path.dirname(bundle_dir(device_path)), "model", "model.gguf")
    if not os.path.exists(path):
        return True, "no bundled model file"
    want = (info or {}).get("model_sha256")
    if not want:
        return True, "the licence does not pin the model file" if info.get("state") != "dev" else "development build"
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    if not hmac.compare_digest(h.hexdigest(), want):
        return False, "model/model.gguf does not match the hash in the licence: it was changed or damaged"
    return True, "model/model.gguf matches the licence"


def summary(info):
    refresh(info)
    return {k: info.get(k) for k in ("state", "release", "expires_at", "days_left")}


def describe(info):
    s = refresh(info)["state"]
    if s == "dev":
        return "licence: development build (no korvena_edge/trust.json), not checked"
    if s == "invalid":
        return f"licence: INVALID ({info.get('message')})"
    where = "the bundle" if info.get("source") == "bundle" else "an update"
    unit = f", production unit {info['unit']}" + (f" ({info['units']} machines)" if (info.get("units") or 1) > 1 else "") \
        if info.get("unit") else ""
    return (f"licence: {s}, release {info['release']} from {where}{unit}, updates until {info['expires_at']} "
            f"({info['days_left']:g} days left)")


def gate(info):
    """(fatal, message) for serve at start. message is empty when there is nothing to say."""
    s = refresh(info)["state"]
    if s == "dev":
        return False, "development build (no korvena_edge/trust.json): licence checks are off"
    if s == "invalid":
        return True, (f"Licence check failed: {info.get('message')}. The device files were changed or are not "
                      "from Korvena. Download the bundle again from Korvena and install it.")
    day = info["expires_at"][:10]
    if s in ("expired", "grace"):
        return False, (f"Note: the licence ended on {day}. The machine keeps working with the files and rules it has; "
                       "it takes no updates until it connects to the internet once and renews.")
    return False, ""
