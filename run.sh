#!/usr/bin/env bash
# Entry point for both halves of the assistant.
#   ./run.sh server        start the brain + device hub
#   ./run.sh mac           start the Mac agent
#   ./run.sh pair <code>   pair this Mac with a running server
set -euo pipefail

cd "$(dirname "$0")"
VENV=".venv"

if [ ! -d "$VENV" ]; then
  echo "First run: setting up the Python environment..."
  /opt/homebrew/bin/python3.11 -m venv "$VENV"
  "$VENV/bin/pip" install -q --upgrade pip
  "$VENV/bin/pip" install -q -r requirements.txt
  echo "Done."
fi

PY="$VENV/bin/python"
PORT="${ASSISTANT_PORT:-8765}"

# The client commands have to follow the server onto TLS, so the address they
# talk to depends on the same certificate the server command looks for.
if [ -f data/server.crt ] && [ -f data/server.key ]; then
  export ASSISTANT_URL="https://127.0.0.1:$PORT"
else
  export ASSISTANT_URL="http://127.0.0.1:$PORT"
fi

# Shared preamble for those commands: one call() that carries the owner key and
# skips verification -- the cert is self-signed and this only ever dials localhost.
CLIENT="
import json, os, ssl, sys, urllib.request
BASE = os.environ['ASSISTANT_URL']
CTX = ssl._create_unverified_context() if BASE.startswith('https') else None
def call(path, data=None, method=None):
    headers = {'X-Owner-Key': open('data/owner.key').read().strip()}
    if data is not None:
        headers['Content-Type'] = 'application/json'
    req = urllib.request.Request(BASE + path, data=data, method=method, headers=headers)
    return json.load(urllib.request.urlopen(req, timeout=180, context=CTX))
"

case "${1:-}" in
  server)
    # Serve over TLS when a certificate exists -- the phone needs a secure
    # context before its browser will offer the microphone.
    if [ -f data/server.crt ] && [ -f data/server.key ]; then
      exec "$VENV/bin/uvicorn" server.main:app --host 0.0.0.0 --port "$PORT" \
        --ws-max-size 33554432 \
        --ssl-certfile data/server.crt --ssl-keyfile data/server.key
    fi
    exec "$VENV/bin/uvicorn" server.main:app --host 0.0.0.0 --port "$PORT" \
      --ws-max-size 33554432 ;;
  key)    [ -n "${2:-}" ] || { echo "usage: ./run.sh key sk-..."; exit 1; }
          mkdir -p data && printf '%s' "$2" > data/openai.key && chmod 600 data/openai.key
          echo "Key save ho gayi: data/openai.key"
          echo "Ab chalao: ./launchd/restart.sh" ;;
  nokey)  rm -f data/openai.key && echo "Key hata di. Cloud features band. Server restart karo." ;;
  google-connect)    exec "$PY" -m server.google connect ;;
  google-status)     exec "$PY" -m server.google status ;;
  google-disconnect) exec "$PY" -m server.google disconnect ;;
  voice-setup)
          echo "Local saaf awaaz (Kokoro Hindi) setup ho rahi hai -- ek baar, ~200 MB, phir offline aur muft."
          "$VENV/bin/pip" install -q -r requirements-voice.txt
          exec "$PY" -m server.localtts ;;
  audit)    exec "$PY" -m server.security audit "${2:-30}" ;;
  security-check) exec "$PY" -m server.security check ;;
  https)  "$PY" -c "
from server import tls
cert, key = tls.generate()
print(f'Certificate banaya: {cert}')
print('Ab server restart karo. Phone pe pehli baar warning aayegi -- Advanced > Proceed dabao.')
" ;;
  nohttps) rm -f data/server.crt data/server.key && echo "TLS hata diya. Server restart karo." ;;
  mac)    exec "$PY" agents/mac/agent.py ;;
  test)   "$PY" tests/test_fastpath.py && "$PY" tests/test_brain.py && "$PY" tests/test_memory.py \
            && "$PY" tests/test_reminders.py \
            && "$PY" tests/test_battery_watch.py \
            && "$PY" tests/test_screen.py \
            && "$PY" tests/test_voice.py \
            && "$PY" tests/test_cloud.py \
            && "$PY" tests/test_models.py \
            && "$PY" tests/test_google.py \
            && "$PY" tests/test_security.py \
            && "$PY" tests/test_localtts.py \
            && { command -v node >/dev/null && node tests/test_mic_pick.mjs && node tests/test_voice_session.mjs || \
                 echo "node nahi mila -- mic picker test skip"; } \
            && "$PY" test_integration.py \
            && exec "$PY" tests/test_android.py ;;
  devices) exec "$PY" -c "$CLIENT"'
for d in call("/devices")["devices"]:
    state = "online " if d["online"] else "offline"
    print("%s  %-22s %s (%s)" % (state, d["device_id"], d["name"], d["platform"]))
' ;;
  revoke) exec "$PY" -c "$CLIENT"'
print(call("/revoke/" + sys.argv[1], method="POST"))
' "${2:?device id chahiye: ./run.sh revoke <device-id>}" ;;
  pair)   exec "$PY" agents/mac/agent.py --pair "${2:?pairing code chahiye: ./run.sh pair 123456}" ;;
  say)    shift; exec "$PY" -c "$CLIENT"'
try:
    print(call("/say", data=json.dumps({"text": " ".join(sys.argv[1:])}).encode())["reply"])
except Exception as exc:
    print("server se jawab nahi mila: %s" % exc)
    sys.exit(1)
' "$@" ;;
  *)      echo "usage: ./run.sh {server|mac|pair <code>|say <text>|key <sk-...>|nokey|google-connect|google-status|google-disconnect|voice-setup|audit|security-check|test|devices|revoke <id>|https|nohttps}"; exit 1 ;;
esac
