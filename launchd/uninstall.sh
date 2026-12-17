#!/usr/bin/env bash
set -euo pipefail
for name in com.aura.assistant.server com.aura.assistant.mac com.anantkaya.assistant.server com.anantkaya.assistant.mac; do
  launchctl bootout "gui/$UID/$name" 2>/dev/null && echo "  stopped $name" || true
  rm -f "$HOME/Library/LaunchAgents/$name.plist"
done
echo "Auto-start hata diya."
