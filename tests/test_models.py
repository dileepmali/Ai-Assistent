"""Tests for the model layer: tiers, usage, budget, fallback.

Nothing here talks to OpenAI -- a MockTransport answers instead, and the
sleeps between retries are recorded rather than taken, so the whole file
runs in well under a second and spends nothing. What is pinned down is
the money behaviour: which model a tier bills, that tokens land in the
ledger, that the budget brake engages before a call and not after, and
that a fallback happens for a sick service but never for a wrong request
or a spent budget.
"""

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import httpx

from server import config, gpt, models
from server.computer import Computer

passed = failed = 0


def check(name, ok, detail=""):
    global passed, failed
    if ok:
        passed += 1
        print(f"[PASS] {name}")
    else:
        failed += 1
        print(f"[FAIL] {name}" + (f" -- {detail}" if detail else ""))


def run(coro):
    return asyncio.run(coro)


# Retries sleep for real in production; here the delay is the assertion.
SLEEPS = []


async def fake_sleep(seconds):
    SLEEPS.append(seconds)


gpt.asyncio.sleep = fake_sleep

# The owner's env must not leak into the tier table being tested.
for var in list(os.environ):
    if var.startswith("ASSISTANT_MODEL") or var in (
            "ASSISTANT_GPT", "ASSISTANT_GPT_SMALL",
            "ASSISTANT_DAILY_TOKEN_BUDGET"):
        del os.environ[var]

TIERS = {"smart": "smart-1", "fast": "fast-1", "small": "small-1"}


def make_gpt(handler, **kw):
    kw.setdefault("tier_table", dict(TIERS))
    kw.setdefault("usage", models.UsageLedger(
        Path(tempfile.mkdtemp()) / "usage.json"))
    kw.setdefault("budget", 0)
    return gpt.GPT(key="test-key", url="https://example.test/v1",
                   transport=httpx.MockTransport(handler), **kw)


def ok_reply(model="smart-1", prompt=10, completion=5):
    return httpx.Response(200, json={
        "choices": [{"message": {"role": "assistant", "content": "ho gaya"}}],
        "usage": {"prompt_tokens": prompt, "completion_tokens": completion,
                  "total_tokens": prompt + completion},
    })


def bodies(seen):
    return [json.loads(r.content) for r in seen]


# ---- tiers ---------------------------------------------------------------

check("default tiers are the current low-cost lineup",
      models.tiers() == {"smart": "gpt-6.2-sol", "fast": "gpt-6.1-terra",
                         "small": "gpt-6-luna"}, models.tiers())

os.environ["ASSISTANT_GPT"] = "legacy-smart"
os.environ["ASSISTANT_MODEL_SMART"] = "new-smart"
check("the new env name wins over the legacy one",
      models.tiers()["smart"] == "new-smart", models.tiers())
del os.environ["ASSISTANT_MODEL_SMART"]
check("the legacy env name still works on its own",
      models.tiers()["smart"] == "legacy-smart", models.tiers())
del os.environ["ASSISTANT_GPT"]

os.environ["ASSISTANT_MODEL_FAST"] = "speedy"
check("fast is configurable on its own",
      models.tiers()["fast"] == "speedy", models.tiers())
del os.environ["ASSISTANT_MODEL_FAST"]

try:
    models.model_for("genius", TIERS)
    check("an unknown tier is refused loudly", False, "it was accepted")
except ValueError:
    check("an unknown tier is refused loudly", True)

check("fallback defaults to the small tier",
      models.fallback_model("smart-1", TIERS) == "small-1")
check("falling back to the same model is no fallback",
      models.fallback_model("small-1", TIERS) == "")
os.environ["ASSISTANT_MODEL_FALLBACK"] = "none"
check("fallback can be switched off",
      models.fallback_model("smart-1", TIERS) == "")
os.environ["ASSISTANT_MODEL_FALLBACK"] = "backup-1"
check("fallback can be chosen",
      models.fallback_model("smart-1", TIERS) == "backup-1")
del os.environ["ASSISTANT_MODEL_FALLBACK"]


# ---- Retry-After ----------------------------------------------------------

check("Retry-After is honoured",
      models.retry_after_seconds({"retry-after": "7"}, default=1) == 7)
check("Retry-After is capped",
      models.retry_after_seconds({"retry-after": "600"}, default=1) == 30)
check("a missing or garbled Retry-After falls back to the default",
      models.retry_after_seconds({}, default=2) == 2
      and models.retry_after_seconds({"retry-after": "soon"}, default=2) == 2)


# ---- which model a call bills ---------------------------------------------

seen = []


def capture(request):
    seen.append(request)
    return ok_reply()


