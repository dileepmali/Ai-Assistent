"""Everything that needs an OpenAI key, assembled in one place.

The point of gathering them here rather than wiring each one into the server
separately is that the whole set can then be absent together. `Cloud.available()`
is false when there is no key, the eight skills that depend on it never reach
the planner's catalog, the watcher never wakes up, and the assistant is exactly
what it was before any of this existed -- a local, free, offline thing that
controls the owner's devices.

That is not a fallback bolted on afterwards. It is the property that made it
reasonable to add a paid dependency to this project at all.
"""

import logging

from . import config
from .autopilot import Autopilot
from .computer import Computer
from .forge import Forge
from .gpt import GPT
from .lifesearch import LifeSearch
from .office import Office
from .scribe import Scribe
from .watcher import Watcher

log = logging.getLogger("cloud")


class Cloud:
    def __init__(self, hub, ears, facts=None, reminders=None, announce=None):
        self.gpt = GPT()
        self.autopilot = Autopilot(hub, self.gpt, facts)
        self.computer = Computer(hub, self.gpt)
        self.office = Office(hub, self.gpt, facts)
        self.lifesearch = LifeSearch(self.gpt)
        self.forge = Forge(hub, self.gpt)
        self.scribe = Scribe(ears, self.gpt, reminders)
        self.watcher = Watcher(hub, self.gpt, reminders, announce)

    def available(self) -> bool:
        return self.gpt.available()

    def banner(self) -> str:
        """One line for the startup log, so the state is never a mystery."""
        if not self.available():
            return ("OpenAI key nahi mili -- mission, screen control, office, "
                    "life search, skill forge aur meeting notes band hain "
                    "(baaki sab chalega)")
        banner = (f"OpenAI on: smart={self.gpt.model_for('smart')} "
                  f"fast={self.gpt.model_for('fast')} "
                  f"small={self.gpt.model_for('small')}, "
                  f"life index {self.lifesearch.size()} chunks. "
                  f"{self.gpt.usage_summary()}")
        if config.TTS_MODEL == "tts-1":
            # A configured model with a shutdown date should say so at
            # startup, not fail one morning without explanation.
            banner += (" Chetaavni: ASSISTANT_TTS=tts-1 2027-01-06 ko "
                       "band ho jayega -- browser ki muft awaaz default "
                       "hai, README mein migration note hai.")
        return banner

    async def close(self) -> None:
        await self.gpt.close()
