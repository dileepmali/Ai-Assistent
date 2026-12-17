"""Device pairing and token checks.

This server can run arbitrary commands on every device that joins it, so an
unauthenticated connection is the whole security story. The rules are:

  * A device joins exactly once, by presenting a short pairing code that the
    owner read off the server's own console. Codes are one-shot and expire.
  * Pairing hands back a long random token. The device stores it and presents
    it on every reconnect. Tokens are kept hashed, never in the clear.
  * A device can be revoked at any time, which drops its token permanently.
"""

import hashlib
import hmac
import json
import secrets
import time
from typing import Optional

from . import config


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _load() -> dict:
    if not config.DEVICES_FILE.exists():
        return {"devices": {}}
    try:
        return json.loads(config.DEVICES_FILE.read_text())
    except (json.JSONDecodeError, OSError):
        return {"devices": {}}


def _save(state: dict) -> None:
    tmp = config.DEVICES_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2))
    tmp.replace(config.DEVICES_FILE)
    config.DEVICES_FILE.chmod(0o600)


class Registry:
    """Who is allowed to connect, and the one-shot codes that let them in."""

    def __init__(self):
        self._state = _load()
        self._codes: dict[str, float] = {}  # code -> expiry timestamp
        # Pairing code 6 digit ka hai -- bina rate limit ke LAN pe koi
        # brute-force kar sakta hai. 5 galat koshish pe code hi mar jaata
        # hai aur 5 minute ka lock lagta hai; owner ko naya code banana
        # padega, jo sahi hai: kuch gadbad ho rahi hai.
        self._failed = 0
        self._locked_until = 0.0

    # ---- pairing codes -------------------------------------------------

    def new_pair_code(self) -> str:
        """Mint a code the owner types into a new device. Valid once.

        Naya code purane saare codes ko maar deta hai: ek waqt pe ek hi
        darwaza khula rehta hai.
        """
        code = f"{secrets.randbelow(10**6):06d}"
        self._codes = {code: time.time() + config.PAIR_CODE_TTL}
        self._failed = 0
        self._locked_until = 0.0
        return code

    def _consume_code(self, code: str) -> bool:
        if time.time() < self._locked_until:
            return False
        self._prune_codes()
        expiry = self._codes.pop(code, None)
        if expiry is not None and expiry > time.time():
            self._failed = 0
            return True
        self._failed += 1
        if self._failed >= 5:
            self._codes.clear()
            self._locked_until = time.time() + 300
            self._failed = 0
        return False

    def _prune_codes(self) -> None:
        now = time.time()
        self._codes = {c: e for c, e in self._codes.items() if e > now}

    # ---- devices -------------------------------------------------------

    def pair(self, code: str, device_id: str, name: str, platform: str) -> Optional[str]:
        """Trade a valid pairing code for a permanent device token."""
        if not self._consume_code(code):
            return None
        token = secrets.token_urlsafe(32)
        self._state["devices"][device_id] = {
            "name": name,
            "platform": platform,
            "token_hash": _hash(token),
            "paired_at": time.time(),
        }
        _save(self._state)
        return token

    def verify(self, device_id: str, token: str) -> bool:
        device = self._state["devices"].get(device_id)
        if not device:
            return False
        return hmac.compare_digest(device["token_hash"], _hash(token))

    def revoke(self, device_id: str) -> bool:
        if self._state["devices"].pop(device_id, None) is None:
            return False
        _save(self._state)
        return True

    def known(self) -> dict:
        """Paired devices, without their token hashes."""
        return {
            did: {k: v for k, v in d.items() if k != "token_hash"}
            for did, d in self._state["devices"].items()
        }
