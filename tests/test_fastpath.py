"""Fast-path routing: unambiguous commands skip the LLM entirely.

The screenshot bug: "battery kitni hai" waited on two Ollama round-trips
and timed out on a cold model. These must resolve in microseconds, in
Hinglish and Devanagari, and anything ambiguous must fall through.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server import fastpath

CATALOG = [
    {"name": "battery", "device_id": "mac-1", "device_name": "MacBook",
     "description": "", "args": {}},
    {"name": "set_volume", "device_id": "mac-1", "device_name": "MacBook",
     "description": "", "args": {"level": "0-100"}},
    {"name": "volume_up", "device_id": "mac-1", "device_name": "MacBook",
     "description": "", "args": {"by": "step"}},
    {"name": "volume_down", "device_id": "mac-1", "device_name": "MacBook",
     "description": "", "args": {"by": "step"}},
    {"name": "mute", "device_id": "mac-1", "device_name": "MacBook",
     "description": "", "args": {"on": "bool"}},
    {"name": "list_files", "device_id": "mac-1", "device_name": "MacBook",
     "description": "", "args": {"folder": "name"}},
    {"name": "open_app", "device_id": "mac-1", "device_name": "MacBook",
     "description": "", "args": {"name": "app"}},
    {"name": "system_stats", "device_id": "mac-1", "device_name": "MacBook",
     "description": "", "args": {}},
    {"name": "now_playing", "device_id": "mac-1", "device_name": "MacBook",
     "description": "", "args": {}},
    {"name": "pause_music", "device_id": "mac-1", "device_name": "MacBook",
     "description": "", "args": {}},
]

failed = 0


def ok(cond, label):
    global failed
    print(("ok: " if cond else "FAIL: ") + label)
    if not cond:
        failed += 1


def skill_of(text):
    plan = fastpath.match(text, CATALOG)
    return plan["skill"] if plan else None


# The exact screenshot sentences, garbled accumulation and all.
ok(skill_of("ही बैटरी कितनी है ये मुझे बताओ") == "battery",
   "devanagari battery")
ok(skill_of("battery kitni hai") == "battery", "hinglish battery")
ok(skill_of("battery batao") == "battery", "battery batao")

ok(skill_of("downloads mein kya hai") == "list_files", "downloads list")
ok(skill_of("volume 30 kar do") == "set_volume", "volume level")
plan = fastpath.match("volume 30 kar do", CATALOG)
ok(plan and plan["args"] == {"level": 30}, "volume level arg")
ok(skill_of("awaaz kam karo") == "volume_down", "volume down")
ok(skill_of("volume badhao") == "volume_up", "volume up")
ok(skill_of("chrome kholo") == "open_app", "open chrome")
ok(skill_of("कौनसा गाना बज रहा है") == "now_playing", "now playing devanagari")

plan = fastpath.match("abhi time kya hai", CATALOG)
ok(plan is not None and plan["skill"] == "" and "baje" in plan["reply"],
   "time answered directly")

# Ambiguous / not ours: must fall through to the brain.
ok(fastpath.match("battery baar baar gir jaati hai, kyu", CATALOG) is None,
   "complaint falls through")
ok(fastpath.match("battery batao aur chrome kholo", CATALOG) is None,
   "two intents fall through")
ok(fastpath.match("aaj ka mausam kaisa hai", CATALOG) is None,
   "weather falls through")
ok(fastpath.match("mera naam kya hai", CATALOG) is None,
   "personal question falls through")
ok(fastpath.match("wo wali file delete kar do", CATALOG) is None,
   "delete falls through")

# Two devices offer battery: unnamed is ambiguous, named resolves.
two = CATALOG + [{"name": "battery", "device_id": "phone-1",
                  "device_name": "iPhone", "description": "", "args": {}}]
ok(fastpath.match("battery kitni hai", two) is None,
   "two devices, unnamed -> brain asks")
plan = fastpath.match("mac ki battery kitni hai", two)
ok(plan is not None and plan["device_id"] == "mac-1",
   "two devices, mac named -> mac")

print(failed and f"{failed} failed" or "fastpath: all pass")
sys.exit(1 if failed else 0)
