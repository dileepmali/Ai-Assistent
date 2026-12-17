"""Gmail + Google Calendar connectors, on the owner's own Google account.

Same property as the OpenAI half (cloud.py): everything here is absent until
the owner connects it. No client file and no token means the skills never
reach the planner's catalog, and the assistant is exactly what it was before
-- a local, offline thing that controls the owner's devices.

The OAuth client belongs to the owner, not to this project. They make a
Google Cloud project, download a *desktop* client JSON into data/, and run
`./run.sh google-connect` once. That is the only arrangement that works for a
personal assistant with no server of its own: there is no shared client
secret to leak, no hosted redirect page, and the refresh token never leaves
this machine (data/, chmod 600, gitignored like every other secret here).

Scopes are the narrowest that do the job:
  gmail.modify    search/read mail and move it to Trash. It cannot delete
                  permanently and it cannot send -- both deliberate.
  gmail.send      sending, and nothing else. Separate so the owner can see
                  in the consent screen that sending is part of the deal.
  calendar.events list and create events on the owner's calendars. Not the
                  full calendar scope: no sharing settings, no deleting
                  whole calendars.
"""

import asyncio
import base64
import hashlib
import html
import json
import logging
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlencode

import httpx

from . import config
from shared import protocol

log = logging.getLogger("google")

SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/calendar.events",
]

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
GMAIL_API = "https://gmail.googleapis.com/gmail/v1/users/me"
CALENDAR_API = "https://www.googleapis.com/calendar/v3"

# Bulk trash is capped per call. A query that matches ten thousand mails is
# almost certainly a query the owner did not mean, and Trash is recoverable
# for 30 days but only if they notice. Preview first, then trash in batches.
MAX_TRASH = 500
# Bodies are read aloud / fed to a small model; a newsletter's full HTML is
# neither. Plain text past this is truncated with a note.
MAX_BODY_CHARS = 6000


class GoogleError(RuntimeError):
    """Anything Google-side that the owner should hear as a sentence."""


NOT_CONNECTED = (
    "Google connected nahi hai. Pehle README ke 'Gmail aur Calendar jodna' "
    "wale steps se data/google_client.json rakho, phir "
    "`./run.sh google-connect` chalao."
)


# ---- files on disk ------------------------------------------------------
#
# Both files live in data/ (gitignored) and are written the way memory.py
# writes: temp file, atomic replace, chmod 600. A crash mid-save must not
# leave a half-written token that looks connected and fails forever.


def _write_private(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2))
    tmp.replace(path)
    path.chmod(0o600)


def _read_json(path: Path) -> Optional[dict]:
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def load_client(path: Optional[Path] = None) -> Optional[dict]:
    """The owner's desktop OAuth client, or None if they have not made one.

    Google's download wraps everything in an "installed" key for desktop
    clients ("web" for the other kind, which cannot do loopback redirects
    the way this flow needs -- accepted anyway if the fields are there,
    because the error Google gives later is clearer than ours).
    """
    raw = _read_json(path or config.GOOGLE_CLIENT_FILE)
    if not raw:
        return None
    inner = raw.get("installed") or raw.get("web") or raw
    if not isinstance(inner, dict):
        return None
    client_id = str(inner.get("client_id") or "").strip()
    client_secret = str(inner.get("client_secret") or "").strip()
    if not client_id or not client_secret:
        return None
    return {"client_id": client_id, "client_secret": client_secret}


# ---- OAuth --------------------------------------------------------------


def pkce_pair() -> tuple[str, str]:
    """(verifier, challenge). PKCE means a stolen code alone is useless."""
    verifier = secrets.token_urlsafe(64)[:96]
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return verifier, challenge


def auth_url(client: dict, redirect_uri: str, state: str, challenge: str) -> str:
    params = {
        "client_id": client["client_id"],
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        # offline + consent is what makes Google hand over a refresh token.
        # Without both, the assistant would work for one hour and then
        # silently stop -- the worst possible failure mode for a connector.
        "access_type": "offline",
        "prompt": "consent",
    }
    return f"{AUTH_URL}?{urlencode(params)}"


