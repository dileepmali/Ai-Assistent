"""Local neural voice (Kokoro-82M via kokoro-onnx) -- clear Hindi, offline.

Browser speechSynthesis Hindi sounds robotic; cloud TTS costs money and
needs internet. Kokoro is Apache-2.0, ~116 MB on disk (quantised model +
voices), runs on CPU/Apple Silicon, and has real Hindi voices. It is an
OPTIONAL install: `./run.sh voice-setup` puts the package in the venv and
the model in data/voices/. Without it everything behaves as before --
/speak falls through to cloud (if configured) and the UI to the browser
voice. Nothing here is imported at server start beyond this module, and
the heavy engine loads lazily on first use.
"""

from __future__ import annotations

import hashlib
import io
import re
import threading
import wave
from pathlib import Path

from . import config

MODEL_NAME = "kokoro-v1.0.int8.onnx"
VOICES_NAME = "voices-v1.0.bin"
MODEL_URL = ("https://github.com/thewh1teagle/kokoro-onnx/releases/"
             "download/model-files-v1.0/" + MODEL_NAME)
VOICES_URL = ("https://github.com/thewh1teagle/kokoro-onnx/releases/"
              "download/model-files-v1.0/" + VOICES_NAME)

# Kokoro voice ids. Hindi female first -- clearest in testing; English
# voice for Latin-script replies so Hinglish is read as written.
HINDI_VOICES = ["hf_alpha", "hf_beta", "hm_omega", "hm_psi"]
ENGLISH_VOICE = "af_heart"
VOICE_LABELS = {
    "hf_alpha": "AURA Hindi (female)",
    "hf_beta": "AURA Hindi 2 (female)",
    "hm_omega": "AURA Hindi (male)",
    "hm_psi": "AURA Hindi 2 (male)",
    "af_heart": "AURA English (female)",
}

_lock = threading.Lock()
_engine = None
_engine_failed = False
_cache: dict[str, bytes] = {}
_CACHE_MAX = 64


def voice_dir() -> Path:
    return config.DATA_DIR / "voices"


def installed() -> bool:
    """Model files present AND package importable. Cheap: no engine load."""
    d = voice_dir()
    if not ((d / MODEL_NAME).exists() and (d / VOICES_NAME).exists()):
        return False
    try:
        import kokoro_onnx  # noqa: F401
    except Exception:
        return False
    return True


def _load():
    global _engine, _engine_failed
    if _engine is not None or _engine_failed:
        return _engine
    with _lock:
        if _engine is not None or _engine_failed:
            return _engine
        try:
            from kokoro_onnx import Kokoro
            d = voice_dir()
            _engine = Kokoro(str(d / MODEL_NAME), str(d / VOICES_NAME))
        except Exception:
            _engine_failed = True
    return _engine


# ------------------------------------------------------------ text prep
# Written for the eye, spoken for the ear: numbers, percent, dates and
# symbols become words, in Hindi when the text is Hindi.

_HI_ONES = ["शून्य", "एक", "दो", "तीन", "चार", "पाँच", "छह", "सात", "आठ",
            "नौ", "दस", "ग्यारह", "बारह", "तेरह", "चौदह", "पंद्रह", "सोलह",
            "सत्रह", "अठारह", "उन्नीस", "बीस", "इक्कीस", "बाईस", "तेईस",
            "चौबीस", "पच्चीस", "छब्बीस", "सत्ताईस", "अट्ठाईस", "उनतीस",
            "तीस", "इकतीस", "बत्तीस", "तैंतीस", "चौंतीस", "पैंतीस", "छत्तीस",
            "सैंतीस", "अड़तीस", "उनतालीस", "चालीस", "इकतालीस", "बयालीस",
            "तैंतालीस", "चवालीस", "पैंतालीस", "छियालीस", "सैंतालीस",
            "अड़तालीस", "उनचास", "पचास", "इक्यावन", "बावन", "तिरपन", "चौवन",
            "पचपन", "छप्पन", "सत्तावन", "अट्ठावन", "उनसठ", "साठ", "इकसठ",
            "बासठ", "तिरसठ", "चौंसठ", "पैंसठ", "छियासठ", "सड़सठ", "अड़सठ",
            "उनहत्तर", "सत्तर", "इकहत्तर", "बहत्तर", "तिहत्तर", "चौहत्तर",
            "पचहत्तर", "छिहत्तर", "सतहत्तर", "अठहत्तर", "उनासी", "अस्सी",
            "इक्यासी", "बयासी", "तिरासी", "चौरासी", "पचासी", "छियासी",
            "सत्तासी", "अट्ठासी", "नवासी", "नब्बे", "इक्यानवे", "बानवे",
            "तिरानवे", "चौरानवे", "पचानवे", "छियानवे", "सत्तानवे",
            "अट्ठानवे", "निन्यानवे"]


