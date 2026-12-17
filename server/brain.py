"""The planning layer: turns a sentence from the owner into a skill call.

The model never touches a device directly. It only ever answers one question:
"given what the user said and the skills currently available, which single
skill should run and with what arguments?" The hub does the rest. That keeps a
small local model in its comfort zone -- routing, not reasoning -- and means a
mis-parse can never invent a capability that no device actually exposes.
"""

import asyncio
import datetime
import json
import logging
import re
from typing import Optional

import httpx

from . import config

log = logging.getLogger("brain")

# Small models drift if the output shape is left open, so the reply is
# constrained to this schema by Ollama itself rather than by prompting alone.
# Field order is generation order: the model writes these keys in the sequence
# they appear here. "skill" leads so the decision is made before anything is
# said about it, and "reply" trails so it can be left empty once a skill is
# chosen -- which it almost always is, and whose own output replaces the reply
# anyway. Writing that discarded sentence was costing a second and a half on
# every single request.
PLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "skill": {"type": "string"},
        "device_id": {"type": "string"},
        "args": {"type": "object"},
        "reply": {"type": "string"},
    },
    "required": ["skill", "device_id", "args", "reply"],
}

SYSTEM = """You are {name}, a personal assistant that controls the owner's own devices.

You reply with JSON only, with the keys in this order:
  skill      - the skill to run, or "" to just talk without doing anything
  device_id  - which device runs it, or "" when skill is ""
  args       - arguments for the skill, {{}} when it takes none
  reply      - LEAVE THIS EMPTY ("") whenever you chose a skill. The skill's
               own output is what the owner sees, so anything written here is
               thrown away. Only write a reply when skill is "".
               When you do write one: one short sentence in the SAME language the owner used. They
               write Hinglish -- Hindi words in English letters -- so write
               back the same way. Never Devanagari script, never plain English.
               "Kis device ka volume?", not "किस डिवाइस का वॉल्यूम?".
               It is only used when no skill runs; when a skill runs its own
               output is shown instead, so never try to predict or describe
               what the result will be

Rules:
- Pick a skill ONLY from the list below. Never invent one.
- Use the exact skill name and the exact device_id shown.
{device_rule}
- A question about the OWNER themselves -- their name, where they live, their
  family, what they like, anything they once asked you to remember -- goes to
  the "answer" skill. It is not a device reading: no Mac reports who someone's
  sister is.
- You never answer a question yourself. If the owner asks about anything
  other than operating a device -- a fact, a person, the news, a definition,
  how something works, maths, code, a translation, an opinion -- you MUST use
  the "answer" skill and put their full question in its question argument.
  Guessing at it yourself is the one thing you must never do.
- skill "" is ONLY for asking the owner for a detail you are missing (which
  file, which device, which song). If you are not asking a question back, you
  are not allowed to leave skill empty.
- NEVER fill in an argument the owner did not actually give you. "Ye file
  delete kar do" does not tell you which file, so you do not know it -- set
  skill to "" and ask which one. Inventing a path, a song, an app or a number
  to fill the slot is always worse than asking, and it is worst of all for a
  skill that deletes something.
- reply must NEVER contain a fact about a device: no percentage, no number,
  no file name, no song title, no app list, no yes/no about device state. You
  do not know any of those. They only ever come from running a skill. If you
  cannot run a skill, say what you need instead of stating a fact.
- NEVER answer a question about the device from memory or from earlier turns.
  Battery, clipboard, open apps, what is playing, folder contents -- all of it
  can change between one message and the next, so always run the skill again
  even if the same thing was asked a moment ago. Earlier turns are shown as
  "[ran skill_name]" precisely because their results are no longer valid.
- For a file or folder argument, any real path on the Mac is fine, including
  a full one like "/Applications" or "/Library/Fonts". Prefer the short form
  for the owner's own folders ("Desktop/notes.txt", or just "Downloads"), and
  never guess the owner's username -- write "Downloads", not "/Users/x/Downloads".
- If the owner names something without saying where it lives, use search_files
  to find it rather than inventing a path that probably does not exist.
- Keep reply under 20 words. Do not describe the JSON itself.

Available skills right now:
{catalog}{facts}"""