class GoogleAuth:
    """Tokens for one Google account, refreshed without bothering anyone."""

    def __init__(self, client_file: Optional[Path] = None,
                 token_file: Optional[Path] = None,
                 transport: Optional[httpx.AsyncBaseTransport] = None):
        self.client_file = client_file or config.GOOGLE_CLIENT_FILE
        self.token_file = token_file or config.GOOGLE_TOKEN_FILE
        self._transport = transport
        self._client: Optional[httpx.AsyncClient] = None
        self._lock = asyncio.Lock()

    # -- state -----------------------------------------------------------

    def client(self) -> Optional[dict]:
        return load_client(self.client_file)

    def tokens(self) -> Optional[dict]:
        return _read_json(self.token_file)

    def connected(self) -> bool:
        tokens = self.tokens()
        return bool(self.client() and tokens and tokens.get("refresh_token"))

    def status(self) -> str:
        if not self.client():
            return ("Google client file nahi mili: "
                    f"{self.client_file} (README ke steps dekho)")
        tokens = self.tokens()
        if not tokens or not tokens.get("refresh_token"):
            return "Google client hai, par account connected nahi hai. " \
                   "`./run.sh google-connect` chalao."
        scopes = ", ".join(s.rsplit("/", 1)[-1] for s in
                           str(tokens.get("scope") or "").split())
        return f"Google connected hai. Permissions: {scopes or 'pata nahi'}"

    def save_tokens(self, payload: dict) -> dict:
        """Merge a token response into the stored tokens and persist it.

        A refresh response does not repeat the refresh token, so merging --
        not replacing -- is what keeps the long-lived half alive.
        """
        tokens = self.tokens() or {}
        tokens.update({k: v for k, v in payload.items() if v})
        if payload.get("expires_in"):
            tokens["expires_at"] = time.time() + float(payload["expires_in"])
        _write_private(self.token_file, tokens)
        return tokens

    def disconnect(self) -> bool:
        """Forget the tokens locally. Revoking at Google is separate."""
        try:
            self.token_file.unlink()
            return True
        except FileNotFoundError:
            return False

    # -- HTTP ------------------------------------------------------------

    def http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=30.0,
                                             transport=self._transport)
        return self._client

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _token_post(self, form: dict) -> dict:
        client = self.client()
        if not client:
            raise GoogleError(NOT_CONNECTED)
        resp = await self.http().post(TOKEN_URL, data={
            **form,
            "client_id": client["client_id"],
            "client_secret": client["client_secret"],
        })
        if resp.status_code >= 400:
            detail = resp.text[:300]
            log.warning("google token %s: %s", resp.status_code, detail)
            if "invalid_grant" in detail:
                # Revoked, expired (testing-mode apps lose refresh tokens
                # after 7 days), or the account password changed. Retrying
                # will never fix it; reconnecting will.
                raise GoogleError(
                    "Google ka connection expire ho gaya hai. "
                    "`./run.sh google-connect` dobara chalao.")
            raise GoogleError(f"Google ne mana kar diya ({resp.status_code}): {detail}")
        return resp.json()

    async def exchange_code(self, code: str, redirect_uri: str,
                            verifier: str) -> dict:
        payload = await self._token_post({
            "code": code,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
            "code_verifier": verifier,
        })
        if not payload.get("refresh_token"):
            raise GoogleError(
                "Google ne refresh token nahi diya. google-connect dobara "
                "chalao aur consent screen pe saari permissions allow karo.")
        return self.save_tokens(payload)

    async def access_token(self) -> str:
        tokens = self.tokens()
        if not tokens or not tokens.get("refresh_token"):
            raise GoogleError(NOT_CONNECTED)
        if tokens.get("access_token") and \
                float(tokens.get("expires_at") or 0) > time.time() + 60:
            return str(tokens["access_token"])
        async with self._lock:
            # Re-check inside the lock: three skills waking at once should
            # refresh once, not three times.
            tokens = self.tokens() or {}
            if tokens.get("access_token") and \
                    float(tokens.get("expires_at") or 0) > time.time() + 60:
                return str(tokens["access_token"])
            payload = await self._token_post({
                "grant_type": "refresh_token",
                "refresh_token": tokens["refresh_token"],
            })
            return str(self.save_tokens(payload)["access_token"])

    async def revoke(self) -> None:
        """Tell Google to kill the grant, then forget it here too."""
        tokens = self.tokens() or {}
        token = tokens.get("refresh_token") or tokens.get("access_token")
        if token:
            try:
                await self.http().post(REVOKE_URL, data={"token": token})
            except httpx.HTTPError as exc:
                # Local disconnect still happens: a token the owner asked to
                # drop must not survive because the network hiccuped. They
                # can also revoke at myaccount.google.com/permissions.
                log.warning("google revoke failed: %s", exc)
        self.disconnect()

    async def request(self, method: str, url: str, **kw) -> Any:
        """One authenticated API call, with a single refresh-and-retry on 401."""
        for attempt in range(2):
            token = await self.access_token()
            resp = await self.http().request(
                method, url,
                headers={"Authorization": f"Bearer {token}"}, **kw)
            if resp.status_code == 401 and attempt == 0:
                # Access token rejected before its expiry (revoked, clock
                # skew). Force one refresh rather than failing the skill.
                tokens = self.tokens() or {}
                tokens["expires_at"] = 0
                _write_private(self.token_file, tokens)
                continue
            if resp.status_code >= 400:
                detail = resp.text[:300]
                log.warning("google %s %s -> %s: %s",
                            method, url, resp.status_code, detail)
                raise GoogleError(
                    f"Google ne mana kar diya ({resp.status_code}): {detail}")
            return resp.json() if resp.content else {}
        raise GoogleError("Google baar baar mana kar raha hai.")


