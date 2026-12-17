#!/usr/bin/env bash
# Restart both agents -- use this after adding a skill.
set -euo pipefail
for name in com.aura.assistant.server com.aura.assistant.mac; do
  launchctl kickstart -k "gui/$UID/$name" && echo "  restarted $name"
done
