"""Tests for reading iMessage and WhatsApp, and for what happens after one lands.

The real databases are behind Full Disk Access and are somebody's actual
conversations, so nothing here reads them. Two stand-ins are built instead,
with the same schema and the same awkward shapes the real ones have: messages
whose text lives in an archived blob rather than the text column, WhatsApp
banners that name a group in the title and the writer in the subtitle, and
attachments with no words in them at all.

The second half is the part the owner actually notices -- a message arrives,
the assistant offers it, and "haan" or "iska reply karo" has to mean the
message and not be handed to a planner that never saw it.
"""

import asyncio
import os
import plistlib
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agents/mac"))
sys.path.insert(0, str(ROOT))

# The server writes device tokens and history, so point it somewhere scratch
# before importing it.
TMP = tempfile.mkdtemp(prefix="assistant-messages-test-")
os.environ["ASSISTANT_DATA"] = TMP

from skills import messages

passed = failed = 0


def check(name, ok, detail=""):
    global passed, failed
    if ok:
        passed += 1
        print(f"[PASS] {name}")
    else:
        failed += 1
        print(f"[FAIL] {name}  {detail}")


# ---- stand-in databases -------------------------------------------------

APPLE_EPOCH = 978307200


def _archived(text: str) -> bytes:
    """A blob shaped like the archive Messages puts an unsent-text body in."""
    raw = text.encode("utf-8")
    return (b"\x04\x0bstreamtyped\x81\xe8\x03\x84\x01\x40\x84\x84\x84"
            b"NSString\x01\x94\x84\x01+" + bytes([len(raw)]) + raw + b"\x86")


def build_chat_db(path: Path) -> None:
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE handle (ROWID INTEGER PRIMARY KEY, id TEXT);
        CREATE TABLE chat (ROWID INTEGER PRIMARY KEY, display_name TEXT);
        CREATE TABLE chat_message_join (chat_id INTEGER, message_id INTEGER);
        CREATE TABLE message (
            ROWID INTEGER PRIMARY KEY, date INTEGER, text TEXT,
            attributedBody BLOB, is_read INTEGER, is_from_me INTEGER,
            handle_id INTEGER);
    """)
    con.execute("INSERT INTO handle VALUES (1, '+919876543210')")
    con.execute("INSERT INTO handle VALUES (2, 'papa@icloud.com')")
    con.execute("INSERT INTO chat VALUES (1, '')")
    con.execute("INSERT INTO chat VALUES (2, 'Ghar wale')")

    now_ns = int((1_700_000_000 - APPLE_EPOCH) * 1_000_000_000)
    rows = [
        # plain text column, from a number
        (1, now_ns, "kya kar rahe ho", None, 0, 0, 1, 1),
        # text in the archive instead, in a named group
        (2, now_ns + 10 ** 9, None, _archived("khana kha liya?"), 0, 0, 2, 2),
        # something the owner sent -- never an arrival
        (3, now_ns + 2 * 10 ** 9, "haan abhi", None, 1, 1, 1, 1),
        # an attachment with no words
        (4, now_ns + 3 * 10 ** 9, "￼", None, 1, 0, 1, 1),
    ]
    for rowid, when, text, blob, is_read, is_from_me, handle, chat in rows:
        con.execute("INSERT INTO message VALUES (?,?,?,?,?,?,?)",
                    (rowid, when, text, blob, is_read, is_from_me, handle))
        con.execute("INSERT INTO chat_message_join VALUES (?,?)", (chat, rowid))
    con.commit()
    con.close()


def build_notify_db(path: Path) -> None:
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE app (app_id INTEGER PRIMARY KEY, identifier TEXT);
        CREATE TABLE record (rec_id INTEGER PRIMARY KEY, app_id INTEGER,
                             delivered_date REAL, data BLOB);
    """)
    con.execute("INSERT INTO app VALUES (1, 'net.whatsapp.WhatsApp')")
    con.execute("INSERT INTO app VALUES (2, 'com.apple.mail')")

    def note(titl, subt, body):
        return plistlib.dumps({"req": {"titl": titl, "subt": subt, "body": body}},
                              fmt=plistlib.FMT_BINARY)

    base = 1_700_000_000 - APPLE_EPOCH
    con.execute("INSERT INTO record VALUES (1, 1, ?, ?)",
                (base, note("Rahul", "", "kal aa rahe ho?")))
    con.execute("INSERT INTO record VALUES (2, 1, ?, ?)",
                (base + 60, note("Office Group", "Neha", "meeting 4 baje")))
    # A silenced banner with no body at all, and another app's notification.
    con.execute("INSERT INTO record VALUES (3, 1, ?, ?)",
                (base + 120, note("WhatsApp", "", "")))
    con.execute("INSERT INTO record VALUES (4, 2, ?, ?)",
                (base + 180, note("Mail", "", "ye WhatsApp ka nahi hai")))
    con.commit()
    con.close()