def hindi_number(n: int) -> str:
    if n < 0:
        return "माइनस " + hindi_number(-n)
    if n < 100:
        return _HI_ONES[n]
    if n < 1000:
        head = _HI_ONES[n // 100] + " सौ"
        return head + (" " + _HI_ONES[n % 100] if n % 100 else "")
    if n < 100000:
        head = hindi_number(n // 1000) + " हज़ार"
        return head + (" " + hindi_number(n % 1000) if n % 1000 else "")
    return str(n)


def is_hindi(text: str) -> bool:
    return bool(re.search(r"[\u0900-\u097F]", text))


def normalise(text: str) -> str:
    """Make text speakable clearly, Hindi-aware."""
    hindi = is_hindi(text)
    t = text.strip()
    # Devanagari digits -> ASCII so number handling is one path.
    t = t.translate(str.maketrans("०१२३४५६७८९", "0123456789"))
    if hindi:
        t = re.sub(r"(\d+(?:\.\d+)?)\s*%",
                   lambda m: _num_words(m.group(1)) + " प्रतिशत", t)
        t = re.sub(r"₹\s*(\d[\d,]*)",
                   lambda m: hindi_number(int(m.group(1).replace(",", "")))
                   + " रुपये", t)
        t = re.sub(r"\b\d{1,6}\b",
                   lambda m: hindi_number(int(m.group(0))), t)
        t = t.replace("&", " और ").replace("@", " एट ")
    else:
        t = re.sub(r"(\d+(?:\.\d+)?)\s*%", r"\1 percent", t)
        t = t.replace("&", " and ")
    t = re.sub(r"[*_`#>\[\]]", "", t)
    t = re.sub(r"\s+", " ", t)
    t = re.sub(r"\s+([,.!?।])", r"\1", t)
    return t.strip()


def _num_words(s: str) -> str:
    if "." in s:
        whole, frac = s.split(".", 1)
        return (hindi_number(int(whole or 0)) + " दशमलव "
                + " ".join(_HI_ONES[int(d)] for d in frac if d.isdigit()))
    return hindi_number(int(s))


def chunks(text: str, limit: int = 220) -> list[str]:
    """Sentence chunks -- Kokoro is happiest (and fastest to first audio)
    on short pieces; long replies are synthesised piece by piece."""
    parts = re.split(r"(?<=[.!?।])\s+", text)
    out: list[str] = []
    for part in parts:
        part = part.strip()
        while len(part) > limit:
            cut = part.rfind(" ", 0, limit)
            if cut < 40:
                cut = limit
            out.append(part[:cut].strip())
            part = part[cut:].strip()
        if part:
            out.append(part)
    return out or [text]


def pick_voice(text: str, requested: str = "") -> tuple[str, str]:
    """(voice_id, lang) for this text. Owner's pick wins when valid."""
    if requested in VOICE_LABELS:
        return requested, ("hi" if requested.startswith("h") else "en-us")
    if is_hindi(text):
        return config.LOCAL_TTS_VOICE, "hi"
    return ENGLISH_VOICE, "en-us"


def _wav_bytes(samples, sample_rate: int) -> bytes:
    import numpy as np
    pcm = (np.clip(samples, -1.0, 1.0) * 32767).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(pcm.tobytes())
    return buf.getvalue()


def synthesize(text: str, voice: str = "") -> bytes | None:
    """WAV bytes, or None when local voice is unavailable/fails -- the
    caller then falls through to cloud/browser, never silence."""
    if not installed():
        return None
    spoken = normalise(text)[:1200]
    if not spoken:
        return None
    voice_id, lang = pick_voice(spoken, voice)
    key = hashlib.sha256(f"{voice_id}|{spoken}".encode()).hexdigest()
    if key in _cache:
        return _cache[key]
    engine = _load()
    if engine is None:
        return None
    try:
        import numpy as np
        pieces, sample_rate = [], 24000
        pause = None
        for chunk in chunks(spoken):
            samples, sample_rate = engine.create(
                chunk, voice=voice_id, speed=1.0, lang=lang)
            if pause is None:
                pause = np.zeros(int(sample_rate * 0.18), dtype=samples.dtype)
            if pieces:
                pieces.append(pause)
            pieces.append(samples)
        audio = _wav_bytes(np.concatenate(pieces), sample_rate)
    except Exception:
        return None
    if len(_cache) >= _CACHE_MAX:
        _cache.pop(next(iter(_cache)))
    _cache[key] = audio
    return audio


def status() -> dict:
    return {
        "installed": installed(),
        "voices": [{"id": v, "label": VOICE_LABELS[v]}
                   for v in HINDI_VOICES + [ENGLISH_VOICE]],
        "default_voice": config.LOCAL_TTS_VOICE,
    }


# ---------------------------------------------------------------- setup

def setup() -> int:
    """`./run.sh voice-setup`: download model+voices into data/voices/.
    The package install happens in run.sh (pip into the venv); this half
    only fetches files, idempotently, with progress."""
    import urllib.request
    d = voice_dir()
    d.mkdir(parents=True, exist_ok=True)
    for name, url in ((MODEL_NAME, MODEL_URL), (VOICES_NAME, VOICES_URL)):
        dest = d / name
        if dest.exists() and dest.stat().st_size > 1_000_000:
            print(f"  {name}: pehle se hai ({dest.stat().st_size // 1048576} MB)")
            continue
        print(f"  {name} download ho raha hai…")
        tmp = dest.with_suffix(dest.suffix + ".part")
        urllib.request.urlretrieve(url, tmp)
        tmp.replace(dest)
        print(f"  {name}: ho gaya ({dest.stat().st_size // 1048576} MB)")
    if installed():
        print("Local awaaz taiyaar hai. Server restart karo -- jawab ab "
              "saaf Hindi awaaz me aayega, bina internet, bina kharcha.")
        return 0
    print("Model aa gaya par kokoro-onnx package nahi mila -- "
          "./run.sh voice-setup dobara chalao.")
    return 1


if __name__ == "__main__":
    raise SystemExit(setup())
