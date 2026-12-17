"""The office, with people in it.

The dashboard has always shown a room full of desks, and the desks have always
been empty -- a picture of a team that did not exist. This is the team.

Four workers, each a separate model call with its own brief and its own reach.
The manager is the only one the owner talks to; it reads the request, decides
who should do what, and hands out tasks. The workers cannot talk to each other,
which is on purpose: a request that passes through two workers is a request
that can come back changed twice, and the manager staying the single point of
assembly is what keeps the answer traceable.

Why split at all, when one model with every tool could do the same work? Two
reasons that showed up immediately. A brief that says "you look things up" is
followed far more closely than one paragraph inside a brief that says you do
six things. And the office needs someone at each desk to be worth drawing --
the status feed here is what the picture reads from.
"""

import asyncio
import logging
import time

from . import config, feed
from .gpt import GPT, Unavailable, as_tools, parse_args, split_call

log = logging.getLogger("office")


class Worker:
    """One desk: a name, a brief, and what they are allowed to touch."""

    def __init__(self, key: str, name: str, title: str, brief: str, *,
                 uses_devices: bool = False, tier: str = "smart"):
        self.key = key
        self.name = name
        self.title = title
        self.brief = brief
        self.uses_devices = uses_devices
        self.tier = tier
        self.state = "idle"
        self.task = ""
        self.since = time.time()

    def snapshot(self) -> dict:
        return {"key": self.key, "name": self.name, "title": self.title,
                "state": self.state, "task": self.task[:120],
                "for_seconds": round(time.time() - self.since)}

    def busy(self, task: str) -> None:
        self.state, self.task, self.since = "working", task, time.time()
        feed.note(task, kind="act", actor=self.key)

    def free(self, outcome: str = "") -> None:
        self.state, self.task, self.since = "idle", "", time.time()
        if outcome:
            feed.note(outcome[:140], kind="done", actor=self.key)


STAFF = [
    Worker("researcher", "Riya", "Research",
           "You look things up and explain them. You have no access to the "
           "owner's devices and must never claim a reading from one. Answer "
           "the task you were given, in full but without padding, and say "
           "plainly when you are not sure. Facts you cannot verify are worth "
           "less than an honest 'pata nahi'.",
           tier="fast"),  # explaining/writing: fast tier, half the smart price
    Worker("operator", "Om", "Operations",
           "You run things on the owner's actual Mac and phone. Every tool you "
           "have is real and takes effect the moment you call it. Chain as many "
           "as the task needs, read what each one returned before the next, and "
           "report exactly what happened -- never what you expected to happen. "
           "If a tool fails twice, stop and say what blocked you.",
           uses_devices=True),
    Worker("writer", "Ansh", "Drafting",
           "You write: messages, replies, summaries, notes, lists. You are "
           "given the material and the audience. Match the owner's own voice -- "
           "short Hinglish sentences, nothing florid. Hand back only the text "
           "itself, with no preamble and no 'here is your draft'.",
           tier="small"),
    Worker("analyst", "Ira", "Analysis",
           "You are given raw material -- a listing, a transcript, a page of "
           "results, notes -- and you find what matters in it. Lead with the "
           "single most important thing, then at most four supporting points. "
           "Never invent a number that is not in the material you were given.",
           tier="small"),
]

MANAGER = """You are the manager of the owner's small AI office. Four people
work for you and you are the only one the owner speaks to.

Your staff:
  ask_researcher - Riya. Looks things up, explains, checks facts. No device access.
  ask_operator   - Om. Actually operates the owner's Mac and phone. Real actions.
  ask_writer     - Ansh. Writes messages, replies, summaries, drafts.
  ask_analyst    - Ira. Reads through material and pulls out what matters.

How to manage:
- Give one person one clear task at a time. A task must stand alone: they
  cannot see the owner's request, this conversation, or each other's work, so
  everything they need goes in the task you write.
- Independent tasks can go out together in one turn. Dependent ones cannot --
  wait for the first to come back before writing the second, because the second
  needs the first one's answer inside it.
- Anything that touches a device goes to Om and only to Om. Nobody else can,
  and nobody else may pretend to.
- Do not do the work yourself. You have no tools of your own except your staff.
- Simple request, one worker. Do not manufacture a committee for "battery
  kitni hai".

When the work is done, reply with no tool calls. That reply goes straight to
the owner: give them the answer, not a description of who did what. {hinglish}"""

_HINGLISH = ("Hinglish mein likho -- Hindi words in English letters, mixed with "
             "English. Never Devanagari, never plain English. Address the owner "
             "as 'aap'. Keep it short unless they asked for detail.")

# A worker chain long enough to be a mistake rather than a plan.
MAX_ROUNDS = 8


