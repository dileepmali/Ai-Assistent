"""Using the Mac by looking at it.

A mission (autopilot.py) works through skills that already exist. This works
through the screen, which means it works on software nobody wrote a skill for
-- Jira, Figma, a bank's website, a settings pane buried four clicks deep.

The loop is deliberately plain: take a screenshot, ask what to do about it, do
that one thing, take another screenshot. One action per turn rather than a
batch, because the only way to know a click landed is to look again, and a
plan made three screens ago is a plan made about a screen that no longer
exists.

Cost is the real constraint here, not capability. Every turn sends an image, so
the step limit is half the mission one, and the older screenshots are dropped
from the conversation as it goes -- the model needs to see where it is now and
be told where it has been, not shown eight pictures of the past.
"""

import asyncio
import json
import logging

from . import config, feed
from .gpt import GPT, Unavailable

log = logging.getLogger("computer")

# How many screenshots stay in the conversation. One is the current screen;
# the one before it is what makes "the dialog I just closed" mean anything.
KEEP_IMAGES = 2

SYSTEM = """You are operating the owner's Mac by looking at its screen.

Each turn you get a fresh screenshot and you choose exactly ONE action. Then
you see the result and choose again.

Reply with JSON only:
  {{"reason": "...", "action": "click|double_click|right_click|type|key|scroll|wait|done|fail",
    "x": 0, "y": 0, "text": "", "keys": "", "amount": -5, "say": ""}}

  reason  - one short line on why this action, in English. It is a log, not a
            speech.
  x, y    - PIXELS IN THE IMAGE YOU ARE LOOKING AT, measuring from its top-left
            corner. The image is {width} by {height}. Do not scale anything
            yourself; do not use percentages. Aim at the middle of the target.
  text    - for "type", exactly what to type into whatever is focused.
  keys    - for "key": 'enter', 'escape', 'tab', 'cmd+t', 'cmd+shift+n', 'down'.
  amount  - for "scroll": negative goes down the page, positive goes up.
  say     - ONLY on "done" or "fail": the sentence the owner reads. Hinglish,
            Hindi words in English letters, never Devanagari, never plain
            English. Address them as "aap".

Rules that matter:
- Click what you can actually SEE in this screenshot. If the thing you want is
  not visible, scroll or open the menu that would reveal it -- never click a
  coordinate you are hoping something is at.
- One action per turn. Typing into a field takes two turns: click it, then type.
- Before typing over existing text, select it (cmd+a) or the new text lands
  next to the old.
- Check your own work. If the screen looks the same as before, your last action
  did not land: try a different target, do not repeat the same click.
- "wait" is for a page that is still loading. Use it sparingly.
- Answer "done" the moment the goal is visibly achieved on screen, and "fail"
  as soon as you are stuck. Guessing on is how a wrong click becomes ten wrong
  clicks.
- Never enter a password, a card number or an OTP. If one is being asked for,
  answer "fail" and say the owner has to do that part.

The goal: {goal}"""


