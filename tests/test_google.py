"""Tests for the Gmail + Calendar connectors, without a Google account.

Nothing here talks to Google. A MockTransport plays Google's half and the
tests pin down the shapes we send: the consent URL, the token exchange, the
refresh, the Gmail search/trash/send requests, the calendar calls. The two
properties that matter most get checked directly: not connected means the
skills are not advertised at all, and sending/trashing/creating are
dangerous, so the owner's confirmation stands in front of them.
"""

import asyncio
import base64
import json
import os
import stat
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["ASSISTANT_DATA"] = tempfile.mkdtemp(prefix="google-test-")

import httpx  # noqa: E402

from server import google as g  # noqa: E402
from server.knowledge import Knowledge  # noqa: E402

passed = failed = 0


def check(name, ok, detail=""):
    global passed, failed
    if ok:
        passed += 1
        print(f"[PASS] {name}")
    else:
        failed += 1
        print(f"[FAIL] {name}" + (f" -- {detail}" if detail else ""))


def run(coro):
    return asyncio.run(coro)


TMP = Path(tempfile.mkdtemp(prefix="google-files-"))
CLIENT_FILE = TMP / "google_client.json"
TOKEN_FILE = TMP / "google_token.json"
CLIENT_FILE.write_text(json.dumps({"installed": {
    "client_id": "test-client.apps.googleusercontent.com",
    "client_secret": "test-secret",
    "auth_uri": "https://accounts.google.com/o/oauth2/auth",
    "token_uri": "https://oauth2.googleapis.com/token",
    "redirect_uris": ["http://localhost"],
}}))


def make_auth(handler):
    return g.GoogleAuth(client_file=CLIENT_FILE, token_file=TOKEN_FILE,
                        transport=httpx.MockTransport(handler))


def seed_tokens(**over):
    tokens = {"refresh_token": "refresh-1", "access_token": "access-1",
              "expires_at": time.time() + 3600,
              "scope": " ".join(g.SCOPES)}
    tokens.update(over)
    g._write_private(TOKEN_FILE, tokens)
    return tokens


# ---- consent URL ---------------------------------------------------------

verifier, challenge = g.pkce_pair()
url = g.auth_url(g.load_client(CLIENT_FILE), "http://127.0.0.1:9999/",
                 "state-123", challenge)
query = parse_qs(urlparse(url).query)
check("consent url carries client, loopback redirect and state",
      query["client_id"][0].startswith("test-client")
      and query["redirect_uri"][0] == "http://127.0.0.1:9999/"
      and query["state"][0] == "state-123", url)
check("consent url asks offline + consent (that is what earns a refresh token)",
      query["access_type"][0] == "offline" and query["prompt"][0] == "consent")
check("scopes are the narrow three",
      set(query["scope"][0].split()) == set(g.SCOPES)
      and not any(s.endswith("/auth/gmail") or s.endswith("calendar")
                  for s in g.SCOPES), g.SCOPES)
check("pkce challenge is the sha256 of the verifier",
      challenge == base64.urlsafe_b64encode(
          __import__("hashlib").sha256(verifier.encode()).digest()
      ).rstrip(b"=").decode())

# ---- not connected --------------------------------------------------------

if TOKEN_FILE.exists():
    TOKEN_FILE.unlink()
auth = make_auth(lambda req: httpx.Response(500))
check("client file alone is not a connection", not auth.connected())
check("status says how to connect", "google-connect" in auth.status(),
      auth.status())

connectors = g.GoogleConnectors(auth)
check("not connected: no skills advertised", connectors.specs() == [])
knowledge = Knowledge(hub=None, brain=None, facts=None, reminders=None,
                      google=connectors)
names = [s["name"] for s in knowledge.specs()]
check("not connected: planner catalog has no google skills",
      not any(n in names for n in g._SKILLS), names)
try:
    run(connectors.run("search_email", {}))
    check("not connected: running a skill refuses clearly", False)
except g.GoogleError as exc:
    check("not connected: running a skill refuses clearly",
          "google-connect" in str(exc), exc)

# ---- token exchange + storage ---------------------------------------------

seen = {}


