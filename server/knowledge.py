"""The two skills the server performs itself: answering, and looking things up.

Every other skill lives on a device and arrives over a WebSocket. These two
have no device -- one is the model thinking, the other is the model reading the
web -- but the brain only ever picks from what the hub advertises, so rather
than carve a special case into the planner they are published through a
loopback that makes the server look like one more connected device.

That keeps the promise the project started with intact in both directions:
anything that touches the Mac or the phone still runs locally with no network
at all, and only a question the owner asked out loud ever leaves the machine.
"""

import asyncio
import html
import logging
import re

import httpx

from . import config
from .google import _SKILLS as GOOGLE_SKILLS
from shared import protocol

log = logging.getLogger("knowledge")

DEVICE_ID = "server-brain"

# DuckDuckGo's lite endpoint returns plain server-rendered HTML with no
# JavaScript, no API key and no account -- the only search that fits a project
# whose whole premise is that it costs nothing to run.
SEARCH_URL = "https://lite.duckduckgo.com/lite/"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

_RESULT = re.compile(
    r"class=['\"]result-link['\"][^>]*>(.*?)</a>.*?"
    r"class=['\"]result-snippet['\"]>(.*?)</td>",
    re.S,
)
_TAGS = re.compile(r"<[^>]+>")


def _text(fragment: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(_TAGS.sub("", fragment))).strip()


async def search(query: str, limit: int = 4) -> list[dict]:
    """Top results for a query, as title/snippet pairs."""
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
        resp = await client.post(SEARCH_URL, data={"q": query},
                                 headers={"User-Agent": UA})
        resp.raise_for_status()

    results = []
    for title, snippet in _RESULT.findall(resp.text):
        title, snippet = _text(title), _text(snippet)
        if title and snippet:
            # A snippet past this length is the page's boilerplate, not its
            # answer, and the model pays to read every word of it.
            results.append({"title": title, "snippet": snippet[:320]})
        if len(results) >= limit:
            break
    return results


SPECS = [
    protocol.tool_spec(
        "remember",
        "Store something about the owner for good. Use when they tell you a "
        "fact about themselves or ask you to keep something in mind: their "
        "name, where they live, who someone is, what they prefer, a decision "
        "they made. Not for a one-off instruction.",
        {"fact": "the thing to remember, written as a full sentence"},
    ),
    protocol.tool_spec(
        "forget",
        "Remove something the assistant was remembering about the owner.",
        {"about": "a word or two from the fact to drop"},
    ),
    protocol.tool_spec(
        "what_you_know",
        "Read the whole memory back as a list. ONLY for when the owner asks "
        "what you remember in general -- \"tumhe kya kya yaad hai\", \"sab "
        "bhool jao kya yaad hai\". A question about one particular thing "
        "(\"mera naam kya hai\") is not this: you already know the answer, "
        "so use \"answer\" and just say it.",
    ),
    protocol.tool_spec(
        "remind_me",
        "Set a reminder. Use whenever the owner asks to be told, reminded or "
        "warned about something later.",
        {"what": "what to remind them about, in their own words",
         "when": "when, exactly as they said it: '10 minute baad', "
                 "'shaam 6 baje', 'kal subah 8 baje'"},
    ),
    protocol.tool_spec(
        "reminders",
        "List the reminders that are still pending.",
    ),
    protocol.tool_spec(
        "cancel_reminder",
        "Cancel a reminder that was set earlier.",
        {"about": "a word or two from the reminder to cancel"},
    ),
    protocol.tool_spec(
        "look_at_screen",
        "Look at what is on the Mac's screen right now and answer a question "
        "about it. Use for anything that refers to what the owner is looking "
        "at: 'ye error kya hai', 'screen pe kya likha hai', 'is code mein "
        "kya galat hai', 'ye kya keh raha hai'.",
        {"question": "what they want to know about the screen"},
    ),
    protocol.tool_spec(
        "answer",
        "Answer any question that is not about one of the owner's devices: "
        "anything they told you to remember about themselves, general "
        "knowledge, explanations, definitions, comparisons, maths, "
        "code, translation, writing, advice, and also news, prices, scores, "
        "weather or anything about the present day. It decides for itself "
        "whether the question needs looking up on the internet first, so send "
        "every non-device question here.",
        {"question": "the owner's question, written out in full"},
    ),
]


