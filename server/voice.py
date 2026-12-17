"""Speech to text, locally.

Whisper runs on the Mac like everything else here -- no audio ever leaves the
machine. The model is loaded lazily on the first recording rather than at
startup, so a text-only session never pays for it.

Text to speech deliberately lives in the browser instead (the Web Speech API),
because the phone and the Mac both already have voices installed and neither
needs a download or a round trip to say a sentence back.
"""

import asyncio
import logging
import re
import os
import tempfile
from pathlib import Path

log = logging.getLogger("voice")

# "small" is fine on clean audio and falls apart on a real room. Measured on
# the same four Hinglish sentences: small got "YouTube pe song play karo"
# right when spoken into a quiet microphone and returned "YouTube pe swam
# kule karo" from across a room. "medium" holds up, at 3.3s a clip against
# small's 1.7s. "large-v3-turbo" was tried and rejected -- 9.8s a clip, and it
# answers in Devanagari.
MODEL_SIZE = os.getenv("ASSISTANT_WHISPER", "medium")


class Ears:
    def __init__(self, size: str = MODEL_SIZE):
        self.size = size
        self._model = None
        self._lock = asyncio.Lock()

    def _load(self):
        from faster_whisper import WhisperModel
        log.info("loading whisper '%s' (first time downloads it)", self.size)
        # int8 on CPU is the right trade on Apple Silicon: a few hundred ms of
        # accuracy-neutral speedup, and no GPU setup to go wrong.
        model = WhisperModel(self.size, device="cpu", compute_type="int8")
        log.info("whisper ready")
        return model

    async def ready(self) -> bool:
        return self._model is not None

    async def warm(self) -> None:
        """Load the model before anybody speaks.

        It used to load on the first recording, on the reasoning that a
        text-only session should not pay for it. There is no text-only session
        any more -- the screen is voice-operated -- so that trade now just
        means the owner's first sentence waits twenty seconds for a download
        to page in while they wonder whether the microphone works.
        """
        async with self._lock:
            if self._model is None:
                self._model = await asyncio.to_thread(self._load)

    async def transcribe(self, audio: bytes, filename: str = "clip.webm") -> str:
        """Turn a recording from the browser into text."""
        if not audio:
            return ""

        async with self._lock:
            if self._model is None:
                self._model = await asyncio.to_thread(self._load)

        suffix = Path(filename).suffix or ".webm"
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
            tmp.write(audio)
            path = tmp.name
        try:
            return await asyncio.to_thread(self._run, path)
        finally:
            os.unlink(path)

    # Whisper decides what language it is hearing from the first few seconds,
    # and a short Hinglish command gives it almost nothing to go on -- it
    # guesses English and transliterates the Hindi into nonsense ("kitni hai"
    # becomes "kidney high"). Priming it with sentences in exactly the register
    # and vocabulary it is about to hear fixes both the language guess and the
    # command words themselves.
    PRIMER = (
        "YouTube pe song play karo. Gaana chalao. Video play karo. "
        "Chrome kholo. WhatsApp kholo. Kaun se apps khule hain. "
        "Volume tees kar do. Mute kar do. Battery kitni hai. "
        "Downloads mein kya hai. Ye file delete kar do. File dhoondo. "
        "Screen lock kar do. Screenshot lo. Screen pe kya likha hai. "
        "YouTube pe search karo. Google pe search karo. Ye link kholo. "
        "Aaj ka mausam kaisa hai. Duniya ka sabse ameer aadmi kaun hai. "
        "Mera naam kya hai. Ye yaad rakho. Das minute baad yaad dilana. "
        "Mummy ko call karo. Papa ko message bhejo. Naye message padho."
    )

    # Everything downstream of here reads Hinglish in Latin letters: the
    # planner's prompt, the wake word, the answers, the memory. So that is
    # what the recogniser is told to produce.
    #
    # It used to be left free to pick a language, on the reasoning that the
    # owner mixes Hindi and English and pinning either would mangle the other.
    # In practice it picked Urdu one time in six -- Hindi and Urdu sound all
    # but identical -- and wrote the whole sentence in Arabic script, at 81%
    # confidence. "YouTube open karo" came out as gibberish, was routed to
    # whichever skill it happened to resemble, and the owner was told the
    # screen permission was missing. Korean, Russian and Telugu turned up too.
    #
    # Pinned to English it transliterates Hindi into Latin instead, which is
    # exactly the form the rest of this system already speaks.
    LANGUAGE = "en"

    # And a backstop, because a pinned language is a hint rather than a
    # guarantee: a sentence that arrives in another script did not come from
    # the owner asking for something.
    _NON_LATIN = re.compile(r"[\u0600-\u06FF\u0900-\u097F\u0400-\u04FF"
                            r"\u4E00-\u9FFF\u3040-\u30FF\uAC00-\uD7AF]")

    # Whisper handed a couple of seconds of room noise does not return
    # nothing -- it returns "ko ko ko ko ko ko ko" with a straight face. That
    # was harmless while a wake word gated every command; now that hands-free
    # acts on whatever it hears, it is an invented instruction waiting to
    # happen. The signal is the model's own no-speech estimate rather than the
    # language probability: with the language pinned, that probability comes
    # back as 1.0 every single time and says nothing at all.
    MAX_NO_SPEECH = 0.60

    @staticmethod
    def _is_noise(text: str) -> bool:
        """Did the recogniser hallucinate its way through silence?"""
        words = [w for w in re.split(r"\s+", text.lower().strip()) if w]
        if not words:
            return True
        # A real sentence does not repeat one short word most of the way
        # through. "ko ko ko ko ko" is not a sentence; "haan haan" is.
        if len(words) >= 5:
            most = max(words.count(w) for w in set(words))
            if most / len(words) > 0.6:
                return True
        # A lone letter is a click or a breath. "ok", "na", "haan" are not --
        # they are how the owner answers a confirmation, and dropping those
        # would leave a staged delete hanging with no way to say yes out loud.
        return len(words) == 1 and len(words[0]) <= 1

    def _run(self, path: str) -> str:
        segments, info = self._model.transcribe(
            path,
            language=self.LANGUAGE,
            beam_size=5,
            vad_filter=True,          # drop the silence around a push-to-talk clip
            initial_prompt=self.PRIMER,
            temperature=0.0,          # no creative re-interpretation of commands
            # Each clip is a fresh instruction. Carrying the last one forward
            # is how a mis-heard sentence propagates into the next three.
            condition_on_previous_text=False,
            # Without padding the detector trims the first consonant off, and
            # "play karo" arrives as "ay karo".
            vad_parameters={"min_silence_duration_ms": 1400, "speech_pad_ms": 500},
        )
        pieces = list(segments)
        text = " ".join(segment.text.strip() for segment in pieces).strip()
        # Duration-weighted, not max: a slow speaker's clip has quiet
        # segments between words, and one high no-speech segment used to
        # drop the whole sentence even when the words were clear.
        total = sum(max(getattr(s, "end", 0) - getattr(s, "start", 0), 0.01)
                    for s in pieces)
        quiet = (sum(getattr(s, "no_speech_prob", 0.0) *
                     max(getattr(s, "end", 0) - getattr(s, "start", 0), 0.01)
                     for s in pieces) / total) if pieces and total else 1.0
        log.info("heard (%s, silence %.0f%%): %r", info.language, quiet * 100, text)

        if not text:
            return ""
        if quiet > self.MAX_NO_SPEECH:
            log.info("  dropped: the model thinks that was silence")
            return ""
        if self._is_noise(text):
            log.info("  dropped: that is noise, not a sentence")
            return ""
        if self._NON_LATIN.search(text):
            log.info("  dropped: that came back in another script")
            return ""
        return text