# ---- Gmail --------------------------------------------------------------


def _headers(message: dict) -> dict:
    out = {}
    for header in (message.get("payload") or {}).get("headers") or []:
        out[str(header.get("name", "")).lower()] = str(header.get("value", ""))
    return out


def _decode(data: str) -> str:
    padded = data + "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(padded).decode("utf-8", "replace")


def _body_text(payload: dict) -> str:
    """Plain text out of a MIME tree; HTML stripped only as a last resort."""
    plain, rich = [], []

    def walk(part: dict) -> None:
        mime = part.get("mimeType", "")
        data = (part.get("body") or {}).get("data")
        if data and mime == "text/plain":
            plain.append(_decode(data))
        elif data and mime == "text/html":
            rich.append(_decode(data))
        for child in part.get("parts") or []:
            walk(child)

    walk(payload or {})
    if plain:
        return "\n".join(plain).strip()
    if rich:
        text = re.sub(r"<[^>]+>", " ", "\n".join(rich))
        return re.sub(r"\s+", " ", html.unescape(text)).strip()
    return ""


class Gmail:
    def __init__(self, auth: GoogleAuth):
        self.auth = auth

    async def _list_ids(self, query: str, limit: int) -> list[str]:
        ids: list[str] = []
        page_token = ""
        while len(ids) < limit:
            params = {"q": query, "maxResults": min(100, limit - len(ids))}
            if page_token:
                params["pageToken"] = page_token
            payload = await self.auth.request(
                "GET", f"{GMAIL_API}/messages", params=params)
            ids += [m["id"] for m in payload.get("messages") or [] if m.get("id")]
            page_token = payload.get("nextPageToken") or ""
            if not page_token:
                break
        return ids[:limit]

    async def search(self, query: str = "", limit: int = 10) -> str:
        limit = max(1, min(int(limit or 10), 25))
        ids = await self._list_ids(query or "in:inbox", limit)
        if not ids:
            return "Is search pe koi email nahi mila."
        lines = [f"{len(ids)} email mile:"]
        for mid in ids:
            msg = await self.auth.request(
                "GET", f"{GMAIL_API}/messages/{mid}",
                params={"format": "metadata",
                        "metadataHeaders": ["From", "Subject", "Date"]})
            head = _headers(msg)
            lines.append(
                f"- [{mid}] {head.get('from', '?')} | "
                f"{head.get('subject', '(koi subject nahi)')} | "
                f"{head.get('date', '')}\n  {msg.get('snippet', '')[:160]}")
        return "\n".join(lines)

    async def read(self, message_id: str) -> str:
        mid = str(message_id or "").strip()
        if not mid:
            raise GoogleError("kaunsa email padhna hai? Pehle search karke id lo.")
        msg = await self.auth.request(
            "GET", f"{GMAIL_API}/messages/{mid}", params={"format": "full"})
        head = _headers(msg)
        body = _body_text(msg.get("payload") or {}) or msg.get("snippet", "")
        if len(body) > MAX_BODY_CHARS:
            body = body[:MAX_BODY_CHARS] + "\n...(aage ka hissa kaat diya)"
        return (f"From: {head.get('from', '?')}\n"
                f"Subject: {head.get('subject', '(koi subject nahi)')}\n"
                f"Date: {head.get('date', '')}\n\n{body}")

    async def trash_preview(self, query: str) -> str:
        query = str(query or "").strip()
        if not query:
            raise GoogleError("kya trash karna hai? Query batao, jaise "
                              "'category:promotions'.")
        ids = await self._list_ids(query, MAX_TRASH + 1)
        if not ids:
            return "Is query pe koi email nahi mila, trash karne ko kuch nahi."
        more = " (aur bhi hain, ek baar mein 500 hi honge)" \
            if len(ids) > MAX_TRASH else ""
        sample = await self.search(query, limit=3)
        return (f"Is query pe {min(len(ids), MAX_TRASH)} email trash honge"
                f"{more}. Kuch namoone:\n{sample}\n"
                "Trash se 30 din tak wapas aa sakte hain.")

    async def trash(self, query: str = "", message_id: str = "") -> str:
        if str(message_id or "").strip():
            ids = [str(message_id).strip()]
        else:
            query = str(query or "").strip()
            if not query:
                raise GoogleError("kya trash karna hai? Query ya email id batao.")
            ids = await self._list_ids(query, MAX_TRASH)
        if not ids:
            return "Koi email nahi mila, kuch trash nahi hua."
        # batchModify with TRASH is the recoverable delete. The permanent
        # delete endpoint is deliberately not used anywhere in this file.
        for start in range(0, len(ids), 100):
            await self.auth.request(
                "POST", f"{GMAIL_API}/messages/batchModify",
                json={"ids": ids[start:start + 100],
                      "addLabelIds": ["TRASH"],
                      "removeLabelIds": ["INBOX", "UNREAD"]})
        return (f"{len(ids)} email trash mein daal diye. "
                "30 din tak wapas la sakte ho.")

    async def send(self, to: str, subject: str, body: str) -> str:
        to, subject, body = (str(to or "").strip(), str(subject or "").strip(),
                             str(body or "").strip())
        if not to or "@" not in to:
            raise GoogleError("kisko bhejna hai? Sahi email address batao.")
        if not body:
            raise GoogleError("email mein likhna kya hai?")
        message = EmailMessage()
        message["To"] = to
        message["Subject"] = subject or "(koi subject nahi)"
        message.set_content(body)
        raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
        await self.auth.request("POST", f"{GMAIL_API}/messages/send",
                                json={"raw": raw})
        return f"Email bhej diya: {to} ko, subject '{message['Subject']}'."