class Office:
    def __init__(self, hub, gpt: GPT, facts=None):
        self.hub = hub
        self.gpt = gpt
        self.facts = facts
        self.staff = {w.key: w for w in STAFF}
        self.manager = Worker("manager", "JARVIS", "Manager",
                              "Runs the office.")
        self.current = ""

    def available(self) -> bool:
        return self.gpt.available()

    def snapshot(self) -> dict:
        """What the office looks like right now, for the dashboard."""
        return {"request": self.current,
                "manager": self.manager.snapshot(),
                "staff": [w.snapshot() for w in STAFF],
                "busy": sum(1 for w in STAFF if w.state == "working")}

    # ---- the manager's turn ---------------------------------------------

    def _delegation_tools(self) -> list[dict]:
        return [{
            "type": "function",
            "function": {
                "name": f"ask_{w.key}",
                "description": f"Give {w.name} ({w.title}) a task. {w.brief[:160]}",
                "parameters": {"type": "object", "properties": {
                    "task": {"type": "string",
                             "description": "the complete, self-contained task"},
                }, "required": ["task"]},
            },
        } for w in STAFF]

    async def handle(self, request: str) -> dict:
        """Run one request through the office and come back with an answer."""
        if not self.gpt.available():
            raise Unavailable("Office chalane ke liye OpenAI key chahiye.")

        self.current = request
        self.manager.busy(f"Soch raha hai: {request[:80]}")
        messages = [{"role": "system", "content": MANAGER.format(hinglish=_HINGLISH)}]
        if self.facts is not None and self.facts.as_prompt().strip():
            messages.append({"role": "system", "content": self.facts.as_prompt()})
        messages.append({"role": "user", "content": request})

        tools = self._delegation_tools()
        assignments: list[dict] = []

        try:
            for _ in range(MAX_ROUNDS):
                message = await self.gpt.chat(messages, tools=tools, max_tokens=1200)
                calls = message.get("tool_calls") or []
                if not calls:
                    answer = (message.get("content") or "").strip() or "Ho gaya."
                    feed.finished(request, answer, ok=True)
                    return {"reply": answer, "assignments": assignments, "ok": True}

                messages.append(message)
                # Independent tasks were handed out together, so they run
                # together. Doing them one after another would make a three-way
                # split slower than not splitting at all.
                results = await asyncio.gather(*[
                    self._delegate(call) for call in calls])
                for call, (worker_key, task, output) in zip(calls, results):
                    assignments.append({"worker": worker_key, "task": task,
                                        "output": output[:400]})
                    messages.append({"role": "tool", "tool_call_id": call.get("id"),
                                     "content": output[:4000]})

            answer = "Office ne kaam poora nahi kiya -- bahut zyada round ho gaye."
            feed.finished(request, answer, ok=False)
            return {"reply": answer, "assignments": assignments, "ok": False}
        finally:
            self.manager.free()
            self.current = ""

    async def _delegate(self, call: dict) -> tuple[str, str, str]:
        function = call.get("function") or {}
        key = (function.get("name") or "").replace("ask_", "")
        task = str(parse_args(function.get("arguments")).get("task") or "").strip()
        worker = self.staff.get(key)
        if worker is None:
            return key, task, f"FAILED: '{key}' naam ka koi staff nahi hai"
        if not task:
            return key, task, "FAILED: task khaali tha"

        worker.busy(task)
        try:
            output = await self._work(worker, task)
        except Unavailable as exc:
            output = f"FAILED: {exc}"
        except Exception as exc:  # a worker failing is not the office failing
            log.warning("%s failed: %s", worker.key, exc)
            output = f"FAILED: {exc}"
        worker.free(f"{worker.name}: ho gaya")
        return worker.key, task, output

    async def _work(self, worker: Worker, task: str) -> str:
        """One worker, one task. Only the operator gets real tools."""
        system = (f"You are {worker.name}, {worker.title} in the owner's AI "
                  f"office. {worker.brief}\n\nYou were given one task by the "
                  f"manager. Do it and hand back the result -- the manager reads "
                  f"your answer, not your reasoning, so do not narrate.")
        messages = [{"role": "system", "content": system},
                    {"role": "user", "content": task}]

        if not worker.uses_devices:
            return await self.gpt.say(messages, tier=worker.tier,
                                      max_tokens=900)

        catalog = self.hub.catalog()
        dangerous = {e["name"] for e in catalog if e.get("dangerous")}
        # Om runs unattended, so the destructive half of the catalog is not on
        # his desk at all. The owner deletes their own files.
        tools = as_tools(catalog, skip=dangerous)
        if not tools:
            return "FAILED: koi device juda nahi hai"

        for _ in range(config.MAX_MISSION_STEPS):
            message = await self.gpt.chat(messages, tools=tools, max_tokens=900)
            calls = message.get("tool_calls") or []
            if not calls:
                return (message.get("content") or "").strip() or "ho gaya"
            messages.append(message)
            for call in calls:
                device_id, skill = split_call((call.get("function") or {}).get("name") or "")
                args = parse_args((call.get("function") or {}).get("arguments"))
                feed.note(f"{skill}", kind="act", actor=worker.key)
                result = await self.hub.invoke(device_id, skill, args)
                output = result.get("output")
                if isinstance(output, dict):
                    output = output.get("summary") or str(output)
                body = str(output or "ho gaya") if result.get("ok") \
                    else f"FAILED: {result.get('error')}"
                messages.append({"role": "tool", "tool_call_id": call.get("id"),
                                 "content": body[:3000]})
        return "Step limit tak pahunch gaya, kaam adhoora hai."
