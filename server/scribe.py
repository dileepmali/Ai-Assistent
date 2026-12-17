"""Taking notes in a meeting.

Whisper is already on this machine and already transcribes a spoken command;
a meeting is the same job left running for forty minutes. The audio still
never leaves the Mac -- only the finished transcript is sent anywhere, and
only when the owner stops the recording and asks for notes.

The browser sends audio in chunks as it records rather than one file at the
end, for two reasons: a forty-minute file transcribed from cold is four
minutes of silence at the end of a meeting, and a tab that crashes halfway
through should not take the whole hour with it. Each chunk is transcribed as
it lands, so the transcript is always current within a chunk.

What comes back is not a summary of the words. It is the three things anybody
actually wants off a meeting: what was decided, what someone now has to do,
and what is still open.
"""

import asyncio
import logging
import time
from pathlib import Path

from . import config, feed
from .gpt import GPT, Unavailable

log = logging.getLogger("scribe")

MEETINGS_DIR = config.DATA_DIR / "meetings"

NOTES = """You are writing up a meeting from its transcript.

The transcript came from speech recognition on a room microphone. It has no
speaker labels, it mishears names, and it will contain stretches of nothing.
Read past all of that -- do not comment on the audio quality, and do not
apologise for the transcript.

Write exactly these sections, and leave one out entirely if it is genuinely
empty rather than padding it:

FAISLE
  What was actually decided. One line each. Only things that were settled, not
  things that were discussed.

KISKO KYA KARNA HAI
  Every action someone committed to, as "<who> — <what> — <by when>". Write
  "kisi ne naam nahi liya" for the who when the transcript does not say, and
  leave out the by-when when nobody gave one. Never assign a task to a person
  the transcript did not name.

KHULE SAWAAL
  What was raised and left unresolved.

Then one closing line: the single most important thing to come out of this.

Rules:
- Everything you write must be traceable to something in the transcript. If it
  is not in there, it does not go in the notes. An invented action item is
  worse than a short list.
- Hinglish -- Hindi words in English letters, mixed with English. Never
  Devanagari, never plain English. Plain lines, no markdown, no asterisks.
- Short. Someone is reading this on a phone right after the call ended."""


class Scribe:
    def __init__(self, ears, gpt: GPT, reminders=None):
        self.ears = ears
        self.gpt = gpt
        self.reminders = reminders
        self.title = ""
        self.started = 0.0
        self.chunks: list[str] = []
        self.running = False
        # Chunks arrive faster than Whisper drains them on a busy Mac. A lock
        # keeps them in order -- an out-of-order transcript reads as nonsense
        # and no summariser can put it back together.
        self._lock = asyncio.Lock()

    def available(self) -> bool:
        return True        # recording and transcribing need no key at all

    def status(self) -> dict:
        return {"running": self.running, "title": self.title,
                "seconds": round(time.time() - self.started) if self.running else 0,
                "words": sum(len(c.split()) for c in self.chunks)}

    def start(self, title: str = "") -> str:
        if self.running:
            return f"'{self.title}' pehle se chal rahi hai. Pehle rok do."
        self.title = title.strip() or time.strftime("Meeting %d %b %H:%M")
        self.started = time.time()
        self.chunks = []
        self.running = True
        feed.note(f"Meeting note le raha hoon: {self.title}", kind="act", actor="scribe")
        return f"Sun raha hoon. '{self.title}' ke notes le raha hoon -- bolte raho."

    async def feed_audio(self, blob: bytes, filename: str = "chunk.webm") -> str:
        """Transcribe one chunk and keep it. Returns what it heard."""
        if not self.running:
            return ""
        async with self._lock:
            heard = await self.ears.transcribe(blob, filename)
        heard = (heard or "").strip()
        if heard:
            self.chunks.append(heard)
            log.info("chunk: %s", heard[:90])
        return heard

    def transcript(self) -> str:
        return " ".join(self.chunks).strip()

    async def stop(self, *, write_notes: bool = True) -> str:
        """End the recording and hand back the notes."""
        if not self.running:
            return "Koi meeting chal hi nahi rahi thi."
        self.running = False
        minutes = round((time.time() - self.started) / 60)
        body = self.transcript()
        feed.note(f"Meeting khatam ({minutes} min)", kind="done", actor="scribe")

        if not body:
            return f"'{self.title}' band kar di, par kuch sunai nahi diya."

        path = self._save(body)
        if not write_notes or not self.gpt.available():
            # The transcript alone is still worth having. This is the no-key
            # case, and saying so beats handing back nothing.
            tail = ("" if write_notes else
                    "\n\nNotes banane ke liye 'notes banao' bolo.")
            missing = ("Notes banane ke liye OpenAI key chahiye."
                       if write_notes else "")
            return (f"'{self.title}' ({minutes} min) ka transcript save ho gaya:\n"
                    f"{path}\n\n{missing}{tail}")

        notes = await self.gpt.say([
            {"role": "system", "content": NOTES},
            {"role": "user", "content":
                f"Meeting: {self.title} ({minutes} minute)\n\nTranscript:\n{body[:60000]}"},
        ], tier="fast", max_tokens=1100)  # notes = writing: fast tier, half price
        self._save(body, notes)
        return f"{self.title} ({minutes} min)\n\n{notes}\n\nPoora transcript: {path}"

    def _save(self, body: str, notes: str = "") -> Path:
        MEETINGS_DIR.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%d-%H%M", time.localtime(self.started))
        safe = "".join(c if c.isalnum() or c in " -_" else "" for c in self.title)[:50]
        path = MEETINGS_DIR / f"{stamp}-{safe.strip().replace(' ', '-') or 'meeting'}.md"
        parts = [f"# {self.title}", f"_{time.ctime(self.started)}_", ""]
        if notes:
            parts += ["## Notes", notes, ""]
        parts += ["## Transcript", body]
        path.write_text("\n".join(parts))
        return path

    async def summarise_text(self, body: str, title: str = "") -> str:
        """Notes from a transcript that was recorded somewhere else."""
        if not self.gpt.available():
            raise Unavailable("Notes banane ke liye OpenAI key chahiye.")
        return await self.gpt.say([
            {"role": "system", "content": NOTES},
            {"role": "user", "content": f"Meeting: {title or 'meeting'}\n\n"
                                        f"Transcript:\n{body[:60000]}"},
        ], tier="fast", max_tokens=1100)  # notes = writing: fast tier, half price
