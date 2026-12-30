#!/usr/bin/env bash
# Korvena Edge installer for Raspberry Pi 5, NVIDIA Jetson (JetPack 6) and Linux PCs.
#
#   sudo ./install.sh examples/printer        install with a device folder (device.json + handlers)
#   sudo ./install.sh --uninstall             remove the service (keeps /etc/korvena-edge and logs)
#
# What it does: checks the hardware and memory, installs Ollama if missing,
# loads the bundled fine-tuned model (model/) or downloads the one named in
# device.json, copies the runtime to
# /opt/korvena-edge, creates an access token and a systemd service that starts
# at boot. Afterwards open http://<device-ip>:8700 and paste the token.
# Options (environment): KORVENA_EDGE_MODEL, KORVENA_EDGE_PORT (8700),
# KORVENA_EDGE_HOST (0.0.0.0), SKIP_OLLAMA_INSTALL=1,
# KORVENA_EDGE_TLS=1 (playground over HTTPS with a self-signed certificate made on this device; the browser
#   warns once, compare the fingerprint the installer prints).
# Model somewhere else (a small board such as a Pi Zero 2 W or Pi 4 with little memory):
#   KORVENA_MODEL_URL=http://192.168.1.20:11434       Ollama on a PC at home or your own server
#   KORVENA_MODEL_URL=https://.../v1  KORVENA_MODEL_KEY=...   any OpenAI-compatible server
#   KORVENA_MODEL_URL=https://api.getkorvena.com/v1/compat/<api-key>/v1   hosted by Korvena
# Then no model is installed on the board; the safety checks still run on the board.
set -euo pipefail

PREFIX=/opt/korvena-edge
CONF=/etc/korvena-edge
LOGDIR=/var/log/korvena-edge
STATEDIR=/var/lib/korvena-edge
UNIT=/etc/systemd/system/korvena-edge.service
SVC_USER=korvena
HERE="$(cd "$(dirname "$0")" && pwd)"

say() { printf '\033[1m==> %s\033[0m\n' "$*"; }
die() { printf '\033[31mError: %s\033[0m\n' "$*" >&2; exit 1; }

if [ "$(uname -s)" != "Linux" ]; then
  die "this installer is for Linux devices. On a Mac, run it by hand:
  python3 -m korvena_edge run   (from the unzipped bundle; needs Ollama from https://ollama.com)"
fi
[ "$(id -u)" -eq 0 ] || die "run with sudo"

if [ "${1:-}" = "--uninstall" ]; then
  systemctl disable --now korvena-edge-voice korvena-edge 2>/dev/null || true
  rm -f "$UNIT" /etc/systemd/system/korvena-edge-voice.service; systemctl daemon-reload
  rm -rf "$PREFIX"
  say "Removed the service and $PREFIX. Config ($CONF), state ($STATEDIR), logs ($LOGDIR) and Ollama were kept."
  exit 0
fi

DEVDIR="${1:-}"
[ -n "$DEVDIR" ] || die "give the device folder, for example: sudo ./install.sh examples/printer"
DEVDIR="$(cd "$DEVDIR" && pwd)"
[ -f "$DEVDIR/device.json" ] || die "$DEVDIR has no device.json"

# ---- hardware ----
MODEL_STR="$(tr -d '\0' < /proc/device-tree/model 2>/dev/null || true)"
if [ -f /etc/nv_tegra_release ] || echo "$MODEL_STR" | grep -qi "jetson\|tegra"; then
  HW="jetson"
elif echo "$MODEL_STR" | grep -qi "raspberry pi"; then
  HW="raspberry-pi"
else
  HW="linux-$(uname -m)"
fi
RAM_GB=$(awk '/MemTotal/ {printf "%d", $2/1024/1024 + 0.5}' /proc/meminfo)
say "Hardware: ${MODEL_STR:-$HW} ($HW), ${RAM_GB} GB RAM"
case "$(uname -m)" in aarch64|arm64|x86_64) ;; *) die "unsupported CPU $(uname -m): needs 64-bit ARM or x86";; esac
if [ "$HW" = "raspberry-pi" ] && ! echo "$MODEL_STR" | grep -q "Raspberry Pi 5"; then
  echo "Warning: tested target is the Raspberry Pi 5. Older boards will be very slow."
fi
# ---- where the model runs ----
REMOTE_URL="${KORVENA_MODEL_URL:-}"
if [ -z "$REMOTE_URL" ] && [ -f "$CONF/env" ]; then
  # Installed before with a remote model: keep using it.
  REMOTE_URL="$(grep '^OLLAMA_URL=' "$CONF/env" | cut -d= -f2- | grep -v -E '^https?://(127\.0\.0\.1|localhost)(:|/|$)' || true)"
