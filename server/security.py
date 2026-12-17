"""Audit log, approval binding, and secrets hygiene.

Teen cheezein yahan rehti hain, teeno ka ek hi kaam hai: jo kuch bada ho,
wo owner ko baad mein dikh sake, aur jo owner ne approve nahi kiya wo ho hi
na sake.

  * AuditLog -- data/audit.jsonl mein append-only record: dangerous skill
    maanga gaya, approve/deny/expire hua, chala ya fail hua, device pair ya
    revoke hua, secret badla. Args sanitized hote hain: email/message ka
    body, token, key, code kabhi nahi likha jaata.
  * ApprovalGate -- staged dangerous action exact args ke hash se bandha
    hota hai, 2 minute mein expire hota hai, aur ek hi baar use hota hai.
    Args badle to hash match nahi karega aur action ruk jaayega.
  * Secrets -- data/ ke secret files ki permissions (600, folder 700)
    startup pe check aur fix hoti hain. Google client JSON owner khud
    download karke rakhta hai, wo aksar 644 aata hai; yahi wo jagah hai
    jahan wo chup-chaap theek ho jaata hai.

Chalao:  ./run.sh audit [kitne]      -- recent entries
         ./run.sh security-check     -- permissions check/fix + report
"""

import copy
import hashlib
import json
import logging
import os
import re
import stat
import threading
import time
from pathlib import Path

from . import config

log = logging.getLogger("security")

AUDIT_FILE = config.DATA_DIR / "audit.jsonl"
APPROVAL_TTL = float(os.getenv("ASSISTANT_APPROVAL_TTL", "120"))
AUDIT_KEEP_DAYS = 90
AUDIT_MAX_LINES = 5000
_AUDIT_PRUNE_BYTES = 1_000_000

# Args ke ye naam kabhi audit mein nahi jaate -- sirf ye likha jaata hai ki
# cheez thi aur kitni lambi thi. Email ka body owner ka private hai; audit
# ka kaam "kya hua" batana hai, "kya likha tha" nahi.
_PRIVATE_KEYS = {"body", "message", "text", "content", "fact", "description",
                 "password", "token", "key", "secret", "code", "api_key",
                 "access_token", "refresh_token", "client_secret"}