scratch = Path(TMP)
build_chat_db(scratch / "chat.db")
build_notify_db(scratch / "notify.db")
messages.CHAT_DB = scratch / "chat.db"
messages.NOTIFY_DB = scratch / "notify.db"


# ---- reading iMessage ---------------------------------------------------

items = messages.inbox(10)
check("only what somebody else sent is an arrival", len(items) == 2,
      f"{[m['body'] for m in items]}")
check("newest first", items[0]["id"] > items[1]["id"])
check("plain text is read", any(m["body"] == "kya kar rahe ho" for m in items))
check("archived text is read too",
      any(m["body"] == "khana kha liya?" for m in items),
      f"{[m['body'] for m in items]}")
check("an attachment with no words is skipped",
      all("￼" not in m["body"] for m in items))

group = next(m for m in items if m["id"] == 2)
one_to_one = next(m for m in items if m["id"] == 1)
check("a group is named by the group", group["sender"] == "Ghar wale")
check("but a reply goes to the person", group["reply_to"] == "papa@icloud.com")
check("a one-to-one is named by the handle", one_to_one["sender"] == "+919876543210")
check("unread is carried through", one_to_one["unread"] is True)
check("the time is a real one",
      abs(one_to_one["at"] - 1_700_000_000) < 5, one_to_one["at"])

check("unread count is counted", messages.unread_count() == 2,
      messages.unread_count())

# The watcher's cursor: only what arrived after the last one it saw.
check("nothing is new after the newest", messages.inbox(10, after=2) == [])
check("one is new after the one before it", len(messages.inbox(10, after=1)) == 1)


# ---- reading WhatsApp ---------------------------------------------------

notes = messages.whatsapp(10)
check("only WhatsApp banners are read", len(notes) == 2,
      f"{[n['sender'] for n in notes]}")
check("a silent banner with no body is skipped",
      all(n["body"] for n in notes))

chat = next(n for n in notes if "Office" in n["sender"])
check("a group banner names both", chat["sender"] == "Neha (Office Group)")
check("and replies to the group", chat["reply_to"] == "Office Group")
person = next(n for n in notes if n["sender"] == "Rahul")
check("a person's banner is theirs", person["body"] == "kal aa rahe ho?")
check("and replies to them", person["reply_to"] == "Rahul")
check("the banner cursor is the raw date", "cursor" in person)
check("nothing is new after the newest",
      messages.whatsapp(10, after=notes[0]["cursor"]) == [])


# ---- a locked or missing database says which it is ----------------------

missing = scratch / "not-here.db"
messages.CHAT_DB = missing
try:
    messages.inbox(1)
    check("a missing database is reported", False, "no error raised")
except RuntimeError as exc:
    check("a missing database is reported", "hai hi nahi" in str(exc), str(exc))

# A file that exists but cannot be opened is the Full Disk Access case, and
# has to name the permission rather than the file.
locked = scratch / "locked.db"
locked.write_bytes(b"not a database at all")
messages.CHAT_DB = locked
try:
    messages.inbox(1)
    check("a locked database names the permission", False, "no error raised")
except RuntimeError as exc:
    check("a locked database names the permission",
          "Full Disk Access" in str(exc) and sys.executable in str(exc), str(exc))

ok, why = messages.available()
check("available() says no when it cannot read", ok is False and "Full Disk" in why)
messages.CHAT_DB = scratch / "chat.db"
check("available() says yes when it can", messages.available()[0] is True)


# ---- "kya naya hai" when nothing can be read ----------------------------

# Both sources are behind the same permission, so a Mac without it fails twice
# for one reason -- and saying it twice reads as two separate problems.
kept_chat, kept_notify = messages.CHAT_DB, messages.NOTIFY_DB
messages.CHAT_DB = messages.NOTIFY_DB = locked
blocked = messages.updates()
check("the one reason is given once, not per source",
      blocked.count("nahi padh paya") == 1, blocked)
check("and both are named", "iMessage aur WhatsApp" in blocked, blocked)
check("email and calls are said to be missing, not silently skipped",
      "Email aur call" in blocked, blocked)

messages.CHAT_DB, messages.NOTIFY_DB = kept_chat, kept_notify
fine = messages.updates()
check("a working Mac reports what actually came in",
      "kya kar rahe ho" in fine and "kal aa rahe ho?" in fine, fine)
check("and counts the unread", "2 iMessage bina padhe" in fine, fine)


# ---- the skills are advertised ------------------------------------------

