"""Assistant server: the one process that the owner talks to and devices join.

Run it with:  ./run.sh server
"""

import asyncio
import datetime
import logging
import re
import time
import sys
from contextlib import asynccontextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi import (Depends, FastAPI, File, Form, Header, HTTPException,
                     Query, UploadFile, WebSocket, WebSocketDisconnect)
from fastapi.responses import (HTMLResponse, JSONResponse, PlainTextResponse,
                               Response)
from pydantic import BaseModel

from server import config
from server.auth import Registry
from server.brain import Brain
from server.cloud import Cloud
from server.google import GoogleConnectors
from server import fastpath, feed
from server.gpt import Unavailable
from server.hub import Device, Hub
from server import knowledge as knowledge_device
from server.knowledge import Knowledge
from server.memory import Facts, History
from server.reminders import Reminders
from server import (android_setup, icon, ios_setup, localtts, models, owner,
                    security, tls)
from server.voice import Ears
from shared import protocol

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(name)-8s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("server")

registry = Registry()
audit = security.AuditLog()
gate = security.ApprovalGate()
hub = Hub()
brain = Brain()
ears = Ears()
OWNER_KEY = owner.load_or_create()


def require_owner(key: str | None = Query(default=None),
                  x_owner_key: str | None = Header(default=None)):
    """Gate for anything that can act. Accepts the key as a header or ?key=."""
    if not (owner.matches(x_owner_key, OWNER_KEY) or owner.matches(key, OWNER_KEY)):
        raise HTTPException(status_code=401, detail="owner key galat ya missing hai")