# ---- Calendar -----------------------------------------------------------


def _parse_when(text: str, default: Optional[datetime] = None) -> datetime:
    """ISO text from the planner into an aware datetime.

    The planner is told to send ISO, but owners say "kal shaam 6 baje" and
    the model translates -- sometimes loosely. A naive time is read in the
    owner's local timezone, never UTC: an event silently five hours off is
    worse than one refused.
    """
    raw = str(text or "").strip()
    if not raw:
        if default is not None:
            return default
        raise GoogleError("kab? Date aur time batao, jaise 2026-12-20 18:00.")
    try:
        when = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        raise GoogleError(
            f"'{raw}' samajh nahi aaya. Date-time aise batao: 2026-12-20 18:00.")
    if when.tzinfo is None:
        when = when.astimezone()
    return when


def _when_text(event: dict, key: str) -> str:
    value = (event.get(key) or {})
    stamp = value.get("dateTime") or value.get("date") or ""
    try:
        when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return stamp
    return when.astimezone().strftime("%a %d %b, %I:%M %p")


class Calendar:
    def __init__(self, auth: GoogleAuth):
        self.auth = auth

    async def upcoming(self, days: int = 7, limit: int = 15) -> str:
        days = max(1, min(int(days or 7), 60))
        now = datetime.now(timezone.utc)
        payload = await self.auth.request(
            "GET", f"{CALENDAR_API}/calendars/primary/events",
            params={"timeMin": now.isoformat(),
                    "timeMax": (now + timedelta(days=days)).isoformat(),
                    "singleEvents": "true", "orderBy": "startTime",
                    "maxResults": max(1, min(int(limit or 15), 50))})
        events = payload.get("items") or []
        if not events:
            return f"Agle {days} din mein calendar khaali hai."
        lines = [f"Agle {days} din ke {len(events)} event:"]
        for event in events:
            where = event.get("location") or ""
            lines.append(f"- {_when_text(event, 'start')} — "
                         f"{event.get('summary', '(bina naam)')}"
                         + (f" ({where})" if where else ""))
        return "\n".join(lines)

    async def create(self, title: str, start: str, end: str = "",
                     description: str = "") -> str:
        title = str(title or "").strip()
        if not title:
            raise GoogleError("event ka naam kya rakhu?")
        begins = _parse_when(start)
        ends = _parse_when(end, default=begins + timedelta(hours=1))
        if ends <= begins:
            raise GoogleError("event khatam hone ka time shuru hone se pehle hai.")
        body: dict[str, Any] = {
            "summary": title,
            "start": {"dateTime": begins.isoformat()},
            "end": {"dateTime": ends.isoformat()},
        }
        if str(description or "").strip():
            body["description"] = str(description).strip()
        event = await self.auth.request(
            "POST", f"{CALENDAR_API}/calendars/primary/events", json=body)
        link = event.get("htmlLink") or ""
        return (f"Event bana diya: '{title}', "
                f"{begins.astimezone().strftime('%a %d %b, %I:%M %p')} se "
                f"{ends.astimezone().strftime('%I:%M %p')} tak."
                + (f"\n{link}" if link else ""))


