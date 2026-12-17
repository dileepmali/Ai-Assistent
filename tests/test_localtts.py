"""Local neural voice: text prep + voice picking + mocked synthesis.

The real Kokoro engine is optional (voice-setup), so these tests mock it:
what must never break is normalisation (numbers spoken properly in
Hindi), chunking, voice choice, caching, and clean fallback (None, not
an exception) when the engine is absent.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server import localtts

failed = 0


def ok(cond, label):
    global failed
    if not cond:
        failed += 1
        print("FAIL", label)


# Hindi numbers spoken as words
ok(localtts.hindi_number(0) == "शून्य", "zero")
ok(localtts.hindi_number(85) == "पचासी", "85")
ok(localtts.hindi_number(100) == "एक सौ", "100")
ok(localtts.hindi_number(2026) == "दो हज़ार छब्बीस", "2026")
ok("पचासी प्रतिशत" in localtts.normalise("बैटरी 85% है"), "percent hindi")
ok("पचासी प्रतिशत" in localtts.normalise("बैटरी ८५% है"), "devanagari digits")
ok("बारह" in localtts.normalise("downloads में 12 files हैं"), "count hindi")
ok("85 percent" in localtts.normalise("Battery 85% hai"), "percent hinglish")
ok("और" in localtts.normalise("राम & श्याम"), "ampersand hindi")

# Voice picking
ok(localtts.pick_voice("बैटरी कितनी है") == ("hf_alpha", "hi"), "hindi voice")
ok(localtts.pick_voice("Battery kitni hai")[1] == "en-us", "english voice")
ok(localtts.pick_voice("बैटरी", "hm_omega") == ("hm_omega", "hi"),
   "owner pick wins")
ok(localtts.pick_voice("बैटरी", "bogus")[0] == "hf_alpha", "bogus pick ignored")

# Chunking keeps sentences, caps length
parts = localtts.chunks("पहला वाक्य। दूसरा वाक्य! " + "शब्द " * 80)
ok(len(parts) >= 3 and all(len(p) <= 230 for p in parts), "chunks capped")

# Not installed -> clean None (UI falls back, never silence/crash)
real_installed = localtts.installed
localtts.installed = lambda: False
ok(localtts.synthesize("बैटरी कितनी है") is None, "absent -> None")
localtts.installed = real_installed

# Mocked engine: wav out, cache hit, chunk pauses
calls = []


class FakeEngine:
    def create(self, text, voice, speed, lang):
        calls.append((text, voice, lang))
        import numpy as np
        return np.zeros(2400, dtype="float32"), 24000


localtts.installed = lambda: True
localtts._engine = FakeEngine()
localtts._cache.clear()
audio = localtts.synthesize("बैटरी 85% है। सब ठीक है।")
ok(audio is not None and audio[:4] == b"RIFF", "wav produced")
ok(len(calls) == 2 and calls[0][1] == "hf_alpha" and calls[0][2] == "hi",
   "hindi chunks to hindi voice")
ok("पचासी प्रतिशत" in calls[0][0], "normalised before engine")
again = localtts.synthesize("बैटरी 85% है। सब ठीक है।")
ok(again == audio and len(calls) == 2, "cache hit, no re-synth")
localtts._engine = None
localtts.installed = real_installed

print(failed and f"{failed} failed" or "localtts: all pass")
sys.exit(1 if failed else 0)