@asynccontextmanager
async def lifespan(_: FastAPI):
    await knowledge.join()
    clock = asyncio.create_task(_watch_the_clock())
    watching = asyncio.create_task(cloud.watcher.loop())
    # In the background: the owner should not wait on it, but neither should
    # their first spoken sentence.
    listening = asyncio.create_task(ears.warm())
    warming = asyncio.create_task(brain.warm())
    fixed = security.enforce_permissions()
    if fixed:
        log.warning("secret permissions theek ki gayi: %s", ", ".join(fixed))
        audit.record("secret_permissions_fixed", actor="server",
                     detail=", ".join(fixed))
    code = registry.new_pair_code()
    ready = await brain.available()
    scheme = "https" if tls.exists() else "http"
    log.info("=" * 58)
    log.info("  assistant ready on port %s", config.PORT)
    log.info("  model %s: %s", config.MODEL,
             "loaded" if ready else "NOT FOUND -- run: ollama pull " + config.MODEL)
    log.info("  %s", cloud.banner())
    log.info("  %s", google.banner())
    log.info("  pairing code for a new device: %s  (valid %d min)",
             code, config.PAIR_CODE_TTL // 60)
    log.info("")
    log.info("  open the chat here:")
    log.info("    %s://127.0.0.1:%s/?key=%s", scheme, config.PORT, OWNER_KEY)
    log.info("  from your phone on the same wifi:")
    log.info("    %s://%s:%s/?key=%s", scheme, owner.lan_ip(), config.PORT, OWNER_KEY)
    log.info("")
    log.info("  iPhone setup (phone pe ye link kholo):")
    log.info("    %s://%s:%s/ios?key=%s", scheme, owner.lan_ip(), config.PORT, OWNER_KEY)
    log.info("")
    log.info("  to set up an Android phone, paste this into Termux:")
    log.info("    curl -sk '%s://%s:%s/setup.sh?key=%s' | sh",
             scheme, owner.lan_ip(), config.PORT, OWNER_KEY)
    log.info("=" * 58)
    yield
    warming.cancel()
    listening.cancel()
    clock.cancel()
    watching.cancel()
    await brain.close()
    await cloud.close()
    await google.close()


app = FastAPI(title="Personal Assistant", lifespan=lifespan)

# Short rolling memory so follow-ups like "wahi wala delete karo" still work.
# It lives on disk rather than in this list: the launchd agent restarts on
# every code change, and losing mid-conversation context to that is something
# the owner notices immediately.
HISTORY_TURNS = 12
history = History(HISTORY_TURNS)

# And the long-lived half: what the owner has asked to be remembered for good.
facts = Facts()

# Answering, looking things up and remembering are skills too -- they just
# happen to run here rather than on a device. Joining the hub is what puts
# them in front of the planner alongside everything the Mac and phone offer.
reminders = Reminders()

# The paid half. Built before Knowledge so its skills can be advertised at
# join time, and handed raise_alert so the watcher speaks through the same
# channel every other unprompted message uses.
cloud = Cloud(hub, ears, facts=facts, reminders=reminders,
              announce=lambda text, kind: raise_alert(text, kind))
# Gmail + Calendar, absent until the owner runs ./run.sh google-connect.
google = GoogleConnectors()
knowledge = Knowledge(hub, brain, facts, reminders,
                      recent=lambda: history.recent(), cloud=cloud,
                      google=google)

# Everything the assistant says without being asked first. The page polls for
# these rather than holding a socket open: an alert that arrives fifteen
# seconds late is still an alert, and a socket that has to survive sleep,
# wifi changes and a phone locking is a great deal of machinery for that.
alerts: list[dict] = []
ALERT_HISTORY = 30


def raise_alert(text: str, kind: str = "note") -> dict:
    alert = {"id": (alerts[-1]["id"] + 1 if alerts else 1),
             "text": text, "kind": kind, "at": time.time()}
    alerts.append(alert)
    del alerts[:-ALERT_HISTORY]
    log.info("alert: %s", text)
    return alert


async def _notify_devices(title: str, message: str) -> None:
    """Put it on the machine's own screen too.

    The browser tab is often closed, behind something, or on a phone in
    another room. A native notification is the one place the owner will see it
    without having gone looking.
    """
    for device in hub.connected():
        if device.skill("notify") is None:
            continue
        try:
            await hub.invoke(device.device_id, "notify",
                             {"title": title, "message": message})
        except Exception as exc:      # a device dropping mid-alert is not fatal
            log.warning("could not notify %s: %s", device.name, exc)


async def _watch_the_clock() -> None:
    """Fire reminders as they come due, forever.

    Twenty seconds is the resolution: fine for "shaam 6 baje", and cheap
    enough that it costs nothing to leave running all day.
    """
    while True:
        try:
            await asyncio.sleep(20)
            for item in reminders.due():
                text = f"Yaad dila raha hoon: {item['what']}"
                raise_alert(text, kind="reminder")
                _remember("assistant", text)
                await _notify_devices("Assistant", item["what"])
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # One bad reminder must not take the whole loop down with it.
            log.warning("reminder loop stumbled: %s", exc)

# A dangerous skill is staged in the ApprovalGate until the owner confirms
# it out loud. pending_confirm mirrors the gate for anything that only wants
# to look; the gate is the authority (hash-bound, 2-minute expiry, one use).
pending_confirm: dict | None = None


def _stage(device_id: str, skill: str, args: dict) -> dict:
    global pending_confirm
    staged, superseded = gate.stage(device_id, skill, args)
    if superseded is not None:
        audit.record("approval_superseded", skill=superseded["skill"],
                     device=superseded["device_id"], args=superseded["args"],
                     result="dropped")
    pending_confirm = staged
    audit.record("approval_requested", skill=skill, device=device_id,
                 args=args, result="waiting")
    return staged

YES = {"haan", "ha", "haa", "yes", "y", "ok", "okay", "karo", "kar do",
       "confirm", "sure", "theek hai", "thik hai", "yep"}
NO = {"nahi", "na", "no", "n", "cancel", "ruko", "rehne do", "stop", "mat karo"}

# Answers to "padhu?" that are not yes but mean it.
SHOW = {"padho", "padh do", "padh ke sunao", "sunao", "dikhao", "dikha do",
        "batao", "bata do", "kya likha hai", "read", "show", "read it"}


# ------------------------------------------------------- messages arriving

# What the assistant last announced, and whether it has offered to read it
# out. Both are here because the next thing the owner says needs them and the
# planner cannot supply either: "haan" names nothing, and "iska reply karo"
# names nobody. Neither sentence has ever been shown the message.
last_message: dict | None = None
offered_message: dict | None = None
awaiting_reply: dict | None = None


def _message_arrived(data: dict) -> None:
    """A device saw a message land. Offer it rather than reading it out.

    The body is deliberately held back. A message read aloud the moment it
    arrives is read to whoever is in the room, and the owner asked to be asked
    first -- so the alert says who wrote, and the words wait for a yes.
    """
    global last_message, offered_message
    sender = str(data.get("sender") or "kisi").strip() or "kisi"
    source = str(data.get("source") or "message").strip() or "message"
    body = str(data.get("body") or "").strip()
    if not body:
        return

    last_message = {"sender": sender, "source": source, "body": body,
                    "reply_to": str(data.get("reply_to") or sender).strip()}
    offered_message = last_message
    raise_alert(f"{sender} ka {source} aaya hai. Padhu?", kind="message")
    _remember("assistant", f"[{source} from {sender}]")


# "reply" survives being misheard better than most words -- whisper writes it
# as replay and repaly about as often as it gets it right.
_REPLY = re.compile(r"\b(repl[aey]{1,2}y?|jawab|jawaab|jvab)\b", re.I)
# Everything up to and including the word, plus whatever verb follows it, is
# the instruction. What is left is the message.
_REPLY_BODY = re.compile(
    r"^.*?\b(?:repl[aey]{1,2}y?|jawab|jawaab|jvab)\b\s*"
    r"(?:kar\s*do|karo|kar|de\s*do|do|dena|bhej\s*do|bhejo|mein?)?\s*"
    r"[:,\-]?\s*(?:ki\s+)?", re.I)


def _stage_reply(message: dict, body: str) -> dict:
    """Stage a reply to whoever wrote last, for the owner to confirm.

    It goes through the same confirmation as any other outgoing message rather
    than being sent on the strength of one sentence heard across a room. The
    skill is chosen from where the message came from: replying to a WhatsApp
    banner over iMessage would reach a different person entirely, or nobody.
    """
    skill = "send_whatsapp" if message["source"].lower() == "whatsapp" else "send_message"
    device = next((d for d in hub.connected() if d.skill(skill)), None)
    if device is None:
        return {"reply": f"{skill} wala device abhi connected nahi hai.", "ok": False}

    who = message.get("reply_to") or message["sender"]
    _stage(device.device_id, skill, {"who": who, "message": body})
    reply = f'{message["sender"]} ko bheju: "{body}"? Haan ya nahi.'
    _remember("assistant", reply)
    return {"reply": reply, "needs_confirm": True}


# ---------------------------------------------------------------- pairing

class PairRequest(BaseModel):
    code: str
    device_id: str
    name: str
    platform: str


@app.post("/pair")
async def pair(req: PairRequest):
    token = registry.pair(req.code, req.device_id, req.name, req.platform)
    if token is None:
        audit.record("device_pair_failed", actor="device", device=req.device_id,
                     detail=f"{req.name} ({req.platform})", result="refused")
        return {"ok": False, "error": "pairing code is wrong or expired"}
    log.info("paired new device: %s (%s)", req.name, req.platform)
    audit.record("device_paired", actor="device", device=req.device_id,
                 detail=f"{req.name} ({req.platform})", result="ok")
    return {"ok": True, "token": token}


@app.get("/devices", dependencies=[Depends(require_owner)])
async def devices():
    online = {d.device_id for d in hub.connected()}
    return {
        "devices": [
            {**info, "device_id": did, "online": did in online}
            for did, info in registry.known().items()
        ]
    }


# ------------------------------------------------------------- device link

@app.websocket("/ws/agent")
async def agent_socket(ws: WebSocket):
    await ws.accept()
    device: Device | None = None
    try:
        hello = await asyncio.wait_for(ws.receive_json(), timeout=15.0)
        if hello.get("type") != protocol.HELLO:
            await ws.send_json({"type": protocol.ERROR, "message": "expected hello"})
            await ws.close()
            return

        device_id = str(hello.get("device_id", ""))
        if not registry.verify(device_id, str(hello.get("token", ""))):
            log.warning("rejected unauthenticated device %r", device_id)
            await ws.send_json({"type": protocol.ERROR, "message": "bad device token"})
            await ws.close()
            return

        device = Device(
            device_id=device_id,
            name=str(hello.get("name") or device_id),
            platform=str(hello.get("platform") or "unknown"),
            skills=[s for s in hello.get("skills", []) if isinstance(s, dict) and s.get("name")],
            ws=ws,
        )
        await hub.join(device)
        await ws.send_json({"type": protocol.HELLO_OK, "server_name": config.SERVER_NAME})

        while True:
            msg = await ws.receive_json()
            kind = msg.get("type")
            if kind == protocol.RESULT:
                hub.resolve(device.device_id, str(msg.get("req_id", "")), {
                    "ok": bool(msg.get("ok")),
                    "output": msg.get("output"),
                    "error": msg.get("error"),
                })
            elif kind == protocol.EVENT:
                name = str(msg.get("name", ""))
                data = msg.get("data") or {}
                hub.record_event(device, name, data)
                # A device speaking unprompted is the assistant speaking
                # unprompted. Turn it into something the owner will actually
                # be shown rather than a line in a log nobody reads.
                if name == "message_arrived":
                    _message_arrived(data)
                    await _notify_devices(
                        f"{data.get('sender')} ka message",
                        str(data.get("body") or "")[:120])
                elif name == "battery_low":
                    raise_alert(f"{device.name} ki battery {data.get('level')}% "
                                f"reh gayi hai — charge laga do.", kind="battery")
                    await _notify_devices("Battery low",
                                          f"{data.get('level')}% baaki hai")
            elif kind == protocol.HELLO:
                # Not a reconnect -- the same socket saying its skill list
                # changed, which happens when a generated skill is loaded.
                # Updating in place keeps every pending call on this device
                # alive; re-joining would fail them all.
                device.skills = [s for s in msg.get("skills", [])
                                 if isinstance(s, dict) and s.get("name")]
                log.info("%s now advertises %d skills", device.name, len(device.skills))
            elif kind == protocol.PONG:
                pass

    except (WebSocketDisconnect, asyncio.TimeoutError):
        pass
    except Exception as exc:
        log.warning("agent socket error: %s", exc)
    finally:
        if device is not None:
            await hub.leave(device.device_id)


# ----------------------------------------------------------------- talking

class Say(BaseModel):
    text: str


@app.post("/say", dependencies=[Depends(require_owner)])
async def say(req: Say):
    return await handle(req.text)


@app.post("/ask", dependencies=[Depends(require_owner)])
async def ask(q: str = Form(...)):
    """Plain text in, plain text out -- the shape Apple Shortcuts speaks.

    Shortcuts can post a form field and pipe the response straight into "Speak
    Text" with no parsing step. Handing it JSON instead means the owner has to
    build a Get Dictionary Value action on a phone keyboard, which is exactly
    the kind of friction that stops a shortcut from ever getting made.
    """
    result = await handle(q)
    return PlainTextResponse(result["reply"])


# Whisper spells the wake word a different way almost every time, especially
# when the sentence around it is Hindi. Matching a family of spellings costs
# nothing and is the difference between hands-free working and not.
WAKE_WORDS = ("jarvis", "jaarvis", "jarwis", "jervis", "jarvees", "jaarvees",
              "jarvi", "javis", "\u091c\u093e\u0930\u094d\u0935\u093f\u0938",
              "\u091c\u093e\u0930\u0935\u093f\u0938")


def _wake(text: str) -> tuple[bool, str]:
    """(was the assistant named, what it was asked to do).

    The name itself is stripped before the sentence reaches the brain.
    """
    low = text.lower()
    for word in WAKE_WORDS:
        found = low.find(word)
        if found != -1:
            rest = text[found + len(word):]
            return True, rest.lstrip(" ,.!?-\u2013\u2014\u0964").strip()
    return False, ""


# The same sentence can reach here more than once: two browser tabs open on
# the same page, or the Mac and the phone in one room, each with its own
# microphone and each hearing the owner say it. Every copy is a real request
# as far as the server is concerned, so the volume gets set three times and
# the answer is read out three times over.
#
# Whichever copy arrives first wins, and the rest are dropped. Ten seconds is
# comfortably longer than the spread between copies of one sentence and far
# shorter than the gap before anybody deliberately repeats themselves.
ECHO_SECONDS = 10
_last_heard: tuple[str, float] = ("", 0.0)


def _normalise(text: str) -> list[str]:
    return [w for w in re.sub(r"[^\w\s]", " ", text.lower()).split() if w]


def _already_heard(text: str) -> bool:
    """Is this the same thing a different microphone just sent in?"""
    global _last_heard
    previous, when = _last_heard
    _last_heard = (text, time.time())

    if not previous or time.time() - when > ECHO_SECONDS:
        return False

    now_words, before_words = _normalise(text), _normalise(previous)
    if not now_words or not before_words:
        return False
    # Not an exact match: two microphones hear the same sentence slightly
    # differently -- "75%" from one and "75 percent" from the other -- so the
    # test is how much of it they agree on.
    shared = len(set(now_words) & set(before_words))
    overlap = shared / max(len(set(now_words)), len(set(before_words)))
    return overlap >= 0.8


# Turning hands-free on IS the instruction to listen. Requiring the name on
# top of that was the wrong call: the owner pressed the button, said "chrome
# pe youtube open karo", was heard perfectly, and nothing happened -- twice
# over, because the wake word is invisible until someone tells you about it.
# So the name is optional now. It is still stripped when it is used, because
# people do say it, but nothing waits for it.
@app.post("/listen", dependencies=[Depends(require_owner)])
async def listen(audio: UploadFile = File(...),
                 hands_free: str = Form(default="")):
    """Same conversation, spoken. Transcription happens on this machine."""
    heard = await ears.transcribe(await audio.read(), audio.filename or "clip.webm")
    if not heard:
        # Hands-free clips are cut by a silence detector, not by a person, so
        # an empty one is just a passing noise -- saying so every time would
        # fill the screen with complaints nobody asked for.
        if hands_free:
            return {"heard": "", "ignored": True}
        return {"heard": "", "reply": "Kuch sunai nahi diya, phir se bolo."}

    if _already_heard(heard):
        log.info("same sentence again within %ds -- another mic heard it too",
                 ECHO_SECONDS)
        return {"heard": heard, "ignored": True, "echo": True}

    if hands_free:
        named, command = _wake(heard)
        if config.WAKE_REQUIRED and not named:
            # Not addressed to the assistant. Answered silently rather than
            # with "naam lo": hands-free is on in a room, most of what the mic
            # picks up is people talking to each other, and an assistant that
            # objects to every one of those sentences is worse than one that
            # acts on them.
            log.info("heard %r but the name was not said -- ignoring", heard[:60])
            return {"heard": heard, "ignored": True, "unnamed": True}
        if named:
            # Said or not, the name is not part of the instruction.
            if not command:
                return {"heard": heard, "reply": "Haan, boliye.", "awake": True}
            heard = command

    result = await handle(heard)
    return {"heard": heard, **result}


# The owner complaining about something is not an instruction to do it again.
# "volume baar baar kam ho jata hai" was read as an action every single time,
# and the planner obliged: it saw "kam", called set_volume, and turned the
# volume down -- which is the thing being complained about. Saying it louder
# only made it worse, because every retelling contained the same word.
#
# The markers are all about-ness rather than instruction: something that
# happens, that should not happen, that was already said. A command never
# needs them. Getting this wrong costs one answer instead of one silent
# change nobody asked for, so it is deliberately eager.
_COMPLAINT = re.compile(
    r"\bho\s*(raha|rahi|rahe|jata|jaata|jati|jaati|gaya|gayi)\b"
    r"|\bnahi\s*(hona|honi|karna|karni)\s*chahiye\b"
    r"|\bkyun?\b|\bkyo\b|\bwhy\b"
    r"|\bbaar\s*baar\b|\bbarbar\b|\bphir\s*se\s*(wahi|waise)\b"
    r"|\b(bola|bataya|kaha)\s*(tha|thi)\b|\bsamajh\s*(gaye|aaya)\b",
    re.I)


# The mirror image of the complaint guard, and it exists for a worse failure.
# "volume kitna hai" was read as a question rather than an instruction, so it
# went to the chat model, which has never seen this Mac and cannot see it now
# -- and which answered "50%" while the volume was 90. Asked again it said 40.
#
# Nothing about that reads as a bug from the outside. The owner sets the volume
# to 90, hears "volume 40", sets it again, hears another number, and reasonably
# concludes the assistant keeps changing it. It never touched it once.
#
# A number on the owner's own machine has exactly one honest source: going and
# looking. So a question that names one is forced down the device path whatever
# the small model decided.
_READING = re.compile(
    r"\b(volume|awaaz|awaz|aawaz|sound|battery|charge|brightness|"
    r"storage|space|disk|memory|ram|cpu|uptime|wifi|network|"
    r"clipboard|screen)\b",
    re.I)

# Without this, "volume kam karo" would match too -- but that is already an
# action, so the guard never sees it. This is only about telling a question
# that wants a reading from a question that wants a conversation.
_WANTS_A_READING = re.compile(
    r"\b(kitn[aiey]|kya|kaun|batao|bata|status|check|dikha|padho|hai\?*$)\b",
    re.I)


def _asks_for_a_reading(text: str) -> bool:
    return bool(_READING.search(text) and _WANTS_A_READING.search(text))


def _is_complaint(text: str) -> bool:
    """Is the owner telling the assistant off rather than telling it to act?"""
    return bool(_COMPLAINT.search(text))


# One sentence can ask for two things -- "volume 30 kar do aur chrome kholo".
# Three is as far as this goes: past that a small model has usually lost the
# thread rather than found a fourth step.
MAX_STEPS = 3

# Two skills both "play something" and differ only in where it comes from,
# which is exactly the distinction a small model cannot hold. Told "YouTube pe
# song play karo" it reached for the Apple Music library three times running,
# whatever the skill descriptions said. But the owner naming a service is not
# a hint to be weighed -- it is the answer, and it can be read off the
# sentence without asking anybody.
SERVICE_ROUTES = [
    (re.compile(r"\byou\s?-?tube\b|\byt\b", re.I),
     {"play_music": "play_on_youtube",
      "play_video": "play_on_youtube"}),
]


# "Elvish Yadav ka song play karo" reaches the skill as query "Elvish Yadav",
# because the planner treats "song" as part of the instruction rather than
# part of what to search for. On a music library that is fine; typed into
# YouTube it returns whatever that name appears in -- a red carpet interview,
# in the first thing tried.
_MEDIA_WORD = re.compile(r"\b(song|gaana|gana|music|video|track|movie|trailer)\b", re.I)


def _honour_named_service(text: str, plan: dict) -> None:
    for names, swaps in SERVICE_ROUTES:
        if not names.search(text):
            continue
        better = swaps.get(plan["skill"])
        if not better:
            continue
        log.info("owner said the service out loud -- %s instead of %s",
                 better, plan["skill"])
        plan["skill"] = better

        said = _MEDIA_WORD.search(text)
        query = str(plan["args"].get("query") or "").strip()
        if said and query and not _MEDIA_WORD.search(query):
            plan["args"]["query"] = f"{query} {said.group(1).lower()}"


# Three volume skills is one more than a small model can tell apart. Told
# "volume 10% karo" it reached for volume_down and took ten off, because the
# sentence ends in "karo" and two of the three skills are about changing the
# volume by an amount. But a number said out loud is not a hint to be weighed
# against the skill descriptions -- it is the answer, and which kind of number
# it is can be read straight off the sentence.
#
#   "volume 10% karo"      -> 10, exactly            (a level: % says so)
#   "volume 80 pe kar do"  -> 80, exactly            (a level: "pe" says so)
#   "volume 10 kam karo"   -> ten quieter            (a step: "kam" says so)
#   "awaaz badhao"         -> one step louder        (a step, no number)
#   "volume 75 karo"       -> 75, exactly            (a number and nothing else)
_LEVEL_MARKED = re.compile(r"\b(\d{1,3})\s*(?:%|percent|pe\b|par\b)", re.I)
_ANY_NUMBER = re.compile(r"\b(\d{1,3})\b")
_QUIETER = re.compile(r"\b(kam|km|ghata\w*|halk\w+|dhim\w+|down|decrease|lower|reduce)\b", re.I)
_LOUDER = re.compile(r"\b(badha\w*|zyada|tez|full|up|increase|raise|louder)\b", re.I)

VOLUME_SKILLS = ("set_volume", "volume_up", "volume_down")


def _honour_said_level(text: str, plan: dict) -> None:
    """Let the number the owner said decide, not the skill the model liked."""
    if plan["skill"] not in VOLUME_SKILLS:
        return

    marked = _LEVEL_MARKED.search(text)
    number = marked or _ANY_NUMBER.search(text)
    quieter, louder = _QUIETER.search(text), _LOUDER.search(text)
    was = plan["skill"]

    # A step, because they said which way to move.
    if (quieter or louder) and not marked:
        plan["skill"] = "volume_down" if quieter else "volume_up"
        plan["args"] = {"by": int(number.group(1))} if number else {}
    elif number:
        plan["skill"] = "set_volume"
        plan["args"] = {"level": max(0, min(100, int(number.group(1))))}
    else:
        return

    if plan["skill"] != was:
        log.info("owner said it plainly -- %s%s instead of %s", plan["skill"],
                 plan["args"] or "", was)


def _locate(plan: dict) -> tuple[object, dict | None, str]:
    """Find the device and skill a plan names, or say what is wrong.

    The planner copies device ids out of the catalog and gets one wrong now
    and then, and it puts a real skill on the wrong device more often than
    that. Neither is ambiguous when only one connected device offers the
    skill, so both are corrected here rather than refused.
    """
    device = hub.get(plan["device_id"])
    if device is None:
        owners = [d for d in hub.connected() if d.skill(plan["skill"])]
        if len(owners) == 1:
            device = owners[0]
            plan["device_id"] = device.device_id
            log.info("planner named an unknown device -- using %s for %r",
                     device.name, plan["skill"])
    if device is None:
        return None, None, "Wo device abhi connected nahi hai."

    skill = device.skill(plan["skill"])
    if skill is None:
        elsewhere = [d for d in hub.connected() if d.skill(plan["skill"])]
        if len(elsewhere) == 1:
            device = elsewhere[0]
            plan["device_id"] = device.device_id
            skill = device.skill(plan["skill"])
            log.info("planner put %r on the wrong device -- it lives on %s",
                     plan["skill"], device.name)

    if skill is None and device.device_id == knowledge_device.DEVICE_ID:
        # A skill invented on the assistant itself -- "weather", "translate".
        # What it meant is unambiguous: this is a question, not a command.
        log.info("planner invented %r on the assistant -- answering instead",
                 plan["skill"])
        plan["skill"] = "answer"
        skill = device.skill("answer")

    if skill is None:
        log.warning("model invented skill %r for %s", plan["skill"], device.name)
        return device, None, f"Ye kaam {device.name} nahi kar sakta."

    # A derailed generation can leave real-looking JSON with a garbage key in
    # it -- args {"]]}}. 20...": ...} reached battery() and crashed it. The
    # skill said which arguments it takes; anything else was never meant.
    declared = set(skill.get("args") or {})
    unknown = set(plan["args"]) - declared
    if unknown:
        log.info("dropping arguments %s that %r does not take",
                 sorted(unknown), plan["skill"])
        plan["args"] = {k: v for k, v in plan["args"].items() if k in declared}

    return device, skill, ""


async def handle(raw: str) -> dict:
    """One turn of conversation, with the dashboard told what happened.

    The feed is written here rather than inside the turn itself because there
    are a dozen ways out of _handle -- a confirmation, an offer, a failed
    plan -- and every one of them is still a thing the owner did and should be
    able to see on the timeline afterwards.
    """
    text = raw.strip()
    if text:
        feed.note(f"Suna: {text}", kind="think")
    result = await _handle(raw)
    if text:
        # A mission or an office request has already written its own, richer
        # timeline entry; recording this one too would double it.
        if result.get("skill") not in ("mission", "ask_team", "use_screen"):
            feed.finished(text, str(result.get("reply") or ""),
                          ok=bool(result.get("ok", True)))
    return result


async def _handle(raw: str) -> dict:
    """One turn of conversation: plan it, maybe run it, answer."""
    global pending_confirm, offered_message, awaiting_reply
    text = raw.strip()
    if not text:
        return {"reply": "Kuch bolo to sahi."}

    # A staged dangerous action owns the next turn -- it is either confirmed
    # or dropped, and nothing else is planned until that is settled.
    if gate.pending is not None:
        answer = text.lower().strip(" .!?")
        if answer in YES or answer in NO:
            status, staged = gate.resolve(approved=answer in YES)
            pending_confirm = None
            audit.record(f"approval_{status}", skill=staged["skill"],
                         device=staged["device_id"], args=staged["args"],
                         result=status)
            if status == "approved":
                return await _run(staged["device_id"], staged["skill"],
                                  staged["args"], "Ho gaya.", dangerous=True)
            if status == "denied":
                return {"reply": "Theek hai, chhod diya."}
            if status == "expired":
                return {"reply": "Wo confirm wala kaam expire ho gaya "
                                 "(2 minute se zyada ho gaya). Phir se bolo, "
                                 "main dobara poochunga."}
            return {"reply": "Kuch gadbad hui staged action mein -- "
                             "suraksha ke liye rok diya. Phir se bolo."}
        # Anything else is a new instruction, not an answer. The staged
        # action stays staged until it expires -- it is NOT silently
        # dropped, and a later "haan" inside the window still means it.
        # Fall through and plan the new instruction.

    # An offer to read a message out owns the next turn the same way a staged
    # action does. "haan" here means that message and nothing else, and it has
    # to be caught before the planner sees it -- asked to plan a bare "haan",
    # a small model picks a skill, because picking one is all it can do.
    if offered_message is not None:
        offer, offered_message = offered_message, None
        answer = text.lower().strip(" .!?")
        if answer in YES or answer in SHOW:
            spoken = f"{offer['sender']} ne likha: {offer['body']}"
            _remember("user", text)
            _remember("assistant", spoken)
            return {"reply": spoken, "ok": True, "message": offer}
        if answer in NO:
            _remember("user", text)
            return {"reply": "Theek hai, rehne diya."}
        # Anything else is a new instruction -- fall through, but the message
        # itself is still remembered, so "iska reply karo" below still works.

    # The owner was asked what to write and this is the answer. Taken whole:
    # whatever they said next IS the message, including words that look like
    # instructions.
    if awaiting_reply is not None:
        target, awaiting_reply = awaiting_reply, None
        _remember("user", text)
        return _stage_reply(target, text)

    # "iska reply karo" names no recipient, and the planner has never seen the
    # message that would supply one -- left to it, it invented a contact.
    if last_message is not None and _REPLY.search(text):
        _remember("user", text)
        body = _REPLY_BODY.sub("", text).strip(" .,:-")
        if not body:
            awaiting_reply = last_message
            question = f"{last_message['sender']} ko kya likhu?"
            _remember("assistant", question)
            return {"reply": question}
        return _stage_reply(last_message, body)

    # Unambiguous commands never wait for the model. "Battery kitni hai"
    # used to cost two Ollama round-trips -- on a cold model that is the
    # "AI ne jawab dene mein bahut der laga di" the owner kept hitting.
    fast = fastpath.match(text, hub.catalog())
    if fast is not None:
        _remember("user", text)
        if not fast["skill"]:
            _remember("assistant", fast["reply"])
            return {"reply": fast["reply"], "ok": True, "fast": True}
        device, skill, problem = _locate(fast)
        if skill is not None and not skill.get("dangerous"):
            log.info("fast path %r -> %s on %s", text[:48],
                     fast["skill"], fast["device_id"])
            return await _run(fast["device_id"], fast["skill"],
                              fast["args"], "")

    # Sort the question from the command before planning either of them. The
    # planner is good at picking a skill and bad at noticing that none of them
    # fit, so a question it is forced to route lands on whatever is nearest --
    # the weather on search_web, the owner's own address on system_stats.
    local = hub.get(knowledge_device.DEVICE_ID)
    if local is not None:
        for_device, parts = await brain.read_request(text)
    else:
        for_device, parts = True, [text]
    if for_device and _is_complaint(text):
        log.info("%r is a complaint, not an instruction -- answering instead",
                 text[:50])
        for_device, parts = False, [text]
    elif not for_device and _asks_for_a_reading(text):
        # Checked after the complaint guard, not before: "volume baar baar kam
        # kyu ho jata hai" names a reading and is still a complaint, and going
        # and reading the volume is not an answer to it.
        log.info("%r wants a reading off the device -- not answering from memory",
                 text[:50])
        for_device, parts = True, [text]

    asked_a_question = not for_device
    _remember("user", text)

    if asked_a_question:
        return await _run(knowledge_device.DEVICE_ID, "answer",
                          {"question": text}, "")

    # One sentence, one or more instructions, each planned on its own. The
    # planner sees a single complete request every time -- the one thing it
    # does reliably -- instead of being asked to keep track of where it is in
    # a sequence, which it does not.
    said: list[str] = []
    used: list[str] = []

    for part in parts[:MAX_STEPS]:
        plan = await brain.plan(part, hub.catalog(), history.recent(),
                                facts=facts.as_prompt())
        _honour_named_service(part, plan)
        _honour_said_level(part, plan)
        log.info("part %r -> skill=%r args=%s", part[:48], plan["skill"], plan["args"])

        if not plan["skill"]:
            if plan.get("failed"):
                _remember("assistant", plan["reply"])
                return {"reply": plan["reply"], "ok": False}
            # An empty plan means it answered out of its own head, which is how
            # "sabse ameer aadmi" came back as a confidently wrong name. A
            # question goes back to the owner; a statement goes to the skill
            # that can actually look it up.
            if not plan["reply"].rstrip().endswith("?") and local is not None:
                log.info("planner answered by itself -- routing to answer instead")
                return await _run(knowledge_device.DEVICE_ID, "answer",
                                  {"question": part}, "")
            _remember("assistant", plan["reply"])
            return {"reply": plan["reply"] or "Samajh nahi aaya."}

        device, skill, problem = _locate(plan)
        if skill is None:
            said.append(problem)
            break

        if skill.get("dangerous"):
            # Anything still outstanding is dropped: the owner is answering a
            # question about this one action, and quietly carrying on with the
            # rest of the sentence afterwards is not what "haan" meant.
            _stage(plan["device_id"], plan["skill"], plan["args"])
            detail = ", ".join(f"{k}={v}" for k, v in plan["args"].items()) or "no arguments"
            reply = f"Confirm karo: {plan['skill']} ({detail}) on {device.name}. Haan ya nahi?"
            if said:
                reply = "\n".join(said) + "\n" + reply
            _remember("assistant", reply)
            return {"reply": reply, "needs_confirm": True}

        result = await _run(plan["device_id"], plan["skill"], plan["args"],
                            plan["reply"])
        said.append(result["reply"])
        if result.get("skill"):
            used.append(result["skill"])
        if not result.get("ok"):
            break              # a step that failed makes the next one guesswork

    if not said:
        return {"reply": "Samajh nahi aaya."}
    if len(said) == 1:
        # The skill name goes back out for a single step, the way it always
        # has: the /ask and /say callers use it, and so do the tests.
        answer = {"reply": said[0], "ok": True}
        if used:
            answer["skill"] = used[0]
        return answer
    return {"reply": "\n".join(said), "ok": True, "steps": len(said),
            "skills": used}


async def _run(device_id: str, skill: str, args: dict, reply: str,
               dangerous: bool = False) -> dict:
    result = await hub.invoke(device_id, skill, args)
    if dangerous:
        audit.record("dangerous_executed", skill=skill, device=device_id,
                     args=args,
                     result="ok" if result["ok"] else "failed",
                     detail="" if result["ok"] else str(result.get("error") or ""))
    if not result["ok"]:
        message = f"Nahi ho paya: {result.get('error')}"
        _remember("assistant", f"[{skill} failed]")
        return {"reply": message, "ok": False}

    # The model writes its reply before the skill runs, so it can only guess at
    # the result -- and it guesses wrong ("battery 100%" when it was 80%). The
    # skill knows what actually happened, so its own words win whenever it has
    # any; the model's line is only a fallback for skills that return nothing.
    output = result.get("output")
    # A skill that feeds the dashboard answers with numbers rather than prose;
    # its "summary" is the one line meant to be read out to a person.
    if isinstance(output, dict):
        output = output.get("summary")
    message = output.strip() if isinstance(output, str) and output.strip() else (reply or "Ho gaya.")
    # History records only that a device skill ran, never what it returned:
    # feeding a reading back lets the model answer "battery kitni hai" a second
    # time by replaying the first answer -- stale, and with no skill call at
    # all. An explanation is the opposite. It does not go stale, and a
    # follow-up like "aur detail mein batao" is meaningless without it.
    if device_id == knowledge_device.DEVICE_ID:
        _remember("assistant", message[:600])
    else:
        _remember("assistant", f"[ran {skill}]")
    return {"reply": message, "ok": True, "skill": skill}


def _remember(role: str, content: str) -> None:
    history.add(role, content)


# -------------------------------------------------------------- lifecycle

@app.post("/revoke/{device_id}", dependencies=[Depends(require_owner)])
async def revoke(device_id: str):
    """Cut a device off for good -- the answer to a lost or sold phone."""
    dropped = registry.revoke(device_id)
    if not dropped:
        return {"ok": False, "error": f"'{device_id}' paired hi nahi tha"}
    # Kill the live socket too, or the device keeps working until it reconnects.
    device = hub.get(device_id)
    if device is not None:
        await device.ws.close()
        await hub.leave(device_id)
    log.info("revoked device %s", device_id)
    audit.record("device_revoked", device=device_id, result="ok")
    return {"ok": True}


@app.get("/setup.sh", dependencies=[Depends(require_owner)])
async def android_installer():
    """One paste that installs and pairs the Android agent."""
    from fastapi.responses import PlainTextResponse
    fixed = security.enforce_permissions()
    if fixed:
        log.warning("secret permissions theek ki gayi: %s", ", ".join(fixed))
        audit.record("secret_permissions_fixed", actor="server",
                     detail=", ".join(fixed))
    code = registry.new_pair_code()
    log.info("android installer requested; pairing code %s", code)
    audit.record("pair_code_minted", detail="android installer", result="ok")
    scheme = "https" if tls.exists() else "http"
    return PlainTextResponse(
        android_setup.build(f"{scheme}://{owner.lan_ip()}:{config.PORT}", code)
    )


@app.get("/pair-code", dependencies=[Depends(require_owner)])
async def pair_code():
    """Mint a fresh code without restarting the server."""
    fixed = security.enforce_permissions()
    if fixed:
        log.warning("secret permissions theek ki gayi: %s", ", ".join(fixed))
        audit.record("secret_permissions_fixed", actor="server",
                     detail=", ".join(fixed))
    code = registry.new_pair_code()
    log.info("new pairing code: %s", code)
    audit.record("pair_code_minted", result="ok")
    return {"code": code, "valid_for_minutes": config.PAIR_CODE_TTL // 60}


@app.get("/health")
async def health(key: str | None = Query(default=None),
                 x_owner_key: str | None = Header(default=None)):
    # Bina key ke sirf itna ki server zinda hai. Device ke naam owner ki
    # jaankari hai, LAN pe har kisi ko nahi milni chahiye.
    known = owner.matches(x_owner_key, OWNER_KEY) or owner.matches(key, OWNER_KEY)
    return {
        "ok": True,
        "model": config.MODEL,
        "model_ready": await brain.available(),
        "devices_online": [d.name for d in hub.connected()] if known else [],
        "devices_count": len(hub.connected()),
        "skills": len(hub.catalog()),
        "voice_warm": await ears.ready(),
    }


def _time_of_day(hour: int) -> str:
    if hour < 5:
        return "Itni raat ko jaag rahe ho"
    if hour < 12:
        return "Subah bakhair"
    if hour < 17:
        return "Namaste"
    if hour < 21:
        return "Shubh sandhya"
    return "Namaste"


# Device names are hostnames -- "Mac.lan", "Anants-iPhone.local" -- and read
# out they become "Mac dot lan". Fine on screen, wrong in the ear.
def _spoken_name(name: str) -> str:
    for suffix in (".lan", ".local", ".home", ".localdomain"):
        if name.lower().endswith(suffix):
            name = name[: -len(suffix)]
            break
    return name.replace("-", " ").strip() or name


MET_BEFORE = config.DATA_DIR / "introduced"

INTRODUCTION = (
    "Main aapka assistant hoon. Aapka Mac aur phone chala sakta hoon, "
    "files, volume, apps, gaane. Sawaalon ke jawab de sakta hoon, internet se "
    "bhi aur bina internet ke bhi. Cheezein yaad rakh sakta hoon aur reminder "
    "bhi laga sakta hoon. Bas bol dijiye."
)


@app.get("/greeting", dependencies=[Depends(require_owner)])
async def greeting(again: int = Query(default=0)):
    """What the assistant says when the owner opens the page.

    Written here rather than asked of the model: it is the first thing the
    owner hears every single time, so it has to be instant and it has to be
    right. A model would take four seconds and occasionally invent a device.
    """
    name = facts.owner_name()
    hello = _time_of_day(datetime.datetime.now().hour)
    first_time = again or not MET_BEFORE.exists()

    lines = [f"{hello}{', ' + name if name else ''}."]
    if first_time:
        # Said once, the first time the two of them meet. After that the
        # owner knows perfectly well who is talking.
        lines.append(INTRODUCTION)
        try:
            MET_BEFORE.touch()
        except OSError:
            pass
    else:
        lines.append("Main haazir hoon.")

    devices = [_spoken_name(d.name) for d in hub.connected()
               if d.device_id != knowledge_device.DEVICE_ID]
    skills = len(hub.catalog())
    if devices:
        lines.append(f"{', '.join(devices)} juda hua hai, {skills} kaam kar sakta hoon.")
    else:
        lines.append("Abhi koi device juda nahi hai, sirf baat kar sakta hoon.")

    pending = reminders.listing()
    if not pending.startswith("Koi reminder"):
        lines.append(pending.split("\n")[1].strip() + " ka reminder hai.")

    if not await brain.available():
        lines.append(f"Dhyan do: {config.MODEL} model nahi mila.")

    return {"text": " ".join(lines), "name": name, "first": bool(first_time)}


@app.get("/audit", dependencies=[Depends(require_owner)])
async def audit_recent(count: int = Query(default=30)):
    """Recent consequential actions: approvals, executions, pairing."""
    return {"entries": audit.recent(max(1, min(count, 200)))}


@app.get("/alerts", dependencies=[Depends(require_owner)])
async def unprompted(since: int = Query(default=0)):
    """Anything the assistant has said on its own since the given alert id."""
    fresh = [a for a in alerts if a["id"] > since]
    return {"alerts": fresh, "last": alerts[-1]["id"] if alerts else since}


@app.get("/hud", dependencies=[Depends(require_owner)])
async def hud():
    """Real system readouts for the dashboard HUD panel. No fake numbers:
    Google/cloud state, model tiers, today's token usage vs budget."""
    local_voice = localtts.installed()
    return {
        "google": google.available(),
        "cloud": cloud.available(),
        # tts: purana bool (dashboard compat); tts_mode asal haal hai --
        # local neural awaaz sabse saaf, phir cloud, warna browser.
        "tts": local_voice or bool(config.TTS_MODEL),
        "tts_mode": ("local" if local_voice
                     else "cloud" if config.TTS_MODEL else "browser"),
        "local_voices": localtts.status()["voices"] if local_voice else [],
        "tiers": models.tiers(),
        "tokens_today": cloud.gpt.usage.tokens_on(),
        "budget": models.daily_token_budget(),
    }


@app.get("/stats", dependencies=[Depends(require_owner)])
async def stats():
    """Live readings from every device that can take them.

    The dashboard polls this, so a device that is slow or has no such skill is
    skipped rather than failing the whole response.
    """
    readings = {}
    for device in hub.connected():
        if device.skill("system_stats") is None:
            continue
        result = await hub.invoke(device.device_id, "system_stats", {})
        if result.get("ok") and isinstance(result.get("output"), dict):
            readings[device.name] = result["output"]
    return {
        "devices": readings,
        "online": [{"name": d.name, "platform": d.platform, "skills": len(d.skills)}
                   for d in hub.connected()],
    }


# ------------------------------------------------------- the cloud half
#
# Each of these is also reachable by just talking -- the planner routes "bada
# kaam" to mission and "meeting note karo" to the scribe. The endpoints exist
# because the dashboard needs to start a mission without pretending to speak,
# and because a long job wants its own request rather than blocking a chat turn.


def _needs_cloud() -> None:
    if not cloud.available():
        raise HTTPException(status_code=503, detail=(
            "OpenAI key set nahi hai. `export OPENAI_API_KEY=sk-...` karke "
            "./launchd/restart.sh chalao."))


class Goal(BaseModel):
    goal: str
    allow_dangerous: bool = False


class Request(BaseModel):
    text: str


@app.get("/feed", dependencies=[Depends(require_owner)])
async def live_feed(since: int = Query(default=0)):
    """What the assistant is doing this second. The dashboard polls it."""
    return {"steps": feed.stream(since), "office": cloud.office.snapshot()}


@app.get("/timeline", dependencies=[Depends(require_owner)])
async def timeline():
    return {"items": feed.timeline()}


@app.post("/mission", dependencies=[Depends(require_owner)])
async def mission(req: Goal):
    _needs_cloud()
    audit.record("mission_started", detail=req.goal[:120],
                 result="dangerous_requested_but_withheld"
                 if req.allow_dangerous else "started")
    try:
        return await cloud.autopilot.run(req.goal, allow_dangerous=req.allow_dangerous)
    except Unavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.post("/control", dependencies=[Depends(require_owner)])
async def control(req: Goal):
    """Drive the Mac by looking at its screen."""
    _needs_cloud()
    try:
        return await cloud.computer.run(req.goal)
    except (Unavailable, RuntimeError) as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.post("/team", dependencies=[Depends(require_owner)])
async def team(req: Request):
    _needs_cloud()
    try:
        return await cloud.office.handle(req.text)
    except Unavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.get("/office/status", dependencies=[Depends(require_owner)])
async def office_status():
    return cloud.office.snapshot()


@app.post("/index", dependencies=[Depends(require_owner)])
async def build_index():
    _needs_cloud()
    try:
        return {"reply": await cloud.lifesearch.build()}
    except Unavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.get("/find", dependencies=[Depends(require_owner)])
async def find(q: str = Query(...), answer: int = Query(default=1)):
    _needs_cloud()
    if answer:
        return {"reply": await cloud.lifesearch.ask(q)}
    return {"hits": await cloud.lifesearch.search(q)}


@app.post("/skills/new", dependencies=[Depends(require_owner)])
async def new_skill(req: Request):
    _needs_cloud()
    try:
        return {"reply": await cloud.forge.create(req.text)}
    except (Unavailable, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/skills/generated", dependencies=[Depends(require_owner)])
async def generated_skills():
    return {"skills": cloud.forge.existing()}


@app.delete("/skills/generated/{name}", dependencies=[Depends(require_owner)])
async def drop_skill(name: str):
    return {"reply": cloud.forge.remove(name)}


@app.post("/scribe/start", dependencies=[Depends(require_owner)])
async def scribe_start(title: str = Form(default="")):
    return {"reply": cloud.scribe.start(title)}


@app.post("/scribe/chunk", dependencies=[Depends(require_owner)])
async def scribe_chunk(audio: UploadFile = File(...)):
    """One slice of a meeting, transcribed on this machine as it arrives."""
    heard = await cloud.scribe.feed_audio(await audio.read(),
                                          audio.filename or "chunk.webm")
    return {"heard": heard, "status": cloud.scribe.status()}


@app.post("/scribe/stop", dependencies=[Depends(require_owner)])
async def scribe_stop():
    return {"reply": await cloud.scribe.stop()}


@app.get("/scribe/status", dependencies=[Depends(require_owner)])
async def scribe_status():
    return cloud.scribe.status()


@app.post("/speak", dependencies=[Depends(require_owner)])
async def speak_aloud(text: str = Form(...), voice: str = Form("")):
    """Saaf awaaz, teen darje: local neural (Kokoro, muft/offline) pehle,
    phir cloud (ASSISTANT_TTS), warna 503 -- dashboard browser ki awaaz
    par gir jaata hai. Kabhi khamoshi nahi."""
    audio = await asyncio.to_thread(localtts.synthesize, text, voice)
    if audio:
        return Response(content=audio, media_type="audio/wav")
    if config.TTS_MODEL and cloud.available():
        try:
            audio = await cloud.gpt.speak(text)
        except Unavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return Response(content=audio, media_type="audio/mpeg")
    raise HTTPException(status_code=503, detail=(
        "Local awaaz installed nahi hai -- ./run.sh voice-setup chalao, "
        "tab tak browser ki awaaz chalegi."))


@app.get("/icon.png")
async def app_icon():
    """Home-screen icon. Unauthenticated on purpose -- iOS fetches it without
    the page's headers, and it is a picture of a microphone."""
    from fastapi.responses import Response
    return Response(icon.png(), media_type="image/png",
                    headers={"Cache-Control": "public, max-age=86400"})


@app.get("/cert")
async def certificate():
    """Hand the certificate to a phone so it can trust this server.

    Unauthenticated because it is a public key, and because iOS fetches it
    through its profile installer rather than through the page -- a gate here
    would only break the install it exists to enable.
    """
    from fastapi.responses import Response
    if not tls.exists():
        raise HTTPException(status_code=404, detail="TLS on nahi hai; ./run.sh https chalao")
    return Response(
        tls.CERT.read_bytes(),
        # This MIME type is what makes iOS offer to install it as a profile.
        media_type="application/x-x509-ca-cert",
        headers={"Content-Disposition": 'attachment; filename="assistant.crt"'},
    )


@app.get("/manifest.webmanifest")
async def manifest():
    return JSONResponse({
        "name": "Assistant",
        "short_name": "Assistant",
        "display": "standalone",
        "background_color": "#16181d",
        "theme_color": "#16181d",
        "icons": [{"src": "/icon.png", "sizes": "180x180", "type": "image/png"}],
    })


@app.get("/ios", response_class=HTMLResponse)
async def ios_guide(key: str | None = Query(default=None)):
    """Step-by-step for turning Siri into the front end of all this."""
    if not owner.matches(key, OWNER_KEY):
        return HTMLResponse("<h3>Owner key chahiye.</h3>", status_code=401)
    scheme = "https" if tls.exists() else "http"
    return HTMLResponse(ios_setup.page(
        f"{scheme}://{owner.lan_ip()}:{config.PORT}", key
    ))


@app.get("/office", response_class=HTMLResponse)
async def office(key: str | None = Query(default=None)):
    """The live office board — every agent as a desk, every request as a walk."""
    if not owner.matches(key, OWNER_KEY):
        return HTMLResponse("<h3>Owner key chahiye.</h3>", status_code=401)
    page = (Path(__file__).parent / "ui.office.html").read_text()
    return HTMLResponse(page.replace("__OWNER_KEY__", key))


@app.get("/lite", response_class=HTMLResponse)
async def home_lite(key: str | None = Query(default=None)):
    """The plainer chat page. Kept because it is a tenth of the size: on an old
    phone, or over a bad connection, it loads when the dashboard crawls."""
    if not owner.matches(key, OWNER_KEY):
        return HTMLResponse(
            "<h3>Owner key chahiye.</h3><p>Server console pe jo link chhapa hai wo kholo.</p>",
            status_code=401,
        )
    page = (Path(__file__).parent / "ui.html").read_text()
    # The page authenticates its own fetches; it never has to prompt for the key.
    return HTMLResponse(page.replace("__OWNER_KEY__", key))


@app.get("/", response_class=HTMLResponse)
async def home(key: str | None = Query(default=None)):
    if not owner.matches(key, OWNER_KEY):
        return HTMLResponse(
            "<h3>Owner key chahiye.</h3><p>Server console pe jo link chhapa hai wo kholo.</p>",
            status_code=401,
        )
    # ui.next.html is the dashboard the owner actually uses. It spent its whole
    # life as a published artifact, which meant it could only ever show invented
    # numbers -- an artifact cannot reach a server on this machine. Served from
    # here it finally polls the real thing: real devices, real battery, real
    # steps as they happen.
    page = (Path(__file__).parent / "ui.next.html").read_text()
    return HTMLResponse(page.replace("__OWNER_KEY__", key))