fi
if [ -n "$REMOTE_URL" ]; then
  case "$REMOTE_URL" in http://*|https://*) ;; *) die "KORVENA_MODEL_URL must start with http:// or https://";; esac
  SHOWN_URL="$(echo "$REMOTE_URL" | sed -E 's#(/v1/compat/)[^/]+#\1<key>#')"
  say "Model runs at $SHOWN_URL (nothing is installed on the board for it)"
  curl -s -o /dev/null --max-time 15 "$REMOTE_URL" || die "cannot reach $SHOWN_URL from this board"
else
  [ "$RAM_GB" -ge 4 ] || echo "Warning: ${RAM_GB} GB RAM. A 2B model needs about 3 GB free; expect swapping. A small board can use a model on another computer: see KORVENA_MODEL_URL at the top of this file."
fi

# ---- python ----
command -v python3 >/dev/null || die "python3 is missing (apt install python3)"
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' || die "needs Python 3.9 or newer"

# ---- model choice ----
MODEL="${KORVENA_EDGE_MODEL:-$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("model",""))' "$DEVDIR/device.json")}"
[ -n "$MODEL" ] || MODEL="qwen3.5:2b"
say "Model: $MODEL"

# ---- ollama ----
if [ -n "$REMOTE_URL" ]; then
  :
elif ! command -v ollama >/dev/null; then
  [ "${SKIP_OLLAMA_INSTALL:-0}" = "1" ] && die "Ollama is not installed and SKIP_OLLAMA_INSTALL=1"
  say "Installing Ollama (official installer from ollama.com; on Jetson it picks the CUDA build)"
  curl -fsSL https://ollama.com/install.sh | sh
fi
if [ -z "$REMOTE_URL" ]; then
systemctl enable --now ollama >/dev/null 2>&1 || true
for i in $(seq 1 30); do curl -fs http://127.0.0.1:11434/api/version >/dev/null && break; sleep 1; done
curl -fs http://127.0.0.1:11434/api/version >/dev/null || die "Ollama is not answering on 127.0.0.1:11434"
fi
if [ -n "$REMOTE_URL" ]; then
  [ -f "$HERE/model/model.gguf" ] && echo "Note: this bundle carries a fine-tuned model in model/. Load it on the model computer: cd model && ollama create $MODEL -f Modelfile"
elif [ -f "$HERE/model/model.gguf" ] && [ -f "$HERE/model/Modelfile" ]; then
  # A fine-tuned bundle carries its model: load it from this folder, no download.
  # The licence signs the model file's hash: refuse a changed or damaged file before loading it.
  ( cd "$HERE" && python3 -m korvena_edge verify-model --device "$HERE/device/device.json" ) || die "the bundled model file failed its check"
  say "Loading your fine-tuned model as $MODEL from $HERE/model (no download)"
  ( cd "$HERE/model" && ollama create "$MODEL" -f Modelfile ) || die "could not load the bundled model into Ollama"
else
  say "Downloading $MODEL (once; resumes if interrupted)"
  for i in 1 2 3 4 5; do ollama pull "$MODEL" && break; echo "retrying in 10 s"; sleep 10; done
fi
[ -n "$REMOTE_URL" ] || ollama list | awk '{print $1}' | grep -Eqx "$MODEL(:latest)?" || die "could not install $MODEL"
# A camera reading gauges and displays needs a vision model as well (on the model computer when remote).
VISION="$([ -n "$REMOTE_URL" ] || python3 -c 'import json,sys; c=json.load(open(sys.argv[1])).get("camera"); print(c.get("model","qwen2.5vl:3b") if c else "")' "$DEVDIR/device.json")"
if [ -n "$VISION" ]; then
  say "Downloading the vision model $VISION for the camera (once)"
  for i in 1 2 3 4 5; do ollama pull "$VISION" && break; echo "retrying in 10 s"; sleep 10; done
fi

# ---- GPIO (Raspberry Pi with wired parts) ----
if [ "$HW" = "raspberry-pi" ] && grep -q '"parts"' "$DEVDIR/device.json"; then
  say "Installing GPIO support (gpiozero, lgpio)"
  apt-get install -y -qq python3-gpiozero python3-lgpio >/dev/null
fi

# ---- files ----
id "$SVC_USER" >/dev/null 2>&1 || useradd --system --home "$PREFIX" --shell /usr/sbin/nologin "$SVC_USER"
for g in dialout gpio i2c spi video audio; do getent group "$g" >/dev/null && usermod -aG "$g" "$SVC_USER"; done
mkdir -p "$PREFIX" "$CONF" "$LOGDIR" "$STATEDIR"
rm -rf "$PREFIX/korvena_edge" "$PREFIX/device"
cp -r "$HERE/korvena_edge" "$PREFIX/"
cp -r "$DEVDIR" "$PREFIX/device"
chown -R root:root "$PREFIX"; chmod -R a+rX "$PREFIX"
chown "$SVC_USER" "$LOGDIR" "$STATEDIR"; chmod 750 "$STATEDIR"
# fleet.json holds the fleet token: readable by the service only.
if [ -f "$PREFIX/device/fleet.json" ]; then chown root:"$SVC_USER" "$PREFIX/device/fleet.json"; chmod 640 "$PREFIX/device/fleet.json"; fi

