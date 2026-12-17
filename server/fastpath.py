"""Deterministic routing for unambiguous commands -- no LLM round-trip.

Every spoken sentence used to cost two Ollama calls (kind check + plan)
before anything happened. On a cold model (first request after boot, or
after keep_alive expiry) that is tens of seconds for "battery kitni hai",
and the owner reasonably concludes the assistant is broken.

A handful of commands are unambiguous in Hinglish AND Devanagari, name
exactly one skill, and take no free-form argument worth guessing. Those
are matched here, in microseconds. Anything even slightly ambiguous --
two intents, a complaint, a named file, a question about the world --
falls through to the brain exactly as before.
"""

import datetime
import re

# Devanagari -> Hinglish for the words routing depends on. Speech
# recognition with hi-IN returns Devanagari; typed input is Hinglish.
# Normalising both to one spelling means one set of patterns.
_DEVA = {
    "बैटरी": "battery", "बेटरी": "battery", "चार्ज": "charge",
    "कितनी": "kitni", "कितना": "kitna", "कितने": "kitne",
    "है": "hai", "हैं": "hain", "बताओ": "batao", "बता": "bata",
    "दिखाओ": "dikhao", "खोलो": "kholo", "खोल": "khol",
    "बंद": "band", "करो": "karo", "कर": "kar", "दो": "do",
    "आवाज़": "awaaz", "आवाज": "awaaz", "वॉल्यूम": "volume",
    "कम": "kam", "ज़्यादा": "zyada", "ज्यादा": "zyada", "तेज़": "tez",
    "धीरे": "dhire", "समय": "samay", "वक्त": "waqt", "बजे": "baje",
    "तारीख": "tareekh", "तारीख़": "tareekh", "आज": "aaj", "कल": "kal",
    "दिन": "din", "डाउनलोड": "download", "डाउनलोड्स": "downloads",
    "फ़ाइल": "file", "फाइल": "file", "गाना": "gaana", "गाने": "gaane",
    "चलाओ": "chalao", "रोको": "roko", "स्क्रीन": "screen",
    "लॉक": "lock", "क्या": "kya", "कौन": "kaun", "कौनसा": "kaunsa",
    "मुझे": "mujhe", "मुझ": "mujh", "सुना": "suna", "सुनो": "suno",
    "ये": "ye", "यह": "yeh", "की": "ki", "का": "ka", "में": "mein",
    "पर": "par", "पे": "pe", "और": "aur", "फिर": "phir",
    "ऐप": "app", "चालू": "chalu", "बज": "baj", "रहा": "raha",
    "रही": "rahi", "क्लिपबोर्ड": "clipboard", "कॉपी": "copy",
    "सिस्टम": "system", "जानकारी": "jankari",
}

_FILLER = re.compile(
    r"\b(please|plz|zara|jara|bhai|yaar|arre|are|suno|suna|dekho|"
    r"mujhe|mujhko|ye|yeh|wo|woh|to|toh|na|hi|bhi|ek|mera|meri|"
    r"mere|tum|aap|tu|kya|hai|hain|tha|thi)\b")


def normalise(text: str) -> str:
    words = []
    for word in re.findall(r"[^\s,.!?।]+", text.lower()):
        words.append(_DEVA.get(word, word))
    return " ".join(words)


def _clean(text: str) -> str:
    """Normalised, filler stripped -- what patterns match against."""
    return re.sub(r"\s+", " ", _FILLER.sub(" ", normalise(text))).strip()


# A complaint names a reading but wants no action ("battery baar baar
# gir jaati hai"). Those go to the brain, which answers instead of acting.
_COMPLAINT = re.compile(
    r"\b(baar baar|kyu|kyun|kyon|problem|dikkat|kharab|nahi chal|"
    r"kaam nahi|gir ja|khatam ho ja|jaldi khatam)\b")

# Two intents in one breath belong to the planner's splitter.
_MULTI = re.compile(r"\b(aur|phir|uske baad|and then)\b.*\b"
                    r"(kholo|karo|chalao|batao|dikhao|band|bhejo|lagao)\b")


def _owners(catalog: list[dict], skill: str) -> list[dict]:
    return [e for e in catalog if e["name"] == skill]


def _device_for(catalog: list[dict], skill: str, text: str):
    """The one device that should run `skill`, or None if ambiguous."""
    owners = _owners(catalog, skill)
    if not owners:
        return None
    if len(owners) == 1:
        return owners[0]["device_id"]
    # Several devices offer it: only a named device breaks the tie.
    for entry in owners:
        name = entry.get("device_name", "").lower()
        if name and name in text:
            return entry["device_id"]
    if re.search(r"\b(mac|macbook|laptop|computer)\b", text):
        for entry in owners:
            if re.search(r"mac|laptop", entry.get("device_name", ""), re.I):
                return entry["device_id"]
    if re.search(r"\b(phone|mobile|iphone|android)\b", text):
        for entry in owners:
            if re.search(r"phone|iphone|android|mobile",
                         entry.get("device_name", ""), re.I):
                return entry["device_id"]
    return None


def _plan(catalog, skill, text, args=None):
    device = _device_for(catalog, skill, text)
    if device is None:
        return None
    return {"skill": skill, "device_id": device, "args": args or {},
            "reply": "", "failed": False, "fast": True}