async def tier_calls():
    client = make_gpt(capture)
    await client.chat([{"role": "user", "content": "hi"}])
    await client.chat([{"role": "user", "content": "hi"}], tier="fast")
    await client.json("sys", "hi", tier="small")
    await client.chat([{"role": "user", "content": "hi"}], model="pinned-1")
    await client.close()


run(tier_calls())
sent = [b["model"] for b in bodies(seen)]
check("chat defaults to the smart tier", sent[0] == "smart-1", sent)
check("a fast call bills the fast model", sent[1] == "fast-1", sent)
check("json can ask for the small tier", sent[2] == "small-1", sent)
check("an explicit model still wins over the tier", sent[3] == "pinned-1", sent)


# ---- usage is recorded, per model, on disk --------------------------------

ledger_path = Path(tempfile.mkdtemp()) / "usage.json"
ledger = models.UsageLedger(ledger_path)
seen.clear()


async def usage_calls():
    client = make_gpt(capture, usage=ledger)
    await client.chat([{"role": "user", "content": "hi"}])
    await client.chat([{"role": "user", "content": "hi"}], tier="small")
    await client.close()


run(usage_calls())
today = ledger.day()
check("usage is recorded per model",
      today["smart-1"]["total_tokens"] == 15
      and today["small-1"]["calls"] == 1, today)
check("the day's tokens add up", ledger.tokens_on() == 30, today)
check("usage survives a reload from disk",
      models.UsageLedger(ledger_path).tokens_on() == 30)
check("the summary says it in one line",
      "smart-1: 15 tokens" in ledger.summary(), ledger.summary())


def embed_reply(request):
    return httpx.Response(200, json={
        "data": [{"index": 0, "embedding": [0.1, 0.2]}],
        "usage": {"prompt_tokens": 4, "total_tokens": 4}})


async def embed_call():
    client = make_gpt(embed_reply, usage=ledger)
    vectors = await client.embed(["kuch"])
    await client.close()
    return vectors


check("embeddings still return vectors", run(embed_call()) == [[0.1, 0.2]])
check("embedding tokens land in the ledger too",
      ledger.tokens_on() == 34, ledger.day())


# ---- the budget brake ------------------------------------------------------

spent = models.UsageLedger(Path(tempfile.mkdtemp()) / "usage.json")
spent.record("smart-1", {"prompt_tokens": 90, "completion_tokens": 10,
                         "total_tokens": 100})
seen.clear()


async def budgeted(budget):
    client = make_gpt(capture, usage=spent, budget=budget)
    try:
        await client.chat([{"role": "user", "content": "hi"}])
        return ""
    except gpt.Unavailable as exc:
        return str(exc)
    finally:
        await client.close()


message = run(budgeted(100))
check("at the ceiling, the call is refused before it is made",
      "budget" in message and not seen, (message, len(seen)))
check("the refusal explains itself in Hinglish",
      "Aaj ka cloud budget" in message, message)

seen.clear()
check("a zero budget means no ceiling, as before",
      run(budgeted(0)) == "" and len(seen) == 1)

check("the budget brake ships on, sized for a normal day",
      models.daily_token_budget() == models.DEFAULT_DAILY_TOKEN_BUDGET
      == 500_000)
os.environ["ASSISTANT_DAILY_TOKEN_BUDGET"] = "0"
check("an explicit zero still switches the brake off",
      models.daily_token_budget() == 0)
os.environ["ASSISTANT_DAILY_TOKEN_BUDGET"] = "not-a-number"
check("a garbled budget setting falls back to the default, not fatal",
      models.daily_token_budget() == models.DEFAULT_DAILY_TOKEN_BUDGET)
os.environ["ASSISTANT_DAILY_TOKEN_BUDGET"] = "5000"
check("the budget reads from the env", models.daily_token_budget() == 5000)
del os.environ["ASSISTANT_DAILY_TOKEN_BUDGET"]


# ---- fallback: a sick service yes, a wrong request no ----------------------

attempts = []


def sick_then_well(request):
    model = json.loads(request.content)["model"]
    attempts.append(model)
    if model == "smart-1":
        return httpx.Response(500, text="boom")
    return ok_reply(model=model)


async def fallback_call():
    client = make_gpt(sick_then_well)
    text = await client.say([{"role": "user", "content": "hi"}])
    await client.close()
    return text


SLEEPS.clear()
check("a failing primary falls back and still answers",
      run(fallback_call()) == "ho gaya")
check("the primary was retried before falling back",
      attempts == ["smart-1", "smart-1", "smart-1", "small-1"], attempts)

attempts.clear()


def wrong_request(request):
    attempts.append(json.loads(request.content)["model"])
    return httpx.Response(400, text="bad request")


async def wrong_call():
    client = make_gpt(wrong_request)
    try:
        await client.chat([{"role": "user", "content": "hi"}])
        return ""
    except gpt.Unavailable as exc:
        return str(exc)
    finally:
        await client.close()


