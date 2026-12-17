"""The cloud half of the brain.

Ollama still decides which skill runs, because that decision is small, constant
and happens dozens of times a day. This module exists for the three things a
local 8B model genuinely cannot do:

  - look at a screenshot and understand it, not just read the text off it
  - hold a plan together across twenty steps without losing the thread
  - write working code

Nothing here is required. Every caller checks `available()` first and has a
local answer for when it says no, so an assistant with no key configured is the
assistant this project started as -- fully working, just less ambitious.
"""

import asyncio
import json
import logging
from typing import Any, Optional

import httpx

from . import config, models

log = logging.getLogger("gpt")


class Unavailable(RuntimeError):
    """No key, or OpenAI refused. Callers turn this into a sentence.

    `retryable` separates "the service is having a moment" (429, 5xx, the
    network) from "this request is wrong" (other 4xx) and from "the owner
    said stop spending" (the budget). Only the first kind is worth trying
    again on a fallback model; the others would fail -- or spend -- the
    same way twice.
    """

    def __init__(self, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.retryable = retryable


# Said in one place because eight different features would otherwise each
# invent their own wording for it, and the owner would get a different accent
# from every part of the same assistant.
HINGLISH = (
    "Jab bhi aap owner se baat karo, Hinglish mein likho -- Hindi words in "
    "English letters, mixed with English. Never Devanagari script, never plain "
    "English. Keep it short: two or three sentences unless asked for detail. "
    "Address them as 'aap', never 'tu'."
)


class GPT:
    def __init__(self, key: str = "", url: str = "", *, transport=None,
                 usage=None, budget: int | None = None,
                 tier_table: dict | None = None,
                 fallback: str | None = None):
        self.key = key or config.OPENAI_KEY
        self.url = (url or config.OPENAI_URL).rstrip("/")
        # The tier table is snapshotted at startup, like every other
        # setting here: changing a model is a restart, not a surprise
        # halfway through a mission. Tests pass their own table.
        self.tiers = tier_table if tier_table is not None else models.tiers()
        self.usage = usage if usage is not None else models.UsageLedger()
        # None means "read ASSISTANT_DAILY_TOKEN_BUDGET at call time", so
        # the owner can raise the ceiling without a restart when a mission
        # matters more than the bill. An explicit number pins it (tests).
        self._budget = budget
        # None means the configured fallback (small tier unless the owner
        # chose otherwise); "" switches fallback off.
        self._fallback = fallback
        # Long: a twenty-step mission spends most of its time inside one of
        # these calls, and a vision call on a retina screenshot is not fast.
        self._client = httpx.AsyncClient(timeout=120.0, transport=transport)

    def available(self) -> bool:
        return bool(self.key)

    def model_for(self, tier: str) -> str:
        """Which model a tier means right now. Callers ask for a tier so
        that swapping models stays an env var, not a code change."""
        return models.model_for(tier, self.tiers)

    def usage_summary(self) -> str:
        return self.usage.summary()

    def _check_budget(self) -> None:
        """The daily brake, checked before spending, never after.

        It is a soft guard by design: the check is "already at the
        ceiling", so one call can carry the day a little past it. The
        alternative -- predicting a call's tokens before making it -- is
        guesswork, and a guard that guesses wrong in the other direction
        blocks work the owner already budgeted for.
        """
        budget = (self._budget if self._budget is not None
                  else models.daily_token_budget())
        if budget and self.usage.tokens_on() >= budget:
            raise Unavailable(
                f"Aaj ka cloud budget khatam ho gaya hai "
                f"({self.usage.tokens_on()} / {budget} tokens). "
                "Kal phir chalega, ya ASSISTANT_DAILY_TOKEN_BUDGET badha do. "
                "Local assistant waise hi chal raha hai.")

    async def close(self) -> None:
        await self._client.aclose()

    # ---- the one call everything else is built on -----------------------

    async def _post(self, path: str, body: dict, *, raw: bool = False) -> Any:
        if not self.key:
            raise Unavailable(
                "OpenAI key set nahi hai. Terminal mein "
                "`export OPENAI_API_KEY=sk-...` karke ./launchd/restart.sh chalao."
            )
        self._check_budget()
        headers = {"Authorization": f"Bearer {self.key}"}
        # Rate limits and the occasional 500 are normal at this volume and are
        # both worth one retry; anything else is a mistake in the request and
        # retrying it just costs the owner the same money twice.
        for attempt in range(3):
            try:
                resp = await self._client.post(f"{self.url}{path}", json=body,
                                               headers=headers)
            except httpx.HTTPError as exc:
                if attempt == 2:
                    raise Unavailable(f"OpenAI tak pahunch nahi paya: {exc}",
                                      retryable=True) from exc
                await asyncio.sleep(2 ** attempt)
                continue

            if resp.status_code in (429, 500, 502, 503) and attempt < 2:
                # A 429 usually says how long to wait. Listening to it
                # (bounded, in models.retry_after_seconds) beats waking up
                # early and being told again.
                await asyncio.sleep(models.retry_after_seconds(
                    resp.headers, default=2 ** attempt))
                continue
            if resp.status_code >= 400:
                detail = resp.text[:300]
                log.warning("openai %s -> %s: %s", path, resp.status_code, detail)
                raise Unavailable(
                    f"OpenAI ne mana kar diya ({resp.status_code}): {detail}",
                    retryable=resp.status_code in (429, 500, 502, 503))
            if raw:
                return resp.content
            payload = resp.json()
            # Recorded here, once, so chat and embeddings both land in the
            # ledger without either caller remembering to. Speech returns
            # audio, not tokens, and is not recorded.
            if isinstance(payload, dict) and body.get("model"):
                self.usage.record(body["model"], payload.get("usage"))
            return payload
        raise Unavailable("OpenAI baar baar fail ho raha hai.", retryable=True)

    # ---- chat, with or without tools ------------------------------------

    async def chat(self, messages: list[dict], *, tools: list[dict] | None = None,
                   model: str | None = None, tier: str = "smart",
                   temperature: float = 0.2,
                   max_tokens: int | None = None,
                   force_json: bool = False) -> dict:
        """One turn. Returns the raw assistant message, tool calls included.

        The message is returned rather than just its text because the tool
        loop needs to hand it straight back in the next request -- OpenAI
        requires the exact assistant turn that made the tool calls to precede
        their results, and rebuilding it from parts loses the call ids.

        Callers name a tier ("smart" unless they say otherwise); an explicit
        `model` still wins, for the few places that genuinely mean one.
        An unnamed max_tokens takes the tier's cap from models.py, so a
        small-tier verdict cannot ramble at smart-tier length.
        """
        body: dict = {
            "model": model or self.model_for(tier),
            "messages": messages,
            "temperature": temperature,
            "max_tokens": (max_tokens if max_tokens is not None
                           else models.DEFAULT_MAX_TOKENS.get(tier, 900)),
        }
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        if force_json:
            body["response_format"] = {"type": "json_object"}

        try:
            payload = await self._post("/chat/completions", body)
        except Unavailable as exc:
            # One fallback attempt, only when the failure was the service
            # having a moment. A wrong request fails identically on the
            # second model, and a spent budget must stay spent.
            fallback = (self._fallback if self._fallback is not None
                        else models.fallback_model(body["model"], self.tiers))
            if not exc.retryable or not fallback or fallback == body["model"]:
                raise
            log.warning("chat %s fail hua (%s) -- %s pe dobara koshish",
                        body["model"], exc, fallback)
            payload = await self._post("/chat/completions",
                                       {**body, "model": fallback})
            body = {**body, "model": fallback}
        choices = payload.get("choices") or [{}]
        usage = payload.get("usage") or {}
        log.info("chat %s: %s in / %s out", body["model"],
                 usage.get("prompt_tokens", "?"), usage.get("completion_tokens", "?"))
        return choices[0].get("message") or {}

    async def say(self, messages: list[dict], **kw) -> str:
        """chat(), for when only the words matter."""
        message = await self.chat(messages, **kw)
        return (message.get("content") or "").strip()

    async def json(self, system: str, user: str, *, model: str | None = None,
                   tier: str = "smart") -> dict:
        """A structured answer, or an empty dict if it came back unreadable."""
        text = await self.say(
            [{"role": "system", "content": system}, {"role": "user", "content": user}],
            model=model, tier=tier, force_json=True, temperature=0.0)
        try:
            parsed = json.loads(text)
        except (ValueError, TypeError):
            log.warning("expected json, got %r", text[:120])
            return {}
        return parsed if isinstance(parsed, dict) else {}

    # ---- remembering ----------------------------------------------------

    async def embed(self, texts: list[str], *, dimensions: int = 0) -> list[list[float]]:
        """Vectors for a batch of strings, in the order given.

        `dimensions` shortens the vector at the source. The index this feeds
        keeps every vector on disk forever, and the full-length ones cost four
        times the space to match no better on a few thousand personal files.
        """
        if not texts:
            return []
        body: dict = {"model": config.EMBED_MODEL, "input": texts}
        if dimensions:
            body["dimensions"] = dimensions
        payload = await self._post("/embeddings", body)
        rows = sorted(payload.get("data") or [], key=lambda r: r.get("index", 0))
        return [r.get("embedding") or [] for r in rows]

    # ---- speaking -------------------------------------------------------

    async def speak(self, text: str, voice: str = "") -> bytes:
        """Text to mp3 audio.

        The browser's own voice still handles the common case -- it is free and
        instant. This is for the sentences worth sounding human: a briefing
        read out in the morning, a mission report, an alert that has to cut
        through a room.

        Off unless the owner set ASSISTANT_TTS: the old default model
        shuts down on 2027-01-06 and its successor is not on this
        endpoint, so shipping it as a default would be shipping a
        breakage with a date on it. Refusing cleanly here leaves the
        free local voice exactly as it was.
        """
        if not config.TTS_MODEL:
            raise Unavailable(
                "Cloud awaaz band hai (ASSISTANT_TTS set nahi hai) -- "
                "browser ki muft awaaz waise hi chalegi.")
        try:
            return await self._post("/audio/speech", {
                "model": config.TTS_MODEL,
                "voice": voice or config.TTS_VOICE,
                "input": text[:4000],
                "response_format": "mp3",
            }, raw=True)
        except Unavailable as exc:
            if config.TTS_MODEL == "tts-1":
                raise Unavailable(
                    f"{exc} (tts-1 2027-01-06 ko band ho raha hai; "
                    "ASSISTANT_TTS hata do to browser ki muft awaaz "
                    "chalegi, ya README mein migration note dekho.)",
                    retryable=exc.retryable) from exc
            raise


# ---- turning the hub catalog into OpenAI tools --------------------------
#
# The hub already describes every skill on every device in a shape the local
# planner reads. Rewriting that into OpenAI's function schema here, once, is
# what lets a mission call a phone skill without any feature knowing that a
# phone exists.

def as_tools(catalog: list[dict], *, skip: set[str] | None = None) -> list[dict]:
    """Every connected skill, as OpenAI function definitions.

    Two devices can advertise the same skill name, so the function name carries
    the device with it -- "mac-1__battery". Splitting it back apart at call
    time is what tells the hub where to send the invoke.
    """
    skip = skip or set()
    tools, seen = [], set()
    for entry in catalog:
        name = f"{entry['device_id']}__{entry['name']}"
        if entry["name"] in skip or name in seen:
            continue
        seen.add(name)
        properties = {arg: {"type": "string", "description": desc}
                      for arg, desc in (entry.get("args") or {}).items()}
        danger = " (DESTRUCTIVE -- only if the owner clearly asked for it)" \
            if entry.get("dangerous") else ""
        tools.append({
            "type": "function",
            "function": {
                "name": name[:64],
                "description": f"[{entry['device_name']}] {entry['description']}{danger}",
                "parameters": {"type": "object", "properties": properties,
                               "required": []},
            },
        })
    return tools


def split_call(name: str) -> tuple[str, str]:
    """"mac-1__battery" -> ("mac-1", "battery")."""
    device_id, _, skill = name.partition("__")
    return device_id, skill


def parse_args(raw: Any) -> dict:
    """Tool arguments arrive as a JSON string, and occasionally as nonsense."""
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw or "{}")
    except (ValueError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}