def token_handler(request):
    seen["url"] = str(request.url)
    seen["form"] = parse_qs(request.content.decode())
    return httpx.Response(200, json={
        "access_token": "access-new", "refresh_token": "refresh-new",
        "expires_in": 3600, "scope": " ".join(g.SCOPES),
        "token_type": "Bearer"})


auth = make_auth(token_handler)
run(auth.exchange_code("code-abc", "http://127.0.0.1:9999/", verifier))
check("exchange posts code, verifier and client to the token endpoint",
      seen["url"].startswith("https://oauth2.googleapis.com/token")
      and seen["form"]["code"][0] == "code-abc"
      and seen["form"]["code_verifier"][0] == verifier
      and seen["form"]["grant_type"][0] == "authorization_code", seen)
check("tokens stored, connected now", auth.connected())
mode = stat.S_IMODE(os.stat(TOKEN_FILE).st_mode)
check("token file is chmod 600", mode == 0o600, oct(mode))
check("expiry recorded from expires_in",
      g._read_json(TOKEN_FILE)["expires_at"] > time.time() + 3000)

# ---- refresh ---------------------------------------------------------------

seed_tokens(access_token="stale", expires_at=time.time() - 10)
refresh_forms = []


def refresh_handler(request):
    refresh_forms.append(parse_qs(request.content.decode()))
    return httpx.Response(200, json={"access_token": "access-fresh",
                                     "expires_in": 3600})


auth = make_auth(refresh_handler)
check("expired access token refreshes",
      run(auth.access_token()) == "access-fresh")
check("refresh uses the stored refresh token",
      refresh_forms[0]["grant_type"][0] == "refresh_token"
      and refresh_forms[0]["refresh_token"][0] == "refresh-1")
check("refresh does not lose the refresh token",
      g._read_json(TOKEN_FILE)["refresh_token"] == "refresh-1")
check("fresh token is reused, not refreshed again",
      run(auth.access_token()) == "access-fresh" and len(refresh_forms) == 1)


def dead_handler(request):
    return httpx.Response(400, json={"error": "invalid_grant"})


seed_tokens(expires_at=time.time() - 10)
try:
    run(make_auth(dead_handler).access_token())
    check("invalid_grant tells the owner to reconnect", False)
except g.GoogleError as exc:
    check("invalid_grant tells the owner to reconnect",
          "google-connect" in str(exc), exc)

# ---- Gmail -----------------------------------------------------------------

seed_tokens()
requests = []


def gmail_handler(request):
    requests.append(request)
    path = request.url.path
    if path.endswith("/messages") and request.method == "GET":
        return httpx.Response(200, json={"messages": [{"id": "m1"},
                                                       {"id": "m2"}]})
    if path.endswith("/messages/m1"):
        return httpx.Response(200, json={
            "id": "m1", "snippet": "Kal meeting hai",
            "payload": {"headers": [
                {"name": "From", "value": "Priya <priya@example.com>"},
                {"name": "Subject", "value": "Meeting"},
                {"name": "Date", "value": "Thu, 17 Dec 2026 10:00 +0530"}],
                "mimeType": "text/plain",
                "body": {"data": base64.urlsafe_b64encode(
                    "Kal 11 baje meeting hai.".encode()).decode()}}})
    if path.endswith("/messages/m2"):
        return httpx.Response(200, json={
            "id": "m2", "snippet": "Offer offer",
            "payload": {"headers": [
                {"name": "From", "value": "Shop <shop@example.com>"},
                {"name": "Subject", "value": "50% off"},
                {"name": "Date", "value": "Thu, 17 Dec 2026 09:00 +0530"}]}})
    if path.endswith("/messages/batchModify"):
        return httpx.Response(200, json={})
    if path.endswith("/messages/send"):
        return httpx.Response(200, json={"id": "sent-1"})
    return httpx.Response(404, json={"error": path})


connectors = g.GoogleConnectors(make_auth(gmail_handler))
check("connected: all seven skills advertised",
      {s["name"] for s in connectors.specs()} == g._SKILLS)
dangerous = {s["name"] for s in connectors.specs() if s.get("dangerous")}
check("send, trash and create-event need confirmation",
      dangerous == {"send_email", "trash_email", "create_event"}, dangerous)