check("a 400 is refused without a fallback attempt",
      "400" in run(wrong_call()) and attempts == ["smart-1"], attempts)


def unreachable(request):
    model = json.loads(request.content)["model"]
    if model == "smart-1":
        raise httpx.ConnectError("no route", request=request)
    return ok_reply(model=model)


async def unreachable_call():
    client = make_gpt(unreachable)
    text = await client.say([{"role": "user", "content": "hi"}])
    await client.close()
    return text


check("a network failure also falls back",
      run(unreachable_call()) == "ho gaya")

attempts.clear()


async def no_fallback_call():
    client = make_gpt(sick_then_well, fallback="")
    try:
        await client.chat([{"role": "user", "content": "hi"}])
        return ""
    except gpt.Unavailable as exc:
        return str(exc)
    finally:
        await client.close()


check("fallback switched off means the failure is reported",
      run(no_fallback_call()) != "" and "small-1" not in attempts, attempts)


# ---- 429 waits as long as it was told --------------------------------------

calls = {"n": 0}


def rate_limited_once(request):
    calls["n"] += 1
    if calls["n"] == 1:
        return httpx.Response(429, text="slow down",
                              headers={"Retry-After": "7"})
    return ok_reply()


async def rate_limited_call():
    client = make_gpt(rate_limited_once)
    text = await client.say([{"role": "user", "content": "hi"}])
    await client.close()
    return text


SLEEPS.clear()
check("a 429 is retried and then succeeds",
      run(rate_limited_call()) == "ho gaya")
check("and it waited the Retry-After it was given",
      SLEEPS == [7], SLEEPS)


# ---- no key, no cloud, no crash ---------------------------------------------

seen.clear()


async def no_key_call():
    client = make_gpt(capture)
    client.key = ""
    available = client.available()
    try:
        await client.chat([{"role": "user", "content": "hi"}])
        return available, ""
    except gpt.Unavailable as exc:
        return available, str(exc)
    finally:
        await client.close()


available, message = run(no_key_call())
check("with no key the cloud half reports itself unavailable",
      available is False and "key" in message, message)
check("and no request is attempted", not seen)



# ---- output caps and cloud voice -------------------------------------------

seen.clear()
run(tier_calls())
caps = [b["max_tokens"] for b in bodies(seen)]
check("unnamed max_tokens takes the tier cap",
      caps[:3] == [models.DEFAULT_MAX_TOKENS["smart"],
                   models.DEFAULT_MAX_TOKENS["fast"],
                   models.DEFAULT_MAX_TOKENS["small"]], caps)
check("the small cap is the tightest (low charge by default)",
      models.DEFAULT_MAX_TOKENS["small"] < models.DEFAULT_MAX_TOKENS["fast"]
      < models.DEFAULT_MAX_TOKENS["smart"])


async def speak_call():
    client = make_gpt(capture)
    try:
        await client.speak("namaste")
        return ""
    except gpt.Unavailable as exc:
        return str(exc)
    finally:
        await client.close()


seen.clear()
saved_tts = config.TTS_MODEL
config.TTS_MODEL = ""
check("cloud voice is off by default and refuses cleanly",
      "band hai" in run(speak_call()) and not seen)
config.TTS_MODEL = "tts-1"


def tts_gone(request):
    seen.append(request)
    return httpx.Response(404, text="model not found")


async def speak_gone():
    client = make_gpt(tts_gone)
    try:
        await client.speak("namaste")
        return ""
    except gpt.Unavailable as exc:
        return str(exc)
    finally:
        await client.close()


gone = run(speak_gone())
check("a dead tts-1 fails gracefully with the migration hint",
      "2027-01-06" in gone and "muft awaaz" in gone, gone)
config.TTS_MODEL = saved_tts


# ---- screen control bills the fast tier ------------------------------------

class _FakeDevice:
    device_id = "mac-1"
    def skill(self, name):
        return True


class _FakeHub:
    def connected(self):
        return [_FakeDevice()]
    async def invoke(self, device_id, skill, args):
        return {"ok": True, "output": {"image": "zz", "width": 100,
                "height": 100, "screen_width": 100, "screen_height": 100}}


class _FakeGPT:
    def __init__(self):
        self.tiers_seen = []
    def available(self):
        return True
    async def say(self, messages, **kw):
        self.tiers_seen.append(kw.get("tier"))
        return '{"action": "done", "say": "ho gaya"}'


fake_gpt = _FakeGPT()
run(Computer(_FakeHub(), fake_gpt).run("kuch karo"))
check("screen control runs on the fast (vision) tier",
      fake_gpt.tiers_seen == ["fast"], fake_gpt.tiers_seen)

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