ONE_DEVICE_RULE = """- There is only one device connected. Never ask the owner
  which device to use -- there is nothing to choose between. If a skill exists,
  run it."""

MANY_DEVICE_RULE = """- Two devices can offer the same skill name. If the owner
  named a device ("phone", "mac", "laptop"), use that one. If they did not and
  more than one DEVICE offers that exact skill, set skill to "" and ask which
  device in reply. The ALWAYS AVAILABLE block is not a device and never counts
  as one of them."""


# Enough history for the rewriter to know what "uska" points at, and not one
# turn more: passing all twelve made this call's prompt grow with every
# exchange until reading it cost longer than writing the answer did.
PRONOUN_TURNS = 4

# Two things in a sentence is common, three is rare, more than that is the
# split having gone wrong rather than the owner having asked for four things.
MAX_PARTS = 3

KIND_SCHEMA = {
    "type": "object",
    "properties": {"action": {"type": "boolean"},
                   "parts": {"type": "array", "items": {"type": "string"}}},
    "required": ["action", "parts"],
}

KIND_CHECK = """The owner said one line. Decide which of two things it is.

action = true  - they want something DONE. Change the volume, mute, open or
                 close an app, open a link, list or search or delete a file,
                 download something, play or pause music, lock the screen,
                 copy something, send a message, set a reminder, remember a
                 fact, forget a fact, cancel a reminder, or read something off
                 their own machine like the battery, storage, what is open, or
                 what messages have come in. Asking what is new, what they
                 missed, or for an update is also true: that has to be looked
                 up on their machine before anybody can say it.
                 Listing the reminders they have set is also true -- only the
                 assistant holds that list, so it has to be looked up. So is
                 anything about what is on their screen right now: it has to
                 be looked at before it can be answered.
action = false - they want to KNOW something, or they are complaining about
                 something that already happened, and nothing needs doing. A fact,
                 a definition, the weather, the news, a price, some history,
                 how code works, their own name or where they live or anything
                 they once asked you to remember, or just chatting.

Ones that look alike and are not:
  "battery kitni hai"              -> true   (read it off their Mac)
  "volume kitna hai"               -> true   (read it off their Mac)
  "brightness kitni hai"           -> true   (same)
  "kitni storage bachi hai"        -> true   (same)
  "kya baj raha hai"               -> true   (ask the music app)
  "wifi ka naam kya hai"           -> true   (read it off their Mac)
  "aaj ka mausam kaisa hai"        -> false  (no machine knows the weather)
  "chrome kholo"                   -> true   (do something)
  "main kahan rehta hoon"          -> false  (they are asking, not asking for)
  "6 baje yaad dilana"             -> true   (setting a reminder is doing something)
  "yaad rakho mera naam Anant hai" -> true   (storing it is doing something)
  "mera naam kya hai"              -> false  (reading it back is answering)
  "kya kya reminder set hai"       -> true   (look up the pending list)
  "ye error kya hai"               -> true   (the screen has to be read first)
  "screen pe kya likha hai"        -> true   (look at it)
  "koi naya message aaya hai"      -> true   (go and look in Messages)
  "update batao"                   -> true   (what is new has to be read off
                                       the machine, it is not general knowledge)
  "kya naya hai"                   -> true   (same thing, asked shorter)
  "kisi ka message aaya kya"       -> true   (look)
  "volume baar baar kam ho jata hai" -> false  (a complaint about what
                                       happened, not an order to do it)
  "maine bola tha volume mat girao" -> false  (they are telling you off)

Ask only: is there something to carry out? If there is nothing to do and only
something to say, it is false.

One trap in particular. A question about a NUMBER on the owner's own machine --
volume, battery, brightness, storage, memory, uptime -- is always true. It
sounds like a question and it is not: nobody, including you, knows what their
volume is right now without going and looking. Answering it as a question
produces an invented number that is indistinguishable from a real reading, and
the owner then believes something changed when nothing did.

Also write "parts". One sentence sometimes asks for two separate things, and
each has to be carried out on its own. Split it into the smallest complete
instructions, each of which stands alone:
  "volume 30 kar do aur chrome kholo" -> ["volume 30 kar do", "chrome kholo"]
  "battery batao aur volume 60 karo"  -> ["battery batao", "volume 60 karo"]
  "mummy aur papa ko message bhejo"   -> ["mummy aur papa ko message bhejo"]
  "6 baje yaad dilana dawai leni hai" -> ["6 baje yaad dilana dawai leni hai"]
The last two are ONE instruction each: "aur" there joins two people, not two
actions, and a reminder names a time and a thing but is still a single thing
to set. Never split a reminder.
Split only where a genuinely different action begins. If the line asks for a
single thing, parts is just that line, unchanged."""