if [ ! -f "$CONF/env" ]; then
  TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"
  echo "KORVENA_EDGE_TOKEN=$TOKEN" > "$CONF/env"
fi
TOKEN="$(grep '^KORVENA_EDGE_TOKEN=' "$CONF/env" | cut -d= -f2-)"
# Settings below are rewritten on every install; the token is kept.
grep -v -E '^KORVENA_EDGE_(DEVICE|MODEL|HOST|PORT|LOG|STATE)=' "$CONF/env" \
  | { if [ -n "${KORVENA_MODEL_URL:-}" ]; then grep -v -E '^(OLLAMA_URL|KORVENA_LLM_KEY)='; else cat; fi; } > "$CONF/env.tmp" || true
if [ -n "${KORVENA_MODEL_URL:-}" ]; then
  echo "OLLAMA_URL=$KORVENA_MODEL_URL" >> "$CONF/env.tmp"
  [ -z "${KORVENA_MODEL_KEY:-}" ] || echo "KORVENA_LLM_KEY=$KORVENA_MODEL_KEY" >> "$CONF/env.tmp"
fi
cat >> "$CONF/env.tmp" <<EOF
KORVENA_EDGE_DEVICE=$PREFIX/device/device.json
KORVENA_EDGE_MODEL=$MODEL
KORVENA_EDGE_HOST=${KORVENA_EDGE_HOST:-0.0.0.0}
KORVENA_EDGE_PORT=${KORVENA_EDGE_PORT:-8700}
KORVENA_EDGE_LOG=$LOGDIR/calls.jsonl
KORVENA_EDGE_STATE=$STATEDIR
EOF
# ---- HTTPS for the playground (opt-in) ----
TLS_FP=""
if [ "${KORVENA_EDGE_TLS:-0}" = "1" ]; then
  command -v openssl >/dev/null 2>&1 || die "KORVENA_EDGE_TLS=1 needs openssl (sudo apt-get install -y openssl)"
  TLSDIR="$STATEDIR/tls"; mkdir -p "$TLSDIR"
  if [ ! -s "$TLSDIR/cert.pem" ] || [ ! -s "$TLSDIR/key.pem" ]; then
    H="$(hostname 2>/dev/null || echo korvena)"; IP0="$(hostname -I 2>/dev/null | awk '{print $1}')"
    openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 3650 -subj "/CN=$H.local" \
      -addext "subjectAltName=DNS:$H.local,DNS:$H,DNS:localhost,IP:127.0.0.1${IP0:+,IP:$IP0}" \
      -keyout "$TLSDIR/key.pem" -out "$TLSDIR/cert.pem" >/dev/null 2>&1 || die "could not make the HTTPS certificate"
  fi
  chown -R "$SVC_USER" "$TLSDIR"; chmod 700 "$TLSDIR"; chmod 600 "$TLSDIR/key.pem"
  TLS_FP="$(openssl x509 -in "$TLSDIR/cert.pem" -noout -fingerprint -sha256 | cut -d= -f2)"
  printf 'KORVENA_EDGE_TLS_CERT=%s\nKORVENA_EDGE_TLS_KEY=%s\n' "$TLSDIR/cert.pem" "$TLSDIR/key.pem" >> "$CONF/env.tmp"
fi
mv "$CONF/env.tmp" "$CONF/env"
chown root:"$SVC_USER" "$CONF/env"; chmod 640 "$CONF/env"

# ---- check before enabling ----
say "Checking device.json, the licence and the device connection"
( cd "$PREFIX" && sudo -u "$SVC_USER" env LG_WD="$LOGDIR" $(grep -v '^#' "$CONF/env" | xargs) python3 -m korvena_edge check --device "$PREFIX/device/device.json" ) \
  || die "check failed (see above); fix device.json, the licence or the device connection, then run the installer again"

# ---- service (starts at boot) ----
cat > "$UNIT" <<EOF
[Unit]
Description=Korvena Edge operator runtime
After=network-online.target ollama.service
Wants=network-online.target ollama.service

[Service]
User=$SVC_USER
EnvironmentFile=$CONF/env
WorkingDirectory=$PREFIX
# lgpio writes small notify files in its working directory; give it a writable one.
RuntimeDirectory=korvena-edge
Environment=LG_WD=/run/korvena-edge
# Licence renewals and fleet updates are kept here (KORVENA_EDGE_STATE).
StateDirectory=korvena-edge
ExecStart=/usr/bin/env python3 -m korvena_edge serve
Restart=always
RestartSec=3
NoNewPrivileges=true
ProtectSystem=strict
ReadWritePaths=$LOGDIR $STATEDIR
ProtectHome=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now korvena-edge