# These only appear in the catalog when an OpenAI key is configured. Showing
# the planner a skill that is going to fail is worse than not having it: it
# picks the impressive-sounding one, the owner gets an error about a key they
# have never heard of, and the thing they actually asked for never runs.
GPT_SPECS = [
    protocol.tool_spec(
        "mission",
        "Carry out a BIG job that needs several steps chained together, where "
        "each step depends on what the last one found. Use when the owner asks "
        "for something that plainly cannot be one skill: 'downloads saaf karo "
        "aur badi files ki list do', 'ye folder padho aur summary banao'. Do "
        "NOT use for a single action -- 'volume 30 karo' is not a mission.",
        {"goal": "the whole job, in the owner's own words"},
        timeout=900,
    ),
    protocol.tool_spec(
        "use_screen",
        "Operate the Mac by LOOKING at the screen and clicking, for an app or "
        "a website that has no skill of its own -- Jira, a browser form, a "
        "settings pane, any button. Slow, so only when no ordinary skill can "
        "do it.",
        {"goal": "what to accomplish on screen"},
        timeout=900,
    ),
    protocol.tool_spec(
        "ask_team",
        "Hand a request to the AI office, where four workers split it up: "
        "research, device operations, drafting and analysis. Use when a "
        "request has genuinely different kinds of work in it at once -- "
        "'pata karo X kya hai, phir uspe ek message likh do'.",
        {"request": "what the owner wants, in full"},
        timeout=900,
    ),
    protocol.tool_spec(
        "search_my_files",
        "Search the owner's OWN documents by meaning rather than by filename, "
        "and answer from what they say. Use when they are asking about "
        "something in their own papers, notes or downloads: 'wo rent agreement "
        "kahan hai', 'mere notes mein budget ke baare mein kya likha hai'.",
        {"question": "what they are looking for"},
        timeout=180,
    ),
    protocol.tool_spec(
        "index_my_files",
        "Read through the owner's Documents, Desktop and Downloads and build "
        "the search index. Needed once before search_my_files works, and again "
        "after a lot of new files. Takes a couple of minutes.",
        timeout=1800,
    ),
    protocol.tool_spec(
        "new_skill",
        "Write a brand new skill for the Mac, from a description, when the "
        "owner asks for something the assistant genuinely cannot do yet. The "
        "generated code is shown to them before it is used.",
        {"description": "what the new skill should do"},
        dangerous=True,
        timeout=300,
    ),
    protocol.tool_spec(
        "take_notes",
        "Start listening to a meeting and taking notes from it.",
        {"title": "what the meeting is about, optional"},
    ),
    protocol.tool_spec(
        "stop_notes",
        "Stop the meeting recording and hand back the notes: decisions, action "
        "items and open questions.",
        timeout=300,
    ),
]


_CLOUD_SKILLS = {spec["name"] for spec in GPT_SPECS}