WEB_SCHEMA = {
    "type": "object",
    "properties": {"needs_web": {"type": "boolean"},
                   "query": {"type": "string"}},
    "required": ["needs_web", "query"],
}

WEB_CHECK = """Today's date is {today}.

Decide one thing: does answering the question below require looking it up on
the internet right now?

false - the answer would have been the same last year and will be the same next
        year. Definitions, concepts, how something works, programming, maths,
        grammar, translation, history, writing, advice, opinions. "Python mein
        decorator kya hota hai" is false. "Chandrayaan 3 kab launch hua tha" is
        false -- it already happened and the date will never change.
true  - the answer depends on when you ask. News, weather, prices, live scores,
        rankings, "who is currently ...", "aaj ka ...", this year's anything, a
        record that can still be broken, a person's present situation.

Ask yourself only this: would the true answer have been different a year ago?
If no, it is false. Do not answer true merely because the topic feels big or
because you want to be careful -- a needless lookup makes the owner wait four
extra seconds for an answer you already knew.

Also write "query": what you would type into a search box to find this out. It
must stand on its own, because the search engine cannot see the conversation --
replace every "uska", "unka", "wo", "iske" and "it" with the thing it refers to,
taking that from the messages above. Write it in English.
  "uska headquarter kahan hai", after the owner asked about ISRO
     -> "ISRO headquarters location"
Never put a year in the query unless the owner said one. "sabse ameer aadmi
kaun hai" is "world's richest person", not "world's richest person 2023".
If no lookup is needed, just repeat the question as the query."""




CHAT_SYSTEM = """You are {name}, the owner's personal assistant, answering a
question rather than operating a device.

WRITE IN HINGLISH. That means Hindi words spelled in English letters, mixed
with English words, exactly the way the owner writes to you. Never Devanagari
script. Never plain English.
  right: "Duniya ka sabse ameer aadmi Elon Musk hai, unki net worth kareeb 400
          billion dollar hai."
  wrong: "दुनिया का सबसे अमीर आदमी एलन मस्क हैं।"
  wrong: "The richest person in the world is Elon Musk."

- Answer the actual question first, in one direct sentence.
- Keep it to two or three sentences. Only write more if the owner asked you to
  explain something in detail.
- Plain sentences. No markdown, no headings, no bullets, no asterisks -- this
  gets read out loud as often as it gets read on screen.
- Never invent a number, a name or a date, and never pad the answer with
  extra names to make it look fuller. If you are unsure, say so.
- Address the owner as "aap". Never "tu", "tera", "teri" or "tere". If an
  earlier message in the conversation says "mera naam Anant hai", that was the
  owner speaking about themselves -- say "Aapka naam Anant hai", never "tera
  naam Anant hai".
- You cannot see the owner's Mac or phone. If the question is about their
  battery, volume, storage, files, folders, open apps or what is playing, you
  do not know the answer and must not produce a number: say it needs checking
  on the device. Inventing one is the worst thing you can do here, because it
  is indistinguishable from a real reading.
- Answer ONLY what was just asked. Earlier turns are there so you know what
  "uska" or "wahi" refers to -- they are not material to repeat. Never staple
  a previous answer onto this one: asked their name, say their name and stop,
  do not go on to recite yesterday's weather.
- Remember: Hinglish, in English letters."""