# ---- the connector as the planner sees it -------------------------------

SPECS = [
    protocol.tool_spec(
        "search_email",
        "Search the owner's Gmail. Use for 'mere email check karo', "
        "'X ka email aaya kya', 'promotions kitne hain'. Query is Gmail "
        "search syntax: from:, subject:, category:promotions, is:unread, "
        "newer_than:7d. Empty query means the inbox.",
        {"query": "Gmail search query, optional",
         "limit": "how many to show, default 10"},
        timeout=60,
    ),
    protocol.tool_spec(
        "read_email",
        "Read one email in full by the id search_email showed in brackets.",
        {"message_id": "the id from search_email"},
        timeout=60,
    ),
    protocol.tool_spec(
        "email_trash_preview",
        "Count how many emails a Gmail query matches and show samples, "
        "WITHOUT deleting anything. Always use this before trash_email "
        "with a query, so the owner sees the count first.",
        {"query": "Gmail search query, e.g. category:promotions"},
        timeout=120,
    ),
    protocol.tool_spec(
        "trash_email",
        "Move emails to Gmail Trash (recoverable for 30 days). Give either "
        "a query (everything matching, up to 500) or one message_id. Use "
        "email_trash_preview first for a query.",
        {"query": "Gmail search query, optional",
         "message_id": "one email id, optional"},
        dangerous=True,
        timeout=180,
    ),
    protocol.tool_spec(
        "send_email",
        "Send an email from the owner's Gmail. Only when they clearly asked "
        "to send, with the recipient and words settled.",
        {"to": "recipient email address", "subject": "subject line",
         "body": "the full message text"},
        dangerous=True,
        timeout=60,
    ),
    protocol.tool_spec(
        "calendar_events",
        "List the owner's upcoming Google Calendar events.",
        {"days": "how many days ahead, default 7"},
        timeout=60,
    ),
    protocol.tool_spec(
        "create_event",
        "Create a Google Calendar event. start/end as ISO date-time, "
        "e.g. 2026-12-20T18:00. End defaults to one hour after start.",
        {"title": "event name", "start": "ISO start date-time",
         "end": "ISO end date-time, optional",
         "description": "notes, optional"},
        dangerous=True,
        timeout=60,
    ),
]

_SKILLS = {spec["name"] for spec in SPECS}