# ---- voice (when device.json has "voice") ----
VOICE_UNIT=/etc/systemd/system/korvena-edge-voice.service
if python3 -c 'import json,sys; sys.exit(0 if (json.load(open(sys.argv[1])).get("voice") or {}).get("enabled") else 1)' "$PREFIX/device/device.json"; then
  say "Setting up voice (offline speech in and out)"
  apt-get install -y -qq alsa-utils espeak-ng python3-venv unzip curl >/dev/null
  [ -x "$PREFIX/voice-venv/bin/python" ] || python3 -m venv --system-site-packages "$PREFIX/voice-venv"
  "$PREFIX/voice-venv/bin/pip" install -q vosk
  LANG_CODE="$(python3 -c 'import json,sys; print((json.load(open(sys.argv[1])).get("voice") or {}).get("language","en"))' "$PREFIX/device/device.json")"
  case "$LANG_CODE" in
    en) VOSK=vosk-model-small-en-us-0.15 ;;
    en-in) VOSK=vosk-model-small-en-in-0.4 ;;
    *) die "voice.language $LANG_CODE is not supported (en or en-in)" ;;
  esac
  # A different language than last time: fetch its model again.
  [ "$(cat "$PREFIX/vosk-model/.lang" 2>/dev/null)" = "$LANG_CODE" ] || rm -rf "$PREFIX/vosk-model"
  if [ ! -d "$PREFIX/vosk-model" ]; then
    curl -fsSL -o /tmp/vosk-model.zip "https://alphacephei.com/vosk/models/$VOSK.zip"
    unzip -q -o /tmp/vosk-model.zip -d /tmp/vosk && mv "/tmp/vosk/$VOSK" "$PREFIX/vosk-model"
    rm -rf /tmp/vosk /tmp/vosk-model.zip
    echo "$LANG_CODE" > "$PREFIX/vosk-model/.lang"
  fi
  chmod -R a+rX "$PREFIX/voice-venv" "$PREFIX/vosk-model"
  cat > "$VOICE_UNIT" <<VOICEUNIT
[Unit]
Description=Korvena Edge voice (mic and speaker)
After=korvena-edge.service sound.target
Requires=korvena-edge.service

[Service]
User=$SVC_USER
SupplementaryGroups=audio
EnvironmentFile=$CONF/env
WorkingDirectory=$PREFIX
ExecStart=$PREFIX/voice-venv/bin/python -m korvena_edge voice --vosk-model $PREFIX/vosk-model
Restart=always
RestartSec=5
NoNewPrivileges=true

[Install]
WantedBy=multi-user.target
VOICEUNIT
  systemctl daemon-reload
  systemctl enable --now korvena-edge-voice
  WAKE="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["voice"].get("wake_word","korvena"))' "$PREFIX/device/device.json")"
  echo "  Voice:       say \"$WAKE\", then your request. Emergency words work without it."
fi
sleep 2
systemctl is-active --quiet korvena-edge || { journalctl -u korvena-edge -n 30 --no-pager; die "service did not start"; }

IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
say "Korvena Edge is running and will start on every boot."
if [ "$KORVENA_EDGE_HOST" = "127.0.0.1" ]; then
  echo "  Playground:  only on this server. From your computer run"
  echo "               ssh -L ${KORVENA_EDGE_PORT:-8700}:127.0.0.1:${KORVENA_EDGE_PORT:-8700} ${SUDO_USER:-$(id -un 2>/dev/null || echo you)}@${IP:-<server-ip>}"
  echo "               then open http://127.0.0.1:${KORVENA_EDGE_PORT:-8700}"
else
  if [ -n "$TLS_FP" ]; then
    echo "  Playground:  https://${IP:-<device-ip>}:${KORVENA_EDGE_PORT:-8700}   (HTTPS, self-signed)"
    echo "  Certificate: SHA-256 $TLS_FP"
    echo "               your browser warns once; accept only if it shows this fingerprint"
  else
    echo "  Playground:  http://${IP:-<device-ip>}:${KORVENA_EDGE_PORT:-8700}   (KORVENA_EDGE_TLS=1 for HTTPS)"
  fi
fi
echo "  Token:       $TOKEN   (also in $CONF/env, readable by root)"
echo "  Logs:        journalctl -u korvena-edge -f   and   $LOGDIR/calls.jsonl"
echo "  Tests:       cd $PREFIX && python3 -m korvena_edge test --device device/device.json"
echo "The first answer after boot can take a while on a Raspberry Pi while the model loads."
