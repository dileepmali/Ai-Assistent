"""Tests for the security layer: audit log, approvals, secrets, pairing.

Koi network nahi, koi asli secret nahi -- sab temp folder mein hota hai.
Pin kiya gaya hai wo behaviour jispe bharosa hai: audit mein body/token
kabhi nahi jaata, approval exact args se bandha hai aur expire hota hai,
ek approval do baar nahi chalta, loose permissions fix hoti hain, aur
pairing code brute-force pe lock lagta hai.
"""

import json
import os
import stat
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from server import auth, security
from server.security import ApprovalGate, AuditLog, sanitize_args

passed = failed = 0


def check(name, ok, detail=""):
    global passed, failed
    if ok:
        passed += 1
        print(f"[PASS] {name}")
    else:
        failed += 1
        print(f"[FAIL] {name}" + (f" -- {detail}" if detail else ""))


tmp = Path(tempfile.mkdtemp())

# ---- audit log ----------------------------------------------------------

audit = AuditLog(tmp / "audit.jsonl")
audit.record("approval_requested", skill="send_email", device="server",
             args={"to": "a@b.com", "subject": "hi",
                   "body": "ye private hai, audit mein nahi jaana chahiye"},
             result="waiting")
audit.record("approval_approved", skill="send_email", device="server",
             args={"to": "a@b.com"}, result="approved")
entries = audit.recent(10)
check("audit entries likhe aur padhe gaye", len(entries) == 2, entries)
raw = (tmp / "audit.jsonl").read_text()
check("email body audit mein nahi gaya", "ye private hai" not in raw)
check("body ki jagah sirf lambai likhi hai", "not logged" in raw)
check("recipient aur subject audit mein hai",
      entries[0]["args"]["to"] == "a@b.com")
check("audit file 600 hai",
      stat.S_IMODE((tmp / "audit.jsonl").stat().st_mode) == 0o600)

audit.record("secret_changed", detail="key sk-1234567890abcdef set ki")
check("secret jaisi cheez detail se redact hui",
      "sk-1234567890abcdef" not in (tmp / "audit.jsonl").read_text())

check("sanitize token/key/code chhupaata hai",
      sanitize_args({"token": "abc", "code": "123456", "query": "from:x"})
      == {"token": "[3 chars, not logged]",
          "code": "[6 chars, not logged]", "query": "from:x"})

# Prune: purani entries jaati hain, nayi rehti hain.
old = {"at": "2020-01-01T00:00:00+0530", "ts": time.time() - 200 * 86400,
       "event": "purana", "actor": "owner", "skill": "", "device": "",
       "args": {}, "result": "", "detail": ""}
with open(tmp / "audit.jsonl", "a") as fh:
    fh.write(json.dumps(old) + "\n")
audit.prune()
events = [e["event"] for e in audit.recent(50)]
check("90 din se purani entry prune hui", "purana" not in events, events)
check("nayi entries prune ke baad bhi hain", "approval_approved" in events)

# ---- approval gate ------------------------------------------------------

now = [1000.0]
gate = ApprovalGate(ttl=120, clock=lambda: now[0])
staged, superseded = gate.stage("mac", "delete_file", {"path": "~/x.txt"})
check("pehli staging pe kuch supersede nahi hua", superseded is None)
status, got = gate.resolve(approved=True)
check("sahi waqt pe haan = approved", status == "approved" and got is staged)
status, _ = gate.resolve(approved=True)
check("wahi approval dobara nahi chalta (single-use)", status == "none")

gate.stage("mac", "delete_file", {"path": "~/x.txt"})
status, _ = gate.resolve(approved=False)
check("nahi = denied, aur pending clear", status == "denied"
      and gate.pending is None)

gate.stage("mac", "send_email", {"to": "a@b.com", "body": "hi"})
now[0] += 121
status, _ = gate.resolve(approved=True)
check("2 minute baad ka haan expire ho jaata hai", status == "expired")

now[0] = 2000.0
staged, _ = gate.stage("mac", "trash_email", {"query": "category:promotions"})
staged["args"]["query"] = "in:inbox"      # beech mein args badal diye
status, _ = gate.resolve(approved=True)
check("args badle to hash mismatch, action ruka", status == "tampered")

args = {"path": "~/y.txt"}
staged, _ = gate.stage("mac", "delete_file", args)
args["path"] = "~/z.txt"                  # bahar se badla, copy safe hai
status, got = gate.resolve(approved=True)
check("stage ki gayi copy bahar ke badlaav se safe hai",
      status == "approved" and got["args"]["path"] == "~/y.txt")

gate.stage("mac", "delete_file", {"path": "~/b.txt"})
staged2, superseded2 = gate.stage("mac", "delete_file", {"path": "~/c.txt"})
check("superseded action wapas milta hai audit ke liye",
      superseded2 is not None and superseded2["args"]["path"] == "~/b.txt")

# ---- secrets permissions ------------------------------------------------

data = tmp / "data"
data.mkdir()
(data / "openai.key").write_text("sk-test")
(data / "google_client.json").write_text("{}")
os.chmod(data, 0o755)
os.chmod(data / "openai.key", 0o644)
os.chmod(data / "google_client.json", 0o644)
fixed = security.enforce_permissions(data)
check("loose permissions fix hui", len(fixed) == 3, fixed)
check("folder 700, secret files 600",
      stat.S_IMODE(data.stat().st_mode) == 0o700
      and stat.S_IMODE((data / "openai.key").stat().st_mode) == 0o600
      and stat.S_IMODE((data / "google_client.json").stat().st_mode) == 0o600)
check("doosri baar kuch fix nahi hota",
      security.enforce_permissions(data) == [])

# ---- gitignore coverage -------------------------------------------------

ignore = (ROOT / ".gitignore").read_text()
for pattern in ("data/", "*.key", "google_client.json", "google_token.json",
                "audit.jsonl", "usage.json", "devices.json"):
    check(f".gitignore mein {pattern} hai", pattern in ignore)

# ---- pairing rate limit -------------------------------------------------

registry = auth.Registry()
code = registry.new_pair_code()
wrong = "000000" if code != "000000" else "111111"
for _ in range(5):
    registry.pair(wrong, "dev1", "Phone", "android")
check("5 galat koshish ke baad sahi code bhi nahi chalta (lock)",
      registry.pair(code, "dev1", "Phone", "android") is None)
code2 = registry.new_pair_code()
check("naya code lock kholta hai aur pair hota hai",
      registry.pair(code2, "dev1", "Phone", "android") is not None)
code3 = registry.new_pair_code()
code4 = registry.new_pair_code()
check("naya code purane ko maar deta hai",
      registry.pair(code3, "dev2", "Mac", "mac") is None
      and registry.pair(code4, "dev2", "Mac", "mac") is not None)

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