_KNOWN_APPS = {
    "chrome": "Chrome", "safari": "Safari", "firefox": "Firefox",
    "vscode": "Visual Studio Code", "vs code": "Visual Studio Code",
    "code": "Visual Studio Code", "whatsapp": "WhatsApp",
    "spotify": "Spotify", "youtube": "YouTube", "finder": "Finder",
    "terminal": "Terminal", "settings": "System Settings",
    "music": "Music", "photos": "Photos", "mail": "Mail",
    "calendar": "Calendar", "notes": "Notes", "slack": "Slack",
    "zoom": "zoom.us", "telegram": "Telegram", "instagram": "Instagram",
}

_FOLDERS = ("downloads", "desktop", "documents", "pictures", "music",
            "movies", "home")


def match(raw: str, catalog: list[dict]) -> dict | None:
    """A ready plan for an unambiguous command, else None.

    A plan with skill "" and a reply is a direct answer (time/date) --
    no device and no model needed at all.
    """
    text = normalise(raw)
    clean = _clean(raw)
    if not clean or _COMPLAINT.search(text) or _MULTI.search(text):
        return None
    words = clean.split()

    # -- time / date: answered here, instantly -------------------------
    if re.search(r"\b(samay|waqt|time|baje)\b", clean) and \
            re.search(r"\b(kitna|kitne|kya|batao|bata)\b", text):
        now = datetime.datetime.now()
        return {"skill": "", "device_id": "", "args": {}, "fast": True,
                "reply": f"Abhi {now.strftime('%I:%M %p')} baje hain."}
    if re.search(r"\b(tareekh|date|din)\b", clean) and \
            re.search(r"\b(aaj|kya|kaunsa|kaun)\b", text):
        today = datetime.date.today()
        return {"skill": "", "device_id": "", "args": {}, "fast": True,
                "reply": f"Aaj {today.strftime('%A, %d %B %Y')} hai."}

    # -- battery: the screenshot case ----------------------------------
    if re.search(r"\b(battery|charge)\b", clean) and \
            not re.search(r"\b(karo|lagao|charge kar|charging)\b", clean):
        return _plan(catalog, "battery", text)

    # -- volume ---------------------------------------------------------
    if re.search(r"\b(volume|awaaz|awaz|sound)\b", clean):
        number = re.search(r"\b(\d{1,3})\b", clean)
        if re.search(r"\b(band|mute|chup)\b", clean):
            return _plan(catalog, "mute", text, {"on": True})
        if re.search(r"\b(kam|ghata\w*|dhire|down|halka)\b", clean):
            args = {"by": int(number.group(1))} if number else {}
            return _plan(catalog, "volume_down", text, args)
        if re.search(r"\b(badha\w*|zyada|tez|full|up)\b", clean) and not number:
            return _plan(catalog, "volume_up", text)
        if number:
            return _plan(catalog, "set_volume", text,
                         {"level": max(0, min(100, int(number.group(1))))})
        if re.search(r"\b(kitna|kitni|batao|bata|status|check)\b", text):
            return _plan(catalog, "system_stats", text)
        return None

    # -- folder listing --------------------------------------------------
    folder = next((f for f in _FOLDERS if f in words), None)
    if folder and re.search(r"\b(kya|dikhao|batao|list|kholo|mein)\b", text) \
            and not re.search(r"\b(delete|hatao|bhejo|download kar)\b", clean):
        return _plan(catalog, "list_files", text,
                     {"folder": folder.capitalize()})

    # -- open a known app -------------------------------------------------
    if re.search(r"\b(kholo|khol|open|chalu|launch)\b", clean):
        for key, app in _KNOWN_APPS.items():
            if re.search(rf"\b{re.escape(key)}\b", clean):
                return _plan(catalog, "open_app", text, {"name": app})
        return None

    # -- music transport ---------------------------------------------------
    if re.search(r"\b(gaana|gana|music|song)\b", clean) or \
            re.search(r"\b(baj raha|baj rahi|playing)\b", text):
        if re.search(r"\b(band|roko|pause|ruk)\b", clean):
            return _plan(catalog, "pause_music", text)
        if re.search(r"\b(agla|next|badlo)\b", clean):
            return _plan(catalog, "next_track", text)
        if re.search(r"\b(kya|kaun|kaunsa|batao)\b", text):
            return _plan(catalog, "now_playing", text)
        return None
    if clean in ("pause", "pause karo", "roko", "ruk jao"):
        return _plan(catalog, "pause_music", text)

    # -- readings / status --------------------------------------------------
    if re.search(r"\b(system|storage|disk|memory|ram|cpu|wifi|uptime)\b",
                 clean) and \
            re.search(r"\b(kitna|kitni|kya|batao|status|check|jankari)\b", text):
        return _plan(catalog, "system_stats", text)
    if "clipboard" in clean and re.search(r"\b(kya|batao|padho|dikhao)\b", text):
        return _plan(catalog, "read_clipboard", text)
    if re.search(r"\b(running|open|khule|chalu)\b.*\b(app|apps)\b", clean) or \
            re.search(r"\bkaun.*app.*(khul|chal)", clean):
        return _plan(catalog, "running_apps", text)
    if re.search(r"\bscreen\b.*\b(lock|band)\b", clean) or \
            clean in ("lock karo", "screen lock"):
        return _plan(catalog, "lock_screen", text)

    return None