import skills as registry
registry.load_all()
names = {s["name"] for s in registry.specs()}
for name in ("read_messages", "read_whatsapp", "updates",
             "send_message", "send_whatsapp"):
    check(f"{name} is advertised", name in names)
sending = {s["name"]: s for s in registry.specs()}
check("sending an iMessage needs confirming", sending["send_message"]["dangerous"])
check("sending on WhatsApp needs confirming", sending["send_whatsapp"]["dangerous"])


# ---- what the server does when one arrives ------------------------------

from server import main
from server.hub import Device

# A stand-in Mac: only what it advertises matters here, because staging a
# reply never actually calls it.
main.hub._devices["test-mac"] = Device(
    device_id="test-mac", name="Test Mac", platform="macOS",
    skills=[{"name": "send_message", "args": {"who": "", "message": ""},
             "description": "", "dangerous": True},
            {"name": "send_whatsapp", "args": {"who": "", "message": ""},
             "description": "", "dangerous": True}],
    ws=None)


def arrive(source="iMessage", sender="Rahul", reply_to="+919876543210",
           body="kal aa rahe ho?"):
    main._message_arrived({"source": source, "sender": sender,
                           "reply_to": reply_to, "body": body})


def say(text):
    return asyncio.run(main.handle(text))


arrive()
check("an arriving message raises an alert",
      main.alerts and "Rahul" in main.alerts[-1]["text"], main.alerts[-1:])
check("the alert asks before reading it out",
      "Padhu?" in main.alerts[-1]["text"] and "kal aa rahe ho" not in main.alerts[-1]["text"],
      main.alerts[-1]["text"])

reply = say("haan")
check("'haan' reads the message out", "kal aa rahe ho?" in reply["reply"], reply)
check("and says who wrote it", "Rahul" in reply["reply"], reply)

arrive(body="ghar pe ho?")
check("'padho' works as well as 'haan'",
      "ghar pe ho?" in say("padho")["reply"])

arrive(body="kuch nahi")
check("'nahi' leaves it alone", "rehne diya" in say("nahi")["reply"].lower())

# An empty body is a notification with nothing in it -- there is nothing to
# offer and nothing to read out.
before = len(main.alerts)
arrive(body="")
check("an empty message raises nothing", len(main.alerts) == before)


# ---- replying to it -----------------------------------------------------

arrive(sender="Rahul", reply_to="+919876543210", body="kal aa rahe ho?")
say("haan")
staged = say("iska reply karo haan aa raha hoon")
check("a reply is staged, not sent", staged.get("needs_confirm") is True, staged)
check("with the message the owner dictated",
      main.pending_confirm["args"]["message"] == "haan aa raha hoon",
      main.pending_confirm)
check("to whoever wrote",
      main.pending_confirm["args"]["who"] == "+919876543210", main.pending_confirm)
check("over iMessage", main.pending_confirm["skill"] == "send_message")
main.pending_confirm = None; main.gate.clear()

# Misheard the same way every time: whisper writes "replay" and "repaly".
arrive(body="kahan ho?")
staged = say("usko replay kar do main aa raha hoon")
check("a misheard 'reply' still counts", staged.get("needs_confirm") is True, staged)
check("and the instruction is stripped off the message",
      main.pending_confirm["args"]["message"] == "main aa raha hoon",
      main.pending_confirm)
main.pending_confirm = None; main.gate.clear()

# A WhatsApp message must be answered on WhatsApp: the same words sent over
# iMessage reach a different person, or nobody at all.
arrive(source="WhatsApp", sender="Neha (Office Group)", reply_to="Office Group",
       body="meeting 4 baje")
say("iska jawab do theek hai")
check("a WhatsApp message is answered on WhatsApp",
      main.pending_confirm["skill"] == "send_whatsapp", main.pending_confirm)
check("addressed to the chat WhatsApp knows",
      main.pending_confirm["args"]["who"] == "Office Group", main.pending_confirm)
main.pending_confirm = None; main.gate.clear()

# "reply karo" with nothing after it is not a message, it is half a sentence.
arrive(body="aa jao")
asked = say("reply karo")
check("an empty reply asks what to write", "kya likhu" in asked["reply"].lower(), asked)
check("and nothing is staged yet", main.pending_confirm is None)
staged = say("thodi der mein aata hoon")
check("the next thing said becomes the message",
      main.pending_confirm and
      main.pending_confirm["args"]["message"] == "thodi der mein aata hoon",
      main.pending_confirm)
main.pending_confirm = None; main.gate.clear()
main.awaiting_reply = None

# The offer must not swallow a real instruction that happens to come next.
arrive(body="kya kar rahe ho")
main.offered_message = main.last_message
answer = say("battery kitni hai")
check("an instruction after the offer is not eaten by it",
      "padhu" not in answer["reply"].lower(), answer)


print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
