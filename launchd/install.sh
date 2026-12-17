#!/usr/bin/env bash
# Make the assistant start with the Mac and stay up.
#
# Two launchd agents: one for the server, one for the Mac agent. They are
# separate so the agent can be restarted (after adding a skill) without
# dropping the server and every other device with it.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
LAUNCH_DIR="$HOME/Library/LaunchAgents"
mkdir -p "$LAUNCH_DIR" "$ROOT/data/logs"

write_agent() {
  local name="$1" program="$2" args="$3"
  cat > "$LAUNCH_DIR/$name.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$name</string>
  <key>ProgramArguments</key>
  <array>
    <string>$program</string>
$args
  </array>
  <key>WorkingDirectory</key><string>$ROOT</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$ROOT/data/logs/$name.log</string>
  <key>StandardErrorPath</key><string>$ROOT/data/logs/$name.log</string>
  <key>ProcessType</key><string>Interactive</string>
</dict>
</plist>
PLIST
  # bootout first so re-running this script upgrades a live agent cleanly.
  # It returns before the label is actually gone, and bootstrapping into a
  # still-unloading label fails with a bare "Input/output error", so wait for
  # the label to disappear rather than racing it.
  launchctl bootout "gui/$UID/$name" 2>/dev/null || true
  for _ in $(seq 1 50); do
    launchctl print "gui/$UID/$name" >/dev/null 2>&1 || break
    sleep 0.2
  done
  launchctl bootstrap "gui/$UID" "$LAUNCH_DIR/$name.plist"
  echo "  loaded $name"
}

echo "Installing launch agents..."
# Purane naam (com.anantkaya.*) wale agents hata do, warna do server chalenge.
for old in com.anantkaya.assistant.server com.anantkaya.assistant.mac; do
  launchctl bootout "gui/$UID/$old" 2>/dev/null || true
  rm -f "$LAUNCH_DIR/$old.plist"
done
# Goes through run.sh so the TLS decision lives in exactly one place.
write_agent "com.aura.assistant.server" "$ROOT/run.sh" \
"    <string>server</string>"

write_agent "com.aura.assistant.mac" "$ROOT/.venv/bin/python" \
"    <string>$ROOT/agents/mac/agent.py</string>"

cat <<DONE

Ho gaya. Assistant ab Mac ke saath khud chalu hoga.

  logs      : tail -f $ROOT/data/logs/*.log
  restart   : ./launchd/restart.sh
  hatana    : ./launchd/uninstall.sh
DONE