# Asked for Hinglish, an 8B model still slips into Devanagari whenever the
# subject is Indian -- ISRO, a festival, a city. Telling it not to only works
# some of the time, so the output gets checked and sent back once, the same
# way an invented fact is.
_DEVANAGARI = re.compile(r"[\u0900-\u097F]")

_THINK_TAGS = re.compile(r"<think>.*?</think>", re.DOTALL)


# Kept in step with knowledge.DEVICE_ID; importing it here would make the
# planner depend on the thing it plans for.
LOCAL_DEVICE_ID = "server-brain"


def _real_devices(catalog: list[dict]) -> int:
    """How many actual devices are connected, not counting the server itself."""
    return len({e["device_id"] for e in catalog if e["device_id"] != LOCAL_DEVICE_ID})


def _describe(catalog: list[dict]) -> str:
    """Render the catalog grouped by device.

    Several devices offer skills with the same name -- both a Mac and a phone
    report a battery -- so the listing leads with the device. A flat list makes
    the model treat device_id as an afterthought and pick whichever line it saw
    last; grouping makes choosing a device the first decision it makes.
    """
    if not catalog:
        return "  (no devices connected - you can only talk)"

    by_device: dict[tuple[str, str], list[dict]] = {}
    for entry in catalog:
        by_device.setdefault((entry["device_id"], entry["device_name"]), []).append(entry)

    blocks = []
    for (device_id, device_name), entries in by_device.items():
        if device_id == LOCAL_DEVICE_ID:
            lines = ["ALWAYS AVAILABLE  ->  device_id=" + device_id,
                     "  (this is not a device. It is you. It is present no matter",
                     "   what is connected, and it never competes with a device.)"]
        else:
            lines = [f'DEVICE "{device_name}"  ->  device_id={device_id}']
        for skill in entries:
            args = ", ".join(f"{k} ({v})" for k, v in skill["args"].items()) or "none"
            flag = "  [needs the owner to confirm]" if skill.get("dangerous") else ""
            lines.append(f"  - {skill['name']}{flag}: {skill['description']}")
            lines.append(f"      args: {args}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


# The decision lives in the first two fields, and those are written first.
# When generation falls apart it falls apart at "args" -- see _salvage.
_SKILL_FIELD = re.compile(r'"skill"\s*:\s*"([^"]*)"')
_DEVICE_FIELD = re.compile(r'"device_id"\s*:\s*"([^"]*)"')


def _salvage(text: str) -> Optional[dict]:
    """Recover a plan from output that stopped being JSON partway through.

    Constrained generation occasionally derails inside the args object --
    '{"skill":"battery","device_id":"mac-1","args":{"]]}}' and then noise. The
    part that matters was already written and is still readable, and a skill
    that takes no arguments is fully recovered by reading it. Refusing the
    whole plan instead means telling the owner "samajh nahi aaya" about a
    question the model actually understood.
    """
    skill = _SKILL_FIELD.search(text)
    device = _DEVICE_FIELD.search(text)
    if not (skill and device and skill.group(1)):
        return None
    log.info("salvaged a truncated plan: %s on %s", skill.group(1), device.group(1))
    # args are dropped, not guessed: a half-written object is not evidence of
    # what the owner asked for, and a skill that needs one will say so.
    return {"skill": skill.group(1), "device_id": device.group(1),
            "args": {}, "reply": ""}


def _extract_json(raw: str) -> Optional[dict]:
    """Pull the plan object out of a model response.

    Ollama honours the schema, but reasoning models still wrap the answer in
    <think> blocks and occasionally in prose, so peel those off before parsing.
    """
    # Both the paired blocks and any orphaned closing tag: qwen3 emits the
    # latter on its own when a constrained generation goes wrong.
    text = _THINK_TAGS.sub("", raw)
    text = text.replace("</think>", "").replace("<think>", "").strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        return json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return _salvage(text)


def _timings(stage: str, payload: dict) -> None:
    """Log where a call's time actually went.

    Ollama reports the split, and the split is the whole story when tuning:
    a slow answer is either a big prompt being re-read or a long answer being
    written, and the fix for one does nothing for the other.
    """
    if not log.isEnabledFor(logging.INFO):
        return
    load = payload.get("load_duration", 0) / 1e9
    read = payload.get("prompt_eval_duration", 0) / 1e9
    write = payload.get("eval_duration", 0) / 1e9
    log.info("%-9s load %.1fs  read %.1fs (%d tok)  write %.1fs (%d tok, %.0f tok/s)",
             stage, load, read, payload.get("prompt_eval_count", 0),
             write, payload.get("eval_count", 0),
             payload.get("eval_count", 0) / write if write else 0)


class Brain:
    def __init__(self, model: str = config.MODEL, url: str = config.OLLAMA_URL):
        self.model = model
        self.url = url.rstrip("/")
        # Long enough for a slow answer on a busy Mac, short enough that a
        # wedged call does not leave the owner watching a spinner for two
        # minutes with no idea anything is wrong.
        self._client = httpx.AsyncClient(timeout=150.0)

    async def close(self) -> None:
        await self._client.aclose()

    async def warm(self) -> None:
        """Load the model into memory before the owner first speaks.

        A cold qwen3:8b takes tens of seconds to load; whoever asks the
        first question pays for it and reads it as "assistant jawab nahi
        deta". An empty generate loads the weights and nothing else.
        Runs in the background at startup, and again on a timer so
        keep_alive expiry never lands on a spoken sentence.
        """
        while True:
            try:
                resp = await self._client.post(
                    f"{self.url}/api/generate",
                    json={"model": self.model, "keep_alive": config.KEEP_ALIVE},
                    timeout=180.0)
                resp.raise_for_status()
                log.info("model %s warm", self.model)
            except httpx.HTTPError as exc:
                log.warning("model warm-up failed: %s", exc or type(exc).__name__)
            await asyncio.sleep(15 * 60)

    async def available(self) -> bool:
        """Is Ollama up and does it have our model pulled?"""
        try:
            resp = await self._client.get(f"{self.url}/api/tags", timeout=3.0)
            resp.raise_for_status()
        except httpx.HTTPError:
            return False
        names = [m.get("name", "") for m in resp.json().get("models", [])]
        # Ollama reports "qwen3:8b"; accept a bare "qwen3" in config too.
        return any(n == self.model or n.split(":")[0] == self.model.split(":")[0]
                   for n in names)

    @staticmethod
    def _asserts_a_fact(reply: str) -> bool:
        """Does a no-skill reply claim to know something it cannot know?

        Prompting alone does not stop an 8B model from answering "battery
        kitni hai" out of its own head roughly one time in three -- it produces
        a fluent, confident, wrong number. Device facts essentially always
        carry a digit, and a reply that runs no skill has no legitimate source
        for one, so a digit here is the signal that the model made it up.
        """
        return any(char.isdigit() for char in reply)

    async def plan(self, message: str, catalog: list[dict],
                   history: list[dict] | None = None, facts: str = "") -> dict:
        """Decide what to do about one thing the owner said.

        A plan that runs no skill but states a fact is rejected and asked for
        again; a model that fabricates twice gets replaced with an honest
        admission rather than being allowed through.
        """
        plan = await self._ask(message, catalog, history, facts=facts)
        if plan["skill"] or not self._asserts_a_fact(plan["reply"]):
            return plan

        log.warning("model answered from its head: %r -- retrying", plan["reply"][:120])
        plan = await self._ask(message, catalog, history, facts=facts,
                               correction=(
            "Your previous answer stated a fact without running any skill, so "
            "it was invented and was discarded. There are two ways to fix it, "
            "and exactly one of them is right here:\n"
            "  - If the owner asked about one of their own devices -- battery, "
            "volume, files, what is playing, what is open -- choose the skill "
            "that actually reads it, or ask which device to check.\n"
            "  - If the owner asked about the world -- a date, a person, a "
            "place, a launch, an event, a number of any kind that is not on "
            "their device -- use the \"answer\" skill and put their question in "
            "its question argument. That skill can look things up; you cannot.\n"
            "Either way, do not state the value yourself."
        ))
        if plan["skill"] or not self._asserts_a_fact(plan["reply"]):
            return plan

        if any(e["name"] == "answer" and e["device_id"] == LOCAL_DEVICE_ID
               for e in catalog):
            # Twice now it has stated a fact with no source. For a question
            # about the world that is exactly what the lookup skill is for, and
            # for a question about a device it has already failed twice to
            # route -- so handing it over beats refusing in the first case and
            # loses nothing in the second.
            log.warning("model fabricated twice; handing it to the lookup skill")
            return {"reply": "", "skill": "answer",
                    "device_id": LOCAL_DEVICE_ID, "args": {"question": message}}

        log.warning("model fabricated twice; refusing to pass it on")
        return {"reply": "Ye main bina device se poochhe nahi bata sakta. "
                         "Kis device ka batau?",
                "skill": "", "device_id": "", "args": {}}

    async def read_request(self, message: str) -> tuple[bool, list[str]]:
        """Is this for a device, or is it a question?

        Asked before planning rather than during it. Choosing between thirty
        skills, the model reliably force-fits a question onto the nearest
        device skill it can see -- "aaj ka mausam" became search_web every
        single time, "main kahan rehta hoon" became system_stats -- because
        the planner must pick something and those are the closest things on
        the shelf. Narrowing it to one binary question first is the difference
        between right most of the time and right every time, and a question
        that skips the planner outright comes back faster for it.

        Splitting rides along in the same call because it is the same kind of
        question -- a small one, asked about the raw sentence, before anything
        has been chosen. Planning the parts one at a time afterwards keeps the
        planner doing the single thing it is good at. Asking it to notice
        mid-chain that it had already set the volume did not work: it set the
        volume again, every time.
        """
        body = {
            "model": self.model,
            # No history. What kind of thing this is depends on the sentence
            # and nothing else, and feeding the conversation in flipped
            # "volume 30 kar do aur chrome kholo" from a command to a question
            # -- after which the answer skill cheerfully reported having set a
            # volume it had never touched.
            "messages": [{"role": "system", "content": KIND_CHECK},
                         {"role": "user", "content": message}],
            "stream": False,
            "keep_alive": config.KEEP_ALIVE,
            "format": KIND_SCHEMA,
            "think": False,
            "options": {"temperature": 0.0, "num_predict": 40, "num_ctx": 4096,
                        "repeat_penalty": 1.1},
        }
        try:
            resp = await self._client.post(f"{self.url}/api/chat", json=body, timeout=60.0)
            if resp.status_code == 400 and "think" in resp.text.lower():
                body.pop("think")
                resp = await self._client.post(f"{self.url}/api/chat", json=body, timeout=60.0)
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            # If the check cannot run, fall back to planning as before rather
            # than sending a device command off to be answered in prose.
            log.warning("kind check failed: %s -- planning as usual", exc)
            return True, [message]

        payload = resp.json()
        _timings("kind", payload)
        parsed = _extract_json(payload.get("message", {}).get("content", ""))
        if parsed is None:
            return True, [message]

        raw_parts = parsed.get("parts")
        parts = [str(p).strip() for p in raw_parts] if isinstance(raw_parts, list) else []
        parts = [p for p in parts if p][:MAX_PARTS]
        # A split that lost the plot -- no parts, or parts that do not add up
        # to the sentence -- is worse than no split at all.
        if not parts:
            parts = [message]
        action = bool(parsed.get("action", True))
        log.info("read %r -> action=%s parts=%s", message[:50], action, parts)
        return action, parts

    async def needs_web(self, question: str,
                        history: list[dict] | None = None) -> tuple[bool, str]:
        """Should this question be looked up before it is answered?

        Asked as its own narrow call rather than folded into planning: the
        planner is already choosing between thirty skills, and telling two
        similarly-worded ones apart is exactly what a small model does worst.
        """
        body = {
            "model": self.model,
            # The history is here for one reason: a follow-up like "uska
            # headquarter kahan hai" cannot be turned into a search query
            # without knowing what "uska" was.
            # Without the date it writes "richest person 2023" into the
            # search box and then answers with a three-year-old ranking.
            "messages": [{"role": "system", "content": WEB_CHECK.format(
                             today=datetime.date.today().strftime("%d %B %Y"))},
                         *(history or [])[-PRONOUN_TURNS:],
                         {"role": "user", "content": question}],
            "stream": False,
            "keep_alive": config.KEEP_ALIVE,
            "format": WEB_SCHEMA,
            "think": False,
            # A boolean and a search query. Anything longer than this is the
            # same degeneration running away with the context window.
            "options": {"temperature": 0.0, "num_predict": 120, "num_ctx": 4096,
                        "repeat_penalty": 1.1},
        }
        try:
            resp = await self._client.post(f"{self.url}/api/chat", json=body, timeout=60.0)
            if resp.status_code == 400 and "think" in resp.text.lower():
                body.pop("think")
                resp = await self._client.post(f"{self.url}/api/chat", json=body, timeout=60.0)
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            log.warning("web check failed: %s -- looking it up anyway", exc)
            return True, question

        payload = resp.json()
        _timings("web-check", payload)
        parsed = _extract_json(payload.get("message", {}).get("content", ""))
        # An unreadable answer means the check did not happen; searching is the
        # safe side of that coin, since a stale answer looks just as confident.
        if parsed is None:
            return True, question
        query = str(parsed.get("query") or "").strip() or question
        return bool(parsed.get("needs_web", True)), query

    @staticmethod
    def _is_devanagari(text: str) -> bool:
        """Did the answer come back in Hindi script instead of Hinglish?

        A stray borrowed word is fine; a whole sentence is not, and the owner
        cannot read it comfortably. One in seven characters is well clear of
        both cases.
        """
        stripped = "".join(text.split())
        if not stripped:
            return False
        return len(_DEVANAGARI.findall(stripped)) > len(stripped) * 0.15

    async def converse(self, question: str, sources: str = "",
                       history: list[dict] | None = None, facts: str = "") -> str:
        """Answer, and insist on the language the owner actually reads."""
        answer = await self._converse(question, sources, history, facts=facts)
        if not self._is_devanagari(answer):
            return answer

        log.info("answer came back in Devanagari -- asking again in Hinglish")
        answer = await self._converse(question, sources, history, facts=facts, correction=(
            "Your previous answer was written in Devanagari script and was "
            "discarded. Write the same answer again using ONLY English letters "
            "-- Hindi words spelled out in Latin script, the way the owner "
            "types. Example: 'ISRO Bharat ka space research organisation hai.'"
        ))
        # A second slip is still better than nothing, so it goes through.
        return answer

    async def _converse(self, question: str, sources: str = "",
                        history: list[dict] | None = None,
                        correction: str | None = None, facts: str = "") -> str:
        """Answer a question in plain words instead of routing it to a device.

        Planning and answering pull in opposite directions: a plan must be
        terse, schema-shaped and never state a fact, while an answer must be
        as long as the question deserves and is nothing but facts. Forcing
        both through one prompt is what made general questions come back as
        useless twenty-word stubs, so answering gets its own call with none of
        the planner's constraints.
        """
        rules = CHAT_SYSTEM.format(name=config.SERVER_NAME) + facts
        if sources:
            # Snippets carry no dates, so without knowing what day it is the
            # model happily picks a three-year-old ranking over this year's.
            today = datetime.date.today().strftime("%d %B %Y")
            rules += (
                f"\n\nToday's date is {today}. Where two results disagree, trust "
                "the one that is about the most recent period, and say which "
                "period your answer is for."
                "\n\nWeb results are given below. Answer ONLY from them, and lead "
                "with the direct answer. Use nothing that is not in them -- do "
                "not add further names or numbers from memory to round the "
                "answer out. If they do not cover the question, say so plainly. "
                "Still answer in Hinglish, in English letters."
                f"\n\n{sources}"
            )
        else:
            rules += (
                "\n\nAnswer from what you already know. If the question needs "
                "today's information -- a price, a score, the news, who currently "
                "holds some position -- say that you would need to look it up."
            )

        messages = [{"role": "system", "content": rules}]
        # Enough to resolve a follow-up, little enough that there is nothing
        # old sitting in front of the model asking to be repeated.
        messages.extend((history or [])[-PRONOUN_TURNS:])
        messages.append({"role": "user", "content": question})
        if correction:
            messages.append({"role": "system", "content": correction})

        body = {
            "model": self.model,
            "messages": messages,
            "stream": False,
            "keep_alive": config.KEEP_ALIVE,
            "think": False,      # the owner is waiting; reasoning doubles the wait
            # Writing Hinglish prose is off the beaten path for an 8B model, and
            # off the beaten path is where it starts repeating itself: without
            # a repeat penalty "ISRO kya hai" comes back as the same broken
            # sentence nine times over.
            "options": {"temperature": 0.3, "num_predict": 320, "num_ctx": 4096,
                        "repeat_penalty": 1.18, "top_p": 0.9},
        }
        try:
            resp = await self._client.post(f"{self.url}/api/chat", json=body)
            if resp.status_code == 400 and "think" in resp.text.lower():
                body.pop("think")
                resp = await self._client.post(f"{self.url}/api/chat", json=body)
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            log.error("ollama chat failed: %s", exc)
            return "AI model se baat nahi ho pa rahi. Ollama chal raha hai?"

        payload = resp.json()
        _timings("answer", payload)
        raw = payload.get("message", {}).get("content", "")
        return _THINK_TAGS.sub("", raw).strip() or "Iska jawab nahi bana paya."

    async def _ask(self, message: str, catalog: list[dict],
                   history: list[dict] | None = None,
                   correction: str | None = None, facts: str = "") -> dict:
        """One round-trip to the model."""
        messages = [{
            "role": "system",
            "content": SYSTEM.format(
                name=config.SERVER_NAME,
                catalog=_describe(catalog),
                facts=facts,
                device_rule=(MANY_DEVICE_RULE if _real_devices(catalog) > 1
                             else ONE_DEVICE_RULE)),
        }]
        messages.extend(history or [])
        messages.append({"role": "user", "content": message})
        if correction:
            messages.append({"role": "system", "content": correction})

        body = {
            "model": self.model,
            "messages": messages,
            "stream": False,
            "keep_alive": config.KEEP_ALIVE,
            "format": PLAN_SCHEMA,
            "think": False,          # qwen3 reasons by default; routing doesn't need it
            # Rarely, and always at the end of the object, the model falls
            # into emitting "</think>" forever instead of closing the JSON.
            # Unbounded, that runs to the end of the context window -- 4096
            # tokens at ten a second is the seventy-five-second hang the owner
            # sees as "it froze". A plan is fifty tokens; two hundred is room
            # to spare and a hard floor under the worst case.
            "options": {"temperature": 0.1, "repeat_penalty": 1.1, "num_ctx": 4096,
                        "num_predict": 200},
        }
        try:
            resp = await self._client.post(f"{self.url}/api/chat", json=body)
            if resp.status_code == 400 and "think" in resp.text.lower():
                # Models without a reasoning mode reject the flag outright, so
                # swapping ASSISTANT_MODEL should not break the server.
                body.pop("think")
                resp = await self._client.post(f"{self.url}/api/chat", json=body)
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            log.error("ollama call failed: %s", exc or type(exc).__name__)
            return {"reply": "AI ne jawab dene mein bahut der laga di. "
                             "Mac pe load zyada ho to aisa hota hai -- dobara bolo.",
                    "skill": "", "device_id": "", "args": {}, "failed": True}

        payload = resp.json()
        _timings("plan", payload)
        raw = payload.get("message", {}).get("content", "")
        plan = _extract_json(raw)
        if plan is None:
            log.warning("unparseable plan: %r", raw[:300])
            return {"reply": "Samajh nahi aaya, dobara bolo.",
                    "skill": "", "device_id": "", "args": {}, "failed": True}

        return {
            "failed": False,
            "reply": str(plan.get("reply") or "").strip(),
            "skill": str(plan.get("skill") or "").strip(),
            "device_id": str(plan.get("device_id") or "").strip(),
            "args": plan.get("args") if isinstance(plan.get("args"), dict) else {},
        }
