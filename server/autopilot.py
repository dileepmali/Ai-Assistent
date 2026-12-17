"""Missions: one sentence in, many steps out.

The local planner answers exactly one question -- "which single skill runs
next" -- and it answers it well precisely because that is all it is ever
asked. Hand it "meri Downloads saaf karo, badi files dhoondo aur mujhe list
bhejo" and it picks the first skill it recognises and stops.

A mission is the other shape. GPT gets the whole catalog as callable tools and
keeps going: call, read the result, decide the next call, and stop when the
goal is actually met rather than when one skill has run. That loop is the
thing worth paying a cloud model for, and it is why this file exists at all.

Two limits keep it honest. Steps are capped, because a loop that cannot end is
the only bug here that costs money. And destructive skills are off by default:
an agent that decided by itself to empty a folder would be right eventually and
catastrophic once, so the owner has to ask for that in the same breath as the
goal.
"""

import logging

from . import config, feed
from .gpt import GPT, Unavailable, as_tools, parse_args, split_call

log = logging.getLogger("autopilot")

SYSTEM = """You are JARVIS, running a mission on the owner's own devices.

You have been given a goal, not a single instruction. Work until the goal is
genuinely met, then stop and report.

How to work:
- Call the tools you were given. They are real skills on the owner's real Mac
  and phone; each one runs the moment you call it.
- Look at what a tool actually returned before deciding the next step. A
  listing that came back empty means something, and guessing past it wastes a
  step.
- Chain freely. Search for a file, then read it, then act on what it says.
- Several independent steps can be requested in one turn; ones that depend on
  each other cannot, so do those one at a time.
- If a tool fails, try a different route once. If that fails too, stop and say
  what blocked you -- a half-finished job reported as finished is worse than an
  honest failure.
- Never invent a result. If you did not run a tool, you do not know the answer.

When you are done, reply with no tool calls. That reply is the whole report the
owner reads, so lead with what you achieved, then anything they need to know.
{hinglish}

{limits}"""


class Autopilot:
    def __init__(self, hub, gpt: GPT, facts=None):
        self.hub = hub
        self.gpt = gpt
        self.facts = facts

    def available(self) -> bool:
        return self.gpt.available()

    async def run(self, goal: str, *, allow_dangerous: bool = False,
                  max_steps: int = 0) -> dict:
        """Work at a goal until it is met. Returns the report and a trace."""
        if not self.gpt.available():
            raise Unavailable(
                "Mission mode ke liye OpenAI key chahiye. Bina uske main ek "
                "baar mein ek hi kaam kar sakta hoon.")

        limit = max_steps or config.MAX_MISSION_STEPS
        catalog = self.hub.catalog()
        # Dangerous skills are withheld from missions, always. A blanket
        # "allow_dangerous" ticked before the mission starts is not the same
        # as the owner seeing "trash_email (query=category:promotions)" and
        # saying haan to that exact action -- and only the second is real
        # approval. Filtering here rather than refusing at call time means
        # the model never sees the tool, so it never builds a plan around
        # one it will not be allowed to finish; if the goal needs one, it
        # stops and names it, and the owner asks for it directly, where the
        # confirmation flow stands in front.
        if allow_dangerous:
            log.warning("mission asked for dangerous skills -- withheld; "
                        "owner confirmation is per-action, not per-mission")
        dangerous = {e["name"] for e in catalog if e.get("dangerous")}
        tools = as_tools(catalog, skip=dangerous)
        if not tools:
            return {"report": "Koi device juda nahi hai, to mission chalane ko "
                              "kuch hai hi nahi.", "steps": 0, "ok": False}

        system = SYSTEM.format(
            hinglish=_HINGLISH,
            limits=(f"You have at most {limit} tool-calling turns. "
                    + "Destructive skills have been withheld; if the goal needs "
                      "one, stop and say which -- the owner will ask for it "
                      "directly and confirm that exact action."))

        messages = [{"role": "system", "content": system}]
        if self.facts is not None:
            known = self.facts.as_prompt()
            if known.strip():
                messages.append({"role": "system", "content": known})
        messages.append({"role": "user", "content": goal})

        feed.note(f"Mission: {goal}", kind="think")
        trace: list[dict] = []

        for step in range(limit):
            message = await self.gpt.chat(messages, tools=tools, max_tokens=1200)
            calls = message.get("tool_calls") or []

            if not calls:
                report = (message.get("content") or "").strip() or "Ho gaya."
                feed.note("Mission poora hua", kind="done")
                feed.finished(goal, report, ok=True)
                return {"report": report, "steps": len(trace), "trace": trace,
                        "ok": True}

            messages.append(message)
            for call in calls:
                result = await self._invoke(call, trace)
                messages.append(result)

        # Out of steps rather than out of work. Say so plainly and hand back
        # what did happen -- the owner can re-run with a narrower goal.
        done = ", ".join(t["skill"] for t in trace[-5:]) or "kuch nahi"
        report = (f"{limit} step ke baad ruk gaya, kaam poora nahi hua. "
                  f"Abhi tak ye chalaya: {done}.")
        feed.note("Mission step limit pe ruk gaya", kind="fail")
        feed.finished(goal, report, ok=False)
        return {"report": report, "steps": len(trace), "trace": trace, "ok": False}

    async def _invoke(self, call: dict, trace: list[dict]) -> dict:
        """Run one tool call and shape the result the way OpenAI expects back."""
        function = call.get("function") or {}
        device_id, skill = split_call(function.get("name") or "")
        args = parse_args(function.get("arguments"))

        feed.note(f"{skill} chala raha hai", kind="act")
        result = await self.hub.invoke(device_id, skill, args)

        if result.get("ok"):
            output = result.get("output")
            if isinstance(output, dict):
                output = output.get("summary") or str(output)
            body = str(output or "ho gaya")
        else:
            body = f"FAILED: {result.get('error')}"
            feed.note(f"{skill} fail hua", kind="fail")

        trace.append({"skill": skill, "device": device_id, "args": args,
                      "ok": bool(result.get("ok")), "output": body[:300]})
        # A skill can return a whole folder listing. The model does not need
        # all of it to decide the next step, and every extra line is paid for
        # again on every remaining turn of the mission.
        return {"role": "tool", "tool_call_id": call.get("id"),
                "content": body[:4000]}


_HINGLISH = ("Write the report in Hinglish -- Hindi words in English letters. "
             "Never Devanagari, never plain English. Address the owner as 'aap'.")