class GoogleConnectors:
    """Gmail + Calendar behind one connected-or-absent switch."""

    def __init__(self, auth: Optional[GoogleAuth] = None):
        self.auth = auth or GoogleAuth()
        self.gmail = Gmail(self.auth)
        self.calendar = Calendar(self.auth)

    def available(self) -> bool:
        return self.auth.connected()

    def banner(self) -> str:
        if self.available():
            return "Google on: Gmail + Calendar jude hain"
        return ("Google connected nahi hai -- email/calendar skills band hain "
                "(baaki sab chalega; jodne ke liye ./run.sh google-connect)")

    async def close(self) -> None:
        await self.auth.close()

    def specs(self) -> list[dict]:
        return list(SPECS) if self.available() else []

    async def run(self, skill: str, args: dict) -> str:
        if skill not in _SKILLS:
            raise ValueError(f"'{skill}' naam ka koi skill nahi hai")
        if not self.available():
            raise GoogleError(NOT_CONNECTED)
        if skill == "search_email":
            return await self.gmail.search(
                str(args.get("query") or ""),
                int(args.get("limit") or 10) if str(args.get("limit") or "").isdigit() else 10)
        if skill == "read_email":
            return await self.gmail.read(str(args.get("message_id") or ""))
        if skill == "email_trash_preview":
            return await self.gmail.trash_preview(str(args.get("query") or ""))
        if skill == "trash_email":
            return await self.gmail.trash(str(args.get("query") or ""),
                                          str(args.get("message_id") or ""))
        if skill == "send_email":
            return await self.gmail.send(str(args.get("to") or ""),
                                         str(args.get("subject") or ""),
                                         str(args.get("body") or ""))
        if skill == "calendar_events":
            days = args.get("days")
            return await self.calendar.upcoming(
                int(days) if str(days or "").isdigit() else 7)
        if skill == "create_event":
            return await self.calendar.create(
                str(args.get("title") or ""), str(args.get("start") or ""),
                str(args.get("end") or ""), str(args.get("description") or ""))
        raise ValueError(f"'{skill}' naam ka koi skill nahi hai")


# ---- connecting, from the terminal --------------------------------------
#
# Loopback redirect: a tiny HTTP server on 127.0.0.1 catches Google's
# redirect with the code. Desktop OAuth clients allow any loopback port,
# which is why this needs no pre-registered redirect URI and no hosted page.


def connect(auth: Optional[GoogleAuth] = None, open_browser: bool = True,
            timeout: float = 300.0) -> str:
    """Run the one-time consent flow. Returns a line for the owner."""
    import threading
    import webbrowser
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from urllib.parse import parse_qs, urlparse

    auth = auth or GoogleAuth()
    client = auth.client()
    if not client:
        return ("Google client file nahi mili.\n"
                f"README ke 'Gmail aur Calendar jodna' steps se client JSON "
                f"download karke yahan rakho:\n  {auth.client_file}\n"
                "Phir dobara chalao: ./run.sh google-connect")

    state = secrets.token_urlsafe(24)
    verifier, challenge = pkce_pair()
    caught: dict = {}

    class Catch(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - http.server's spelling
            query = parse_qs(urlparse(self.path).query)
            caught.update({k: v[0] for k, v in query.items() if v})
            body = ("<h2>Ho gaya. Ye tab band kar do, terminal pe wapas jao.</h2>"
                    if caught.get("code") else
                    "<h2>Connection nahi hua. Terminal pe wajah dekho.</h2>")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, *args):  # keep the terminal readable
            pass

    server = HTTPServer(("127.0.0.1", 0), Catch)
    redirect_uri = f"http://127.0.0.1:{server.server_address[1]}/"
    url = auth_url(client, redirect_uri, state, challenge)
    print("Browser mein Google consent khul raha hai. Na khule to ye link kholo:")
    print(url)
    if open_browser:
        webbrowser.open(url)
    thread = threading.Thread(target=server.handle_request, daemon=True)
    thread.start()
    thread.join(timeout)
    server.server_close()

    if not caught.get("code"):
        if caught.get("error"):
            return f"Google ne mana kar diya: {caught['error']}"
        return "Time khatam ho gaya, koi jawab nahi aaya. Dobara chalao."
    if caught.get("state") != state:
        # Someone else's redirect landed on our port. The code is not ours
        # to exchange.
        return "State match nahi hua -- suraksha ke liye rok diya. Dobara chalao."

    asyncio.run(auth.exchange_code(caught["code"], redirect_uri, verifier))
    return ("Google connected ho gaya. Server restart karo "
            "(./launchd/restart.sh), phir bolo: 'mere email check karo'.")


def main(argv: list[str]) -> int:
    command = argv[1] if len(argv) > 1 else "status"
    auth = GoogleAuth()
    if command == "connect":
        message = connect(auth)
        print(message)
        from .security import AuditLog
        AuditLog().record("google_connected", actor="cli",
                          result="ok" if auth.connected() else "failed")
        return 0
    if command == "status":
        print(auth.status())
        return 0
    if command == "disconnect":
        asyncio.run(auth.revoke())
        print("Google disconnect ho gaya. Server restart karo.")
        from .security import AuditLog
        AuditLog().record("google_disconnected", actor="cli", result="ok")
        return 0
    print("usage: python -m server.google {connect|status|disconnect}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main(__import__("sys").argv))
