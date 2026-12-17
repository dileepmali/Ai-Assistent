"""Noticing things without being asked.

Everything else in this project waits to be spoken to. That is a real ceiling:
the assistant could see that the same build error has failed four times, or
that a meeting starts in nine minutes, and says nothing, because nobody asked.

So a loop wakes up every few minutes, gathers what is cheaply knowable, and
asks one question -- is any of this worth interrupting a person for? The
honest answer is almost always no, and the prompt is written to make no easy:
an assistant that speaks up about nothing gets muted within a day, and a muted
assistant notices nothing at all.

What it looks at is deliberately cheap and local. The screen is read with
macOS's own OCR, not sent anywhere as an image; the battery and the reminders
were already in hand. Only the short text summary goes to the small model.
"""

import asyncio
import logging
import re
import time

from . import config, feed
from .gpt import GPT, Unavailable

log = logging.getLogger("watcher")

# Never twice about the same thing inside this window, however it was worded.
REPEAT_SECONDS = 3600
# Nothing at all between these hours. An assistant that speaks at 3am is a
# thing people turn off, not a thing they trust.
QUIET_START, QUIET_END = 23, 7

SYSTEM = """You watch over the owner's Mac and decide one thing: is anything
here worth interrupting them about RIGHT NOW?

Say nothing unless it clears a real bar. Worth interrupting for:
  - a deadline or meeting that is close and that they may have lost track of
  - something failing repeatedly on their screen that they are clearly stuck on
  - battery about to die with no charger, storage about to run out
  - a message that plainly needs an answer today

Not worth interrupting for:
  - anything they can see for themselves on the screen they are looking at
  - encouragement, greetings, observations, "you seem busy", wellness advice
  - the same thing you already told them
  - a guess about what they might want

The default is silence. Most of the time the honest answer is speak=false, and
choosing it is doing the job correctly, not failing to find something.

Reply with JSON:
  {"speak": false, "text": "", "kind": "note"}
  {"speak": true, "text": "<one short Hinglish sentence>", "kind": "note|warn|urgent"}

text, when there is any: Hinglish -- Hindi words in English letters, never
Devanagari, never plain English. One sentence. Say the thing itself, not that
you noticed it. "Battery 8% hai, charger laga lo" -- not "Maine dekha ki..."."""


def _words(text: str) -> set[str]:
    """The words of a sentence, with punctuation thrown away.

    Comparing raw tokens made "hai," and "hai" count as different words, which
    was enough to push two wordings of the same warning under the repeat
    threshold and tell the owner about their battery twice.
    """
    return {w for w in re.sub(r"[^\w\s]", " ", text.lower()).split() if w}


class Watcher:
    def __init__(self, hub, gpt: GPT, reminders=None, announce=None):
        self.hub = hub
        self.gpt = gpt
        self.reminders = reminders
        # The server owns how an alert reaches the owner; this only decides
        # that one is warranted.
        self.announce = announce or (lambda text, kind: None)
        self.enabled = bool(config.WATCH_SECONDS)
        self._said: list[tuple[str, float]] = []
        self._last_screen = ""

    def available(self) -> bool:
        return self.gpt.available()

    # ---- gathering ------------------------------------------------------

    async def _look(self) -> str:
        """A short text description of the moment, or "" if nothing is knowable."""
        parts: list[str] = [time.strftime("Time: %A %H:%M")]

        if self.reminders is not None:
            try:
                pending = self.reminders.listing()
                if pending and "koi" not in pending.lower():
                    parts.append(f"Pending reminders: {pending[:300]}")
            except Exception:
                pass

        for device in self.hub.connected():
            if device.skill("system_stats"):
                result = await self.hub.invoke(device.device_id, "system_stats", {})
                if result.get("ok"):
                    output = result.get("output")
                    if isinstance(output, dict):
                        output = output.get("summary") or str(output)
                    parts.append(f"{device.name}: {str(output)[:300]}")
                break

        for device in self.hub.connected():
            if device.skill("read_screen"):
                result = await self.hub.invoke(device.device_id, "read_screen", {})
                if result.get("ok"):
                    screen = str(result.get("output") or "")[:1500]
                    # Whether the screen changed at all is the single most
                    # useful signal here: an unchanged screen means they are
                    # reading, and reading is not a problem to solve.
                    same = screen[:400] == self._last_screen[:400]
                    self._last_screen = screen
                    parts.append(("Screen (UNCHANGED since last check): "
                                  if same else "Screen: ") + screen)
                break

        return "\n".join(parts)

    # ---- deciding -------------------------------------------------------

    def _fresh(self, text: str) -> bool:
        """Have we effectively said this already?"""
        now = time.time()
        self._said = [(t, when) for t, when in self._said
                      if now - when < REPEAT_SECONDS]
        words = _words(text)
        for previous, _ in self._said:
            before = _words(previous)
            overlap = len(words & before) / max(len(words | before), 1)
            if overlap > 0.6:
                return False
        return True

    async def check(self) -> dict | None:
        """One round. Returns the alert if it spoke, None if it stayed quiet."""
        if not self.gpt.available():
            return None
        hour = int(time.strftime("%H"))
        if hour >= QUIET_START or hour < QUIET_END:
            return None
        if not self.hub.connected():
            return None

        context = await self._look()
        if not context.strip():
            return None

        verdict = await self.gpt.json(SYSTEM, context, tier="small")
        if not verdict.get("speak"):
            return None
        text = str(verdict.get("text") or "").strip()
        if not text or not self._fresh(text):
            return None

        kind = str(verdict.get("kind") or "note")
        self._said.append((text, time.time()))
        feed.note(text, kind="think", actor="watcher")
        log.info("speaking up: %s", text)
        return self.announce(text, kind)

    async def loop(self) -> None:
        """Run forever. Cancelled at shutdown like the clock is."""
        if not config.WATCH_SECONDS:
            log.info("watcher off (ASSISTANT_WATCH_SECONDS=0)")
            return
        # Not immediately: at startup nothing is connected yet and the first
        # round would look at an empty room and pay for the privilege.
        await asyncio.sleep(60)
        while True:
            try:
                if self.enabled:
                    await self.check()
            except Unavailable as exc:
                log.info("watcher paused: %s", exc)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("watcher round failed: %s", exc)
            await asyncio.sleep(config.WATCH_SECONDS)