class Knowledge:
    """Runs the server's own skills and speaks the hub's protocol back."""

    def __init__(self, hub, brain, facts, reminders, recent=None, cloud=None,
                 google=None):
        self.hub = hub
        self.brain = brain
        self.facts = facts
        self.reminders = reminders
        # Answering a follow-up ("aur uske baare mein batao") needs the same
        # rolling history the planner sees, and only the server owns that list.
        self.recent = recent or (lambda: [])
        # Everything that needs OpenAI, in one bag, so this class keeps working
        # untouched when there is no key: `cloud` is simply None and the eight
        # skills that depend on it never reach the catalog.
        self.cloud = cloud
        # Same absent-until-connected property as the cloud half: no Google
        # token, no email/calendar skills in the catalog, local assistant
        # untouched.
        self.google = google

    def specs(self) -> list[dict]:
        base = list(SPECS)
        if self.cloud is not None and self.cloud.available():
            base += GPT_SPECS
        if self.google is not None:
            base += self.google.specs()
        return base

    # ---- the skill -----------------------------------------------------

    async def answer(self, question: str, history: list[dict] | None = None) -> str:
        """One question in, one answer out -- from memory or from the web.

        Which of the two it is gets decided here rather than by the planner.
        Offline is not a failure mode: if the lookup cannot happen the answer
        still comes back, just labelled as memory rather than as fact.
        """
        online, query = await self.brain.needs_web(question, history)
        facts = self.facts.as_prompt()
        if not online:
            return await self.brain.converse(question, history=history, facts=facts)

        try:
            # The rewritten query is what goes to the search box; the owner's
            # own words are what the answer gets written against.
            results = await search(query)
        except httpx.HTTPError as exc:
            log.warning("search failed: %s -- answering from memory", exc)
            fallback = await self.brain.converse(question, history=history, facts=facts)
            return (f"{fallback}\n\n(Internet tak nahi pahunch paya, ye meri "
                    f"purani jaankari se hai. Device wale kaam abhi bhi chalenge.)")

        if not results:
            log.info("no results for %r -- answering from memory", question[:60])
            fallback = await self.brain.converse(question, history=history, facts=facts)
            return f"{fallback}\n\n(Internet pe iske baare mein kuch mila nahi.)"

        sources = "\n\n".join(f"[{i}] {r['title']}\n{r['snippet']}"
                               for i, r in enumerate(results, 1))
        log.info("looked up %r -- %d results", query[:70], len(results))
        return await self.brain.converse(question, sources=sources, history=history,
                                         facts=facts)

    async def look_at_screen(self, question: str,
                             history: list[dict] | None = None) -> str:
        """Read the screen, then answer about what is on it.

        Two halves that live in different places: the reading happens on the
        device, because only the device can see its own screen, and the
        answering happens here, because that is where the model is. Splitting
        it means the owner asks one question instead of running an OCR and
        then pasting the result back in.
        """
        for device in self.hub.connected():
            if device.skill("read_screen") is None:
                continue

            result = await self.hub.invoke(device.device_id, "read_screen", {})
            if not result.get("ok"):
                # The permission message is written for the owner already;
                # wrapping it in an apology would only bury the instruction.
                return str(result.get("error") or "Screen padha nahi ja saka.")

            screen = str(result.get("output") or "").strip()
            if not screen or "koi text nahi" in screen:
                return "Screen pe koi text nahi mila."

            if not question:
                return screen
            return await self.brain.converse(
                question,
                sources=f"[screen] What is on the screen right now:\n{screen}",
                history=history, facts=self.facts.as_prompt())

        return "Koi aisa device juda nahi hai jo apni screen padh sake."

    async def run(self, skill: str, args: dict,
                  history: list[dict] | None = None) -> str:
        if self.google is not None and skill in GOOGLE_SKILLS:
            return await self.google.run(skill, args)
        if skill in _CLOUD_SKILLS:
            if self.cloud is None or not self.cloud.available():
                raise ValueError(
                    "Iske liye OpenAI key chahiye. Terminal mein "
                    "`export OPENAI_API_KEY=sk-...` karke ./launchd/restart.sh chalao.")
            return await self._cloud(skill, args)
        if skill == "remember":
            return self.facts.add(str(args.get("fact") or ""))
        if skill == "forget":
            return self.facts.forget(str(args.get("about") or ""))
        if skill == "what_you_know":
            return self.facts.listing()
        if skill == "remind_me":
            return self.reminders.add(str(args.get("what") or ""),
                                      str(args.get("when") or ""))
        if skill == "reminders":
            return self.reminders.listing()
        if skill == "cancel_reminder":
            return self.reminders.cancel(str(args.get("about") or ""))
        if skill == "look_at_screen":
            return await self.look_at_screen(str(args.get("question") or ""),
                                             history)
        if skill == "answer":
            question = str(args.get("question") or "").strip()
            if not question:
                raise ValueError("sawaal kya hai?")
            return await self.answer(question, history)
        raise ValueError(f"'{skill}' naam ka koi skill nahi hai")

    # ---- looking like a device ------------------------------------------

    async def _cloud(self, skill: str, args: dict) -> str:
        """The eight skills that live on the other side of an API key.

        Each one is a thin hand-off: the planner has already decided which of
        them to run, and the module behind it owns everything after that.
        """
        cloud = self.cloud
        if skill == "mission":
            goal = str(args.get("goal") or "").strip()
            if not goal:
                raise ValueError("kaam kya karna hai?")
            result = await cloud.autopilot.run(goal)
            return result["report"]
        if skill == "use_screen":
            goal = str(args.get("goal") or "").strip()
            if not goal:
                raise ValueError("screen pe karna kya hai?")
            result = await cloud.computer.run(goal)
            return result["report"]
        if skill == "ask_team":
            request = str(args.get("request") or "").strip()
            if not request:
                raise ValueError("team ko kya bolna hai?")
            result = await cloud.office.handle(request)
            return result["reply"]
        if skill == "search_my_files":
            return await cloud.lifesearch.ask(str(args.get("question") or ""))
        if skill == "index_my_files":
            return await cloud.lifesearch.build()
        if skill == "new_skill":
            return await cloud.forge.create(str(args.get("description") or ""))
        if skill == "take_notes":
            return cloud.scribe.start(str(args.get("title") or ""))
        if skill == "stop_notes":
            return await cloud.scribe.stop()
        raise ValueError(f"'{skill}' naam ka koi skill nahi hai")

    async def join(self) -> None:
        """Advertise these skills to the hub, so the brain can pick them."""
        from .hub import Device
        await self.hub.join(Device(
            device_id=DEVICE_ID,
            name=config.SERVER_NAME,
            platform="server",
            skills=self.specs(),
            ws=_Loopback(self),
        ))


class _Loopback:
    """Stands in for a device's WebSocket.

    The hub knows one way to call a skill: send an invoke, then wait on the
    future that an arriving result resolves. Skills inside the server have no
    socket to carry that, so this plays both ends -- it accepts the invoke and
    resolves the very future the hub is already waiting on. Dispatching in a
    task rather than inline is what keeps the hub's timeout meaningful; a
    search that hangs then fails like any other slow device would.
    """

    def __init__(self, knowledge: Knowledge):
        self._k = knowledge

    async def send_json(self, message: dict) -> None:
        if message.get("type") == protocol.INVOKE:
            asyncio.create_task(self._dispatch(message))

    async def _dispatch(self, message: dict) -> None:
        req_id = str(message.get("req_id", ""))
        try:
            output = await self._k.run(str(message.get("skill", "")),
                                       message.get("args") or {},
                                       self._k.recent())
            payload = {"ok": True, "output": output, "error": None}
        except Exception as exc:
            log.warning("local skill failed: %s", exc)
            payload = {"ok": False, "output": None, "error": str(exc)}
        self._k.hub.resolve(DEVICE_ID, req_id, payload)