_SECRET_SHAPES = [
    re.compile(r"sk-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"ya29\.[A-Za-z0-9_\-]+"),
    re.compile(r"1//[A-Za-z0-9_\-]{10,}"),
]


def redact(text: str) -> str:
    """Secret jaisi dikhne wali cheez ko log/audit se bahar rakho."""
    for shape in _SECRET_SHAPES:
        text = shape.sub("[redacted]", text)
    return text


def sanitize_args(args: dict | None) -> dict:
    """Audit ke liye args ka safe summary: naam aur chhoti values, body nahi."""
    clean = {}
    for key, value in (args or {}).items():
        if key.startswith("_"):
            continue
        if key.lower() in _PRIVATE_KEYS:
            clean[key] = f"[{len(str(value))} chars, not logged]"
        elif isinstance(value, str):
            clean[key] = redact(value)[:120]
        elif isinstance(value, (int, float, bool)) or value is None:
            clean[key] = value
        elif isinstance(value, (list, tuple)):
            clean[key] = f"[{len(value)} items]"
        elif isinstance(value, dict):
            clean[key] = sanitize_args(value)
        else:
            clean[key] = redact(str(value))[:120]
    return clean


def _args_hash(device_id: str, skill: str, args: dict) -> str:
    canonical = json.dumps({"device": device_id, "skill": skill, "args": args},
                           sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


class AuditLog:
    """Append-only JSONL. Likha gaya record badla nahi jaata, sirf prune hota hai."""

    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path else AUDIT_FILE
        self._lock = threading.Lock()

    def record(self, event: str, *, actor: str = "owner", skill: str = "",
               device: str = "", args: dict | None = None,
               result: str = "", detail: str = "") -> dict:
        entry = {
            "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "ts": round(time.time(), 3),
            "event": event,
            "actor": actor,
            "skill": skill,
            "device": device,
            "args": sanitize_args(args),
            "result": result,
            "detail": redact(detail)[:200],
        }
        try:
            with self._lock:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with open(self.path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
                self.path.chmod(0o600)
                if self.path.stat().st_size > _AUDIT_PRUNE_BYTES:
                    self._prune_locked()
        except OSError as exc:
            # Audit fail hone se asal kaam nahi rukna chahiye, lekin chup
            # bhi nahi rehna chahiye.
            log.warning("audit log nahi likha gaya: %s", exc)
        return entry

    def recent(self, count: int = 30) -> list[dict]:
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        entries = []
        for line in lines[-count:]:
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return entries

    def _prune_locked(self) -> None:
        """90 din se purana ya 5000 line se zyada -- dono kaat do."""
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return
        cutoff = time.time() - AUDIT_KEEP_DAYS * 86400
        kept = []
        for line in lines:
            try:
                if float(json.loads(line).get("ts", 0)) >= cutoff:
                    kept.append(line)
            except (json.JSONDecodeError, TypeError, ValueError):
                continue
        kept = kept[-AUDIT_MAX_LINES:]
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text("\n".join(kept) + ("\n" if kept else ""), encoding="utf-8")
        tmp.replace(self.path)
        self.path.chmod(0o600)

    def prune(self) -> None:
        with self._lock:
            if self.path.exists():
                self._prune_locked()


class ApprovalGate:
    """Ek staged dangerous action, hash-bound, short-lived, single-use.

    Owner "haan" bole to wahi action chalega jo dikhaya gaya tha -- args ki
    copy stage hoti hai aur hash verify hota hai, to beech mein kuch badla
    ho (bug ho ya koi aur turn) to approval fail ho jaayega, action nahi
    chalega. Der se bola gaya "haan" bhi nahi chalega: 2 minute baad staged
    action expire ho jaata hai.
    """

    def __init__(self, ttl: float = APPROVAL_TTL, clock=time.time):
        self.ttl = ttl
        self._clock = clock
        self._pending: dict | None = None

    def stage(self, device_id: str, skill: str, args: dict,
              actor: str = "owner") -> tuple[dict, dict | None]:
        """Stage karo. Returns (staged, superseded-or-None)."""
        superseded = self._pending
        staged_args = copy.deepcopy(args or {})
        self._pending = {
            "device_id": device_id,
            "skill": skill,
            "args": staged_args,
            "actor": actor,
            "_hash": _args_hash(device_id, skill, staged_args),
            "_expires": self._clock() + self.ttl,
        }
        return self._pending, superseded

    @property
    def pending(self) -> dict | None:
        return self._pending

    def clear(self) -> None:
        self._pending = None

    def resolve(self, approved: bool) -> tuple[str, dict | None]:
        """Owner ka jawab lagao. Returns (status, staged-or-None).

        status: "approved" | "denied" | "expired" | "tampered" | "none".
        Har haal mein pending clear hota hai -- approval ek hi baar ka hai,
        replay ka koi raasta nahi.
        """
        staged, self._pending = self._pending, None
        if staged is None:
            return "none", None
        if self._clock() > staged["_expires"]:
            return "expired", staged
        if _args_hash(staged["device_id"], staged["skill"],
                      staged["args"]) != staged["_hash"]:
            return "tampered", staged
        return ("approved" if approved else "denied"), staged


# ---- secrets -----------------------------------------------------------

# data/ mein jo kuch secret hai. Sab 600, folder 700. List yahan isliye hai
# taaki startup check, README aur test teeno ek hi sach bolen.
SECRET_FILES = ("owner.key", "openai.key", "devices.json",
                "google_client.json", "google_token.json", "server.key",
                "audit.jsonl", "usage.json")


def enforce_permissions(data_dir: Path | None = None) -> list[str]:
    """Loose permissions fix karo; jo fix kiya uski list wapas do."""
    data_dir = Path(data_dir) if data_dir else config.DATA_DIR
    fixed = []
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        if stat.S_IMODE(data_dir.stat().st_mode) != 0o700:
            data_dir.chmod(0o700)
            fixed.append(f"{data_dir.name}/ -> 700")
    except OSError as exc:
        log.warning("data folder ki permission fix nahi hui: %s", exc)
        return fixed
    for name in SECRET_FILES:
        path = data_dir / name
        try:
            if path.exists() and stat.S_IMODE(path.stat().st_mode) != 0o600:
                path.chmod(0o600)
                fixed.append(f"{name} -> 600")
        except OSError as exc:
            log.warning("%s ki permission fix nahi hui: %s", name, exc)
    # Env se bahar rakhe gaye Google files bhi utne hi secret hain.
    for path in (config.GOOGLE_CLIENT_FILE, config.GOOGLE_TOKEN_FILE):
        try:
            if path.exists() and stat.S_IMODE(path.stat().st_mode) != 0o600:
                path.chmod(0o600)
                fixed.append(f"{path.name} -> 600")
        except OSError:
            pass
    return fixed


def _main(argv: list[str]) -> int:
    audit = AuditLog()
    if argv and argv[0] == "check":
        fixed = enforce_permissions()
        if fixed:
            print("Permissions theek ki gayi:")
            for item in fixed:
                print(f"  {item}")
            audit.record("secret_permissions_fixed", actor="cli",
                         detail=", ".join(fixed))
        else:
            print("Sab secret files ki permissions theek hain (600, folder 700).")
        present = [n for n in SECRET_FILES if (config.DATA_DIR / n).exists()]
        print("data/ mein maujood secret files:", ", ".join(present) or "koi nahi")
        return 0
    count = int(argv[1]) if len(argv) > 1 and argv[1].isdigit() else 30
    entries = audit.recent(count)
    if not entries:
        print("Audit log khaali hai -- abhi koi bada kaam record nahi hua.")
        return 0
    for e in entries:
        bits = [e.get("at", ""), e.get("event", "")]
        if e.get("skill"):
            bits.append(e["skill"])
        if e.get("device"):
            bits.append(f"on {e['device']}")
        if e.get("result"):
            bits.append(f"-> {e['result']}")
        if e.get("args"):
            bits.append(json.dumps(e["args"], ensure_ascii=False))
        if e.get("detail"):
            bits.append(e["detail"])
        print("  ".join(bits))
    return 0


if __name__ == "__main__":
    import sys
    raise SystemExit(_main(sys.argv[1:]))