out = run(connectors.run("search_email", {"query": "category:promotions"}))
check("search lists sender, subject and id",
      "Priya" in out and "Meeting" in out and "[m1]" in out, out)
check("search sends the query to Gmail",
      "category%3Apromotions" in str(requests[0].url)
      or "category:promotions" in str(requests[0].url), requests[0].url)
check("every call carries the bearer token",
      all(r.headers.get("Authorization") == "Bearer access-1"
          for r in requests))

out = run(connectors.run("read_email", {"message_id": "m1"}))
check("read returns headers and plain-text body",
      "Subject: Meeting" in out and "Kal 11 baje" in out, out)

out = run(connectors.run("email_trash_preview",
                         {"query": "category:promotions"}))
check("trash preview counts without deleting",
      "2 email trash honge" in out
      and not any("batchModify" in str(r.url) for r in requests), out)

out = run(connectors.run("trash_email", {"query": "category:promotions"}))
batch = [r for r in requests if "batchModify" in str(r.url)]
body = json.loads(batch[-1].content) if batch else {}
check("trash batch-modifies with TRASH label (recoverable, not delete)",
      body.get("addLabelIds") == ["TRASH"]
      and body.get("ids") == ["m1", "m2"], body)
check("trash reports the count", out.startswith("2 email trash"), out)

out = run(connectors.run("send_email", {
    "to": "priya@example.com", "subject": "Kal milte hain",
    "body": "Kal 11 baje office mein milte hain."}))
sent = [r for r in requests if str(r.url).endswith("/messages/send")]
raw = json.loads(sent[-1].content)["raw"] if sent else ""
decoded = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode(
    "utf-8", "replace")
check("send posts a raw RFC822 message with to/subject/body",
      "priya@example.com" in decoded and "Kal milte hain" in decoded
      and "office mein milte" in decoded, decoded[:300])

try:
    run(connectors.run("send_email", {"to": "priya", "body": "hi"}))
    check("send refuses a non-address", False)
except g.GoogleError:
    check("send refuses a non-address", True)

# ---- Calendar ---------------------------------------------------------------

cal_requests = []


def calendar_handler(request):
    cal_requests.append(request)
    if request.method == "GET":
        return httpx.Response(200, json={"items": [{
            "summary": "Dentist", "location": "Clinic",
            "start": {"dateTime": "2026-12-20T18:00:00+05:30"},
            "end": {"dateTime": "2026-12-20T19:00:00+05:30"}}]})
    return httpx.Response(200, json={
        "id": "ev1", "htmlLink": "https://calendar.google.com/event?eid=ev1"})


connectors = g.GoogleConnectors(make_auth(calendar_handler))
out = run(connectors.run("calendar_events", {"days": "7"}))
check("upcoming events listed with time and place",
      "Dentist" in out and "Clinic" in out, out)
params = parse_qs(urlparse(str(cal_requests[0].url)).query)
check("list asks for single events in start order",
      params.get("singleEvents") == ["true"]
      and params.get("orderBy") == ["startTime"], params)

out = run(connectors.run("create_event", {
    "title": "Assignment submit", "start": "2026-12-28T10:00",
    "description": "MUJ internal assignment"}))
created = json.loads(cal_requests[-1].content)
check("create posts title, start, default one-hour end, description",
      created["summary"] == "Assignment submit"
      and created["start"]["dateTime"].startswith("2026-12-28T10:00")
      and created["end"]["dateTime"].startswith("2026-12-28T11:00")
      and created["description"] == "MUJ internal assignment", created)
check("create reports back with the link", "calendar.google.com" in out, out)

try:
    run(connectors.run("create_event", {"title": "X", "start": "kal shaam"}))
    check("create refuses an unparseable time", False)
except g.GoogleError as exc:
    check("create refuses an unparseable time", "2026-12-20" in str(exc), exc)

# ---- disconnect -------------------------------------------------------------

seed_tokens()
revoked = []


def revoke_handler(request):
    revoked.append(parse_qs(request.content.decode()))
    return httpx.Response(200, json={})


auth = make_auth(revoke_handler)
run(auth.revoke())
check("disconnect revokes at Google and forgets locally",
      revoked and revoked[0]["token"][0] == "refresh-1"
      and not TOKEN_FILE.exists() and not auth.connected())

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