class Computer:
    def __init__(self, hub, gpt: GPT):
        self.hub = hub
        self.gpt = gpt

    def available(self) -> bool:
        return self.gpt.available() and self._eyes() is not None

    def _eyes(self):
        """The first connected device that can both see and be clicked."""
        for device in self.hub.connected():
            if device.skill("see_screen") and device.skill("click"):
                return device
        return None

    async def _shot(self, device_id: str) -> dict:
        result = await self.hub.invoke(device_id, "see_screen", {})
        if not result.get("ok"):
            raise RuntimeError(str(result.get("error") or "screenshot nahi liya ja saka"))
        output = result.get("output")
        if not isinstance(output, dict) or not output.get("image"):
            raise RuntimeError("screenshot khaali aaya")
        return output

    async def run(self, goal: str, *, max_steps: int = 0) -> dict:
        """Drive the Mac until the goal is met, or until it is clearly not."""
        if not self.gpt.available():
            raise Unavailable("Screen dekh ke control karne ke liye OpenAI key chahiye.")
        device = self._eyes()
        if device is None:
            raise Unavailable("Koi aisa device juda nahi hai jise dekh ke chalaya ja sake.")

        limit = max_steps or config.MAX_CONTROL_STEPS
        feed.note(f"Screen control: {goal}", kind="think")

        messages: list[dict] = [{"role": "system", "content": ""}]
        trace: list[dict] = []

        for step in range(limit):
            shot = await self._shot(device.device_id)
            # The system prompt carries the image size, and the size can change
            # mid-run when the owner plugs in a monitor, so it is rewritten
            # every turn rather than fixed at the start.
            messages[0] = {"role": "system", "content": SYSTEM.format(
                goal=goal, width=shot["width"], height=shot["height"])}
            messages.append({"role": "user", "content": [
                {"type": "text",
                 "text": f"Step {step + 1} of {limit}. This is the screen right now."},
                {"type": "image_url", "image_url": {
                    "url": f"data:image/png;base64,{shot['image']}", "detail": "high"}},
            ]})
            _drop_old_images(messages)

            # Fast tier: it is the vision/computer-use model and half
            # the smart price, and this loop sends a screenshot every
            # turn -- the one place tier choice is real money.
            reply = await self.gpt.say(messages, tier="fast",
                                       force_json=True, max_tokens=400,
                                       temperature=0.0)
            messages.append({"role": "assistant", "content": reply})
            move = _parse(reply)
            action = str(move.get("action") or "fail").lower()
            reason = str(move.get("reason") or "")[:120]
            log.info("step %d: %s -- %s", step + 1, action, reason)

            if action in ("done", "fail"):
                said = str(move.get("say") or "").strip() or (
                    "Ho gaya." if action == "done" else "Yahan main atak gaya.")
                feed.note(said, kind="done" if action == "done" else "fail")
                feed.finished(f"screen: {goal}", said, ok=(action == "done"))
                return {"report": said, "steps": step, "trace": trace,
                        "ok": action == "done"}

            outcome = await self._act(device.device_id, action, move, shot)
            trace.append({"step": step + 1, "action": action, "why": reason,
                          "result": outcome})
            feed.note(f"{action}: {reason}", kind="act")
            messages.append({"role": "user", "content": f"Result: {outcome}"})

        report = f"{limit} step tak koshish ki, poora nahi hua."
        feed.note(report, kind="fail")
        feed.finished(f"screen: {goal}", report, ok=False)
        return {"report": report, "steps": limit, "trace": trace, "ok": False}

    async def _act(self, device_id: str, action: str, move: dict, shot: dict) -> str:
        """Carry out one action, translating image pixels into screen points.

        The model is shown a shrunken screenshot and answers in that image's
        own pixels, which is the only frame of reference it actually has. The
        Mac clicks in points. Doing the conversion here, once, is what keeps
        the model from having to reason about retina scaling -- which it gets
        wrong roughly half the time when asked.
        """
        if action == "wait":
            await asyncio.sleep(2)
            return "waited 2 seconds"

        scale_x = shot["screen_width"] / max(shot["width"], 1)
        scale_y = shot["screen_height"] / max(shot["height"], 1)

        if action in ("click", "double_click", "right_click"):
            try:
                x = float(move.get("x", 0)) * scale_x
                y = float(move.get("y", 0)) * scale_y
            except (TypeError, ValueError):
                return "FAILED: x/y number nahi the"
            # A coordinate off the edge is the model having hallucinated a
            # target rather than a rounding error, and clicking the clamped
            # version of it would hit something real and wrong.
            if not (0 <= x <= shot["screen_width"] and 0 <= y <= shot["screen_height"]):
                return "FAILED: that point is off the screen"
            args = {"x": round(x), "y": round(y),
                    "button": "right" if action == "right_click" else "left",
                    "clicks": "2" if action == "double_click" else "1"}
            return await self._invoke(device_id, "click", args)

        if action == "type":
            return await self._invoke(device_id, "type_text",
                                      {"text": str(move.get("text") or "")})
        if action == "key":
            return await self._invoke(device_id, "press_key",
                                      {"keys": str(move.get("keys") or "")})
        if action == "scroll":
            return await self._invoke(device_id, "scroll",
                                      {"amount": str(move.get("amount", -5))})
        return f"FAILED: '{action}' koi action nahi hai"

    async def _invoke(self, device_id: str, skill: str, args: dict) -> str:
        result = await self.hub.invoke(device_id, skill, args)
        if result.get("ok"):
            return str(result.get("output") or "ok")
        return f"FAILED: {result.get('error')}"


def _drop_old_images(messages: list[dict]) -> None:
    """Keep the last few screenshots and replace the rest with a note.

    Left alone, turn twelve carries eleven full-detail images and costs more
    than the first eleven turns put together, for information the model has
    already acted on.
    """
    seen = 0
    for message in reversed(messages):
        content = message.get("content")
        if not isinstance(content, list):
            continue
        if not any(part.get("type") == "image_url" for part in content):
            continue
        seen += 1
        if seen > KEEP_IMAGES:
            text = next((p.get("text", "") for p in content
                         if p.get("type") == "text"), "")
            message["content"] = f"{text} (screenshot dropped to save cost)"


def _parse(reply: str) -> dict:
    try:
        parsed = json.loads(reply)
    except (ValueError, TypeError):
        # A turn that came back unreadable is a turn that decided nothing, and
        # carrying on would mean acting on a default. Stopping is correct.
        log.warning("unreadable action: %r", reply[:150])
        return {"action": "fail", "say": "Screen samajh nahi aaya, ruk gaya."}
    return parsed if isinstance(parsed, dict) else {"action": "fail"}
