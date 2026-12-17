"""Settings for the assistant server. Override any of these via env vars."""

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.getenv("ASSISTANT_DATA", ROOT / "data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)

DEVICES_FILE = DATA_DIR / "devices.json"

# Google connectors (Gmail + Calendar). The OAuth client is the owner's own
# -- made in their Google Cloud project, downloaded as JSON, dropped here.
# The token file is written by `./run.sh google-connect` and holds the
# refresh token, so it is a secret in the same sense openai.key is: data/
# is gitignored and the file itself is chmod 600.
GOOGLE_CLIENT_FILE = Path(os.getenv("ASSISTANT_GOOGLE_CLIENT",
                                    DATA_DIR / "google_client.json"))
GOOGLE_TOKEN_FILE = Path(os.getenv("ASSISTANT_GOOGLE_TOKEN",
                                   DATA_DIR / "google_token.json"))

# Bind to all interfaces so the phone can reach the Mac over the LAN.
# Every connection still has to present a device token, see auth.py.
HOST = os.getenv("ASSISTANT_HOST", "0.0.0.0")
PORT = int(os.getenv("ASSISTANT_PORT", "8765"))

# Ollama runs locally and speaks HTTP on 11434 by default.
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434")
MODEL = os.getenv("ASSISTANT_MODEL", "qwen3:8b")

# Ollama drops a model out of memory five minutes after the last call, and
# loading 5GB back off disk is several seconds the owner spends staring at a
# spinner. An assistant is used in bursts with long gaps, which is exactly the
# pattern that default punishes.
#
# Half an hour, not all day: this Mac is also the owner's workstation, and
# 5.6GB pinned behind Android Studio and a browser pushes it into swapping --
# which costs more than the reload it was meant to save.
KEEP_ALIVE = os.getenv("ASSISTANT_KEEP_ALIVE", "30m")

# A pairing code is valid for this long before a device has to ask for a new one.
PAIR_CODE_TTL = int(os.getenv("ASSISTANT_PAIR_TTL", "600"))

# How long to wait for a device to finish a skill before giving up.
INVOKE_TIMEOUT = float(os.getenv("ASSISTANT_INVOKE_TIMEOUT", "60"))

SERVER_NAME = os.getenv("ASSISTANT_NAME", "aura-assistant")


# ---- OpenAI ----------------------------------------------------------
#
# Everything above this line still runs with no key and no network. What the
# key buys is the half of the assistant a local 8B model cannot do: looking at
# a screenshot and understanding it, holding a twenty-step plan together, and
# writing code. Routing stays on Ollama because routing is cheap and constant,
# and paying a cloud model to answer "which skill" thirty times a day is the
# fastest way to make this project cost money for nothing.
#
# Read from a file as well as the environment, and the file is what actually
# gets used here: launchd starts the server, launchd agents inherit nothing
# from a login shell, so `export OPENAI_API_KEY=...` in Terminal reaches every
# process on this Mac except the one that needs it. That is a genuinely
# confusing failure -- the key is plainly set, and the server insists there is
# no key -- so the file wins by default and the env var stays as an override
# for running the server by hand.
OPENAI_KEY_FILE = DATA_DIR / "openai.key"


def _openai_key() -> str:
    from_env = os.getenv("OPENAI_API_KEY", "").strip()
    if from_env:
        return from_env
    try:
        return OPENAI_KEY_FILE.read_text().strip()
    except OSError:
        return ""


OPENAI_KEY = _openai_key()
OPENAI_URL = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1")

# Models are asked for by tier -- smart, fast, small -- and server/models.py
# owns the table, including the old env names below. These two constants stay
# for the callers that still name a model directly (a banner, a file header),
# and they read through the same table so they can never disagree with it.
#
#   ASSISTANT_MODEL_SMART   planning, missions, code     (was ASSISTANT_GPT)
#   ASSISTANT_MODEL_FAST    vision/screen control, writing
#   ASSISTANT_MODEL_SMALL   timer-driven calls           (was ASSISTANT_GPT_SMALL)
#   ASSISTANT_MODEL_FALLBACK  model to try when the primary keeps failing;
#                             unset = the small tier, "none" = no fallback
#   ASSISTANT_DAILY_TOKEN_BUDGET  daily token ceiling across all cloud
#                             models; unset = 500k (a normal mission day
#                             fits, a runaway loop does not), 0 = no ceiling
from . import models as _models  # noqa: E402  (needs DATA_DIR, defined above)

MODEL_TIERS = _models.tiers()
GPT_MODEL = MODEL_TIERS["smart"]
GPT_SMALL = MODEL_TIERS["small"]
EMBED_MODEL = os.getenv("ASSISTANT_EMBED", "text-embedding-3-small")
# Cloud speech is opt-in and off by default: the browser/local voice is
# free and already the common case, and the old default model (tts-1)
# shuts down on 2027-01-06 with no like-for-like replacement on the
# /audio/speech endpoint (its successor lives on the Realtime API).
# Setting ASSISTANT_TTS to a model name turns /speak back on for as
# long as that model lives; unset, speak() refuses cleanly and the
# local voice carries on. See README "Awaaz" for the migration note.
TTS_MODEL = os.getenv("ASSISTANT_TTS", "").strip()
TTS_VOICE = os.getenv("ASSISTANT_TTS_VOICE", "nova")
# Local neural voice (Kokoro, see server/localtts.py): clear Hindi,
# offline, free. Installed by `./run.sh voice-setup`; when present it is
# preferred over cloud and browser voices. hf_alpha/hf_beta female,
# hm_omega/hm_psi male.
LOCAL_TTS_VOICE = os.getenv("ASSISTANT_LOCAL_VOICE", "hf_alpha").strip()

# A long autonomous run is the one place a runaway loop costs real money, so
# it is bounded in steps rather than trusted to stop on its own.
MAX_MISSION_STEPS = int(os.getenv("ASSISTANT_MAX_STEPS", "20"))
# Computer use is bounded harder: every step is a screenshot, and a screenshot
# is by far the most expensive thing this assistant ever sends anywhere.
MAX_CONTROL_STEPS = int(os.getenv("ASSISTANT_MAX_CONTROL_STEPS", "12"))

# How often the watcher looks around on its own. Zero turns it off.
WATCH_SECONDS = int(os.getenv("ASSISTANT_WATCH_SECONDS", "300"))


# Hands-free means the microphone is open in a room where people talk. Without
# the name in front of it, every sentence that lands near the mic is an
# instruction -- which is how a conversation about turning the volume down
# turns the volume down. So the name is required there, and only there: the MIC
# button is a deliberate press and already says what it means.
WAKE_REQUIRED = os.getenv("ASSISTANT_WAKE_REQUIRED", "1") not in ("0", "false", "no")
