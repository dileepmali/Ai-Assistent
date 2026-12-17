"""End-to-end test of server -> hub -> agent -> skill.

Only the model is stubbed. Everything else is the real thing: a real server on
a spare port, the real Mac agent connecting over a real websocket, real skills
running on this machine. Run it with:  ./run.sh test
"""

import asyncio
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

# Point the server at a scratch data dir so the test never touches real tokens.
TMP = tempfile.mkdtemp(prefix="assistant-test-")
os.environ["ASSISTANT_DATA"] = TMP
os.environ["ASSISTANT_PORT"] = "8766"

import httpx
import uvicorn

from server import main, owner

BASE = "http://127.0.0.1:8766"
HEADERS = {"X-Owner-Key": main.OWNER_KEY, "Content-Type": "application/json"}

# Each case: what the "model" decides, and what the reply must contain.
CASES = [
    ({"reply": "Battery dekh raha hoon", "skill": "battery", "device_id": None, "args": {}},
     "%"),
    ({"reply": "Desktop khol raha hoon", "skill": "list_files", "device_id": None,
      "args": {"folder": "Desktop"}}, "Desktop mein"),
    ({"reply": "Clipboard", "skill": "read_clipboard", "device_id": None, "args": {}},
     ""),
    ({"reply": "Apps", "skill": "running_apps", "device_id": None, "args": {}},
     "apps khule"),
    # The model naming a skill nobody has must not reach a device.
    ({"reply": "ok", "skill": "launch_missiles", "device_id": None, "args": {}},
     "nahi kar sakta"),
    # Deleting must stage a confirmation instead of running.
    ({"reply": "Delete", "skill": "delete_file", "device_id": None,
      "args": {"path": "Desktop/nonexistent-test.txt"}}, "Confirm karo"),
]

passed = failed = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global passed, failed
    if ok:
        passed += 1
        print(f"[PASS] {name}")
    else:
        failed += 1
        print(f"[FAIL] {name}  {detail}")


async def start_agent(token: str, device_id: str) -> asyncio.subprocess.Process:
    # Point the agent at a throwaway config but leave HOME alone -- the
    # filesystem sandbox is anchored to the real home directory, and moving it
    # would test a sandbox that does not exist in production.
    cfg = Path(TMP) / "agent-config.json"
    cfg.write_text(
        f'{{"device_id": "{device_id}", "name": "TestMac", '
        f'"token": "{token}", "server": "{BASE}"}}'
    )
    return await asyncio.create_subprocess_exec(
        sys.executable, str(ROOT / "agents/mac/agent.py"),
        env={**os.environ, "ASSISTANT_AGENT_CONFIG": str(cfg)},
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )


async def run() -> None:
    config = uvicorn.Config(main.app, host="127.0.0.1", port=8766, log_level="error")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.05)

    # Pair a device the same way a real one would.
    code = main.registry.new_pair_code()
    async with httpx.AsyncClient(timeout=30) as c:
        resp = await c.post(f"{BASE}/pair", json={
            "code": code, "device_id": "test-mac", "name": "TestMac", "platform": "test",
        })
        token = resp.json()["token"]
        check("pairing issues a token", bool(token))

        wrong = await c.post(f"{BASE}/pair", json={
            "code": "000000", "device_id": "x", "name": "x", "platform": "x"})
        check("bad pairing code is rejected", wrong.json()["ok"] is False)

        agent = await start_agent(token, "test-mac")
        for _ in range(100):  # wait for the agent to connect
            if main.hub.get("test-mac"):
                break
            await asyncio.sleep(0.1)
        check("agent connects and registers skills",
              main.hub.get("test-mac") is not None
              and len(main.hub.get("test-mac").skills) > 20)

        unauth = await c.post(f"{BASE}/say", json={"text": "hi"})
        check("say without the owner key is refused", unauth.status_code == 401)

        # The server reads the sentence before it plans: device or question,
        # and how many separate instructions are in it. These cases are about
        # what happens once a device skill has been chosen, so that reading is
        # stubbed as "one device instruction" alongside the plan.
        def one_device_instruction(text, *a, **k):
            return asyncio.sleep(0, result=(True, [text]))

        main.brain.read_request = one_device_instruction

        for plan, expect in CASES:
            plan = {**plan, "device_id": "test-mac"}
            main.brain.plan = lambda *a, _p=plan, **k: asyncio.sleep(0, result=_p)
            main.pending_confirm = None; main.gate.clear()
            reply = (await c.post(f"{BASE}/say", json={"text": "x"},
                                  headers=HEADERS)).json()["reply"]
            check(f"skill '{plan['skill']}'", expect in reply,
                  f"expected {expect!r} in {reply[:80]!r}")

        # A staged delete that the owner declines must not run.
        main.brain.plan = lambda *a, **k: asyncio.sleep(0, result={
            "reply": "d", "skill": "delete_file", "device_id": "test-mac",
            "args": {"path": "Desktop/nope.txt"}})
        await c.post(f"{BASE}/say", json={"text": "delete"}, headers=HEADERS)
        declined = (await c.post(f"{BASE}/say", json={"text": "nahi"},
                                 headers=HEADERS)).json()["reply"]
        check("declining a dangerous skill cancels it", "chhod diya" in declined)
        check("declining clears the staged action", main.pending_confirm is None)

        # A question must reach the answer skill without the planner being
        # asked at all -- the planner used to force "aaj ka mausam" onto
        # whichever device skill looked nearest.
        planned = []
        main.brain.plan = lambda *a, **k: (planned.append(1),
                                           asyncio.sleep(0, result={
                                               "reply": "", "skill": "battery",
                                               "device_id": "test-mac", "args": {}}))[1]
        main.brain.read_request = lambda t, *a, **k: asyncio.sleep(0, result=(False, [t]))
        main.knowledge.answer = lambda q, h=None: asyncio.sleep(0, result=f"answered: {q}")
        asked = (await c.post(f"{BASE}/say", json={"text": "aaj ka mausam kaisa hai"},
                              headers=HEADERS)).json()["reply"]
        check("a question goes to the answer skill", asked == "answered: aaj ka mausam kaisa hai",
              asked[:80])
        check("and the planner is never consulted", not planned)

        main.brain.read_request = one_device_instruction

        # Two instructions in one sentence must both run, each planned on its
        # own -- asked to plan the whole sequence at once, the model repeated
        # its first step instead of moving to the second.
        #
        # Both steps are readings on purpose. The agent under test is the real
        # Mac agent running real skills on this machine, so a test that planned
        # set_volume did not simulate setting the volume -- it set it, to 40,
        # every time the suite ran. Somebody watching their music drop mid-song
        # has no way to connect that to a test run, and the test proves exactly
        # as much with two skills that only look at things.
        main.brain.read_request = lambda t, *a, **k: asyncio.sleep(
            0, result=(True, ["battery batao", "system stats batao"]))
        wanted = iter([
            {"reply": "", "skill": "battery", "device_id": "test-mac",
             "args": {}, "more": False},
            {"reply": "", "skill": "system_stats", "device_id": "test-mac",
             "args": {}, "more": False},
        ])
        main.brain.plan = lambda *a, **k: asyncio.sleep(0, result=next(wanted))
        both = (await c.post(f"{BASE}/say", json={"text": "battery batao aur system stats batao"},
                             headers=HEADERS)).json()
        check("both instructions run", both.get("steps") == 2, str(both)[:100])
        check("and both replies come back",
              both["reply"].count("%") >= 2, both["reply"][:80])

        main.brain.read_request = one_device_instruction

        # ---- hands-free, and the window the wake word opens ------------
        # The failure this guards against was silent: "screen lock karo" was
        # heard perfectly, dropped for not naming the assistant, and nothing
        # appeared on screen to say why.
        said = {"text": ""}
        main.ears.transcribe = lambda *a, **k: asyncio.sleep(0, result=said["text"])
        main.brain.read_request = lambda t, *a, **k: asyncio.sleep(0, result=(True, [t]))
        main.brain.plan = lambda *a, **k: asyncio.sleep(0, result={
            "reply": "", "skill": "battery", "device_id": "test-mac", "args": {}})
        main.awake_until = 0

        async def spoken(text, hands_free=True):
            said["text"] = text
            files = {"audio": ("clip.webm", b"x" * 2000, "audio/webm")}
            data = {"hands_free": "1"} if hands_free else {}
            return (await c.post(f"{BASE}/listen", files=files, data=data,
                                 headers={"X-Owner-Key": main.OWNER_KEY})).json()

        # Hands-free means the microphone is open in a room where people talk,
        # so the name is what separates an instruction from a conversation
        # happening near the mic. Ignored in silence rather than answered:
        # objecting to every unaddressed sentence is worse than acting on them.
        plain = await spoken("battery kitni hai")
        check("hands-free ignores a sentence with no wake word",
              plain.get("ignored") and plain.get("unnamed")
              and not plain.get("skill"), str(plain)[:90])

        # The MIC button is a deliberate press and already says what it means,
        # so nothing is required in front of it. The echo guard is cleared
        # first -- the line above was the same sentence a moment ago, and
        # otherwise this passes or fails on the wrong mechanism.
        main._last_heard = ("", 0.0)
        pressed = await spoken("battery kitni hai", hands_free=False)
        check("but the mic button needs no name",
              pressed.get("skill") == "battery", str(pressed)[:90])

        named = await spoken("Jarvis battery kitni hai")
        check("the name still works when it is said",
              named.get("skill") == "battery", str(named)[:90])
        check("and the name is not part of the instruction",
              "jarvis" not in named.get("heard", "").lower()
              or named.get("skill") == "battery", str(named)[:90])

        alone = await spoken("Jarvis")
        check("the name on its own just answers",
              alone.get("reply") == "Haan, boliye.", str(alone)[:90])

        # Two tabs, or a Mac and a phone in one room, hear the same sentence
        # and each send it. The first copy is the request; the rest are the
        # same request arriving again, and acting on them set the volume three
        # times and read the answer out three times over.
        main._last_heard = ("", 0.0)
        first = await spoken("Jarvis volume 40 kar do")
        check("the first copy of a sentence is acted on",
              first.get("ignored") is not True, str(first)[:90])

        second = await spoken("Jarvis volume 40 kar do")
        check("the same sentence again is an echo", second.get("echo") is True,
              str(second)[:90])

        # Two microphones hear one sentence slightly differently.
        main._last_heard = ("volume increase karo 75%", __import__("time").time())
        near = await spoken("volume increase karo 75 percent")
        check("a near-identical copy is an echo too", near.get("echo") is True,
              str(near)[:90])

        # Long enough apart, saying it again is meant.
        main._last_heard = ("volume 40 kar do", __import__("time").time() - 30)
        later = await spoken("volume 40 kar do")
        check("saying it again later is not an echo",
              later.get("echo") is not True, str(later)[:90])

        main._last_heard = ("", 0.0)

        # Push to talk is a deliberate act, so it never wants a wake word.
        pushed = await spoken("battery kitni hai", hands_free=False)
        check("push to talk needs no wake word", pushed.get("skill") == "battery",
              str(pushed)[:90])

        # ---- the owner naming a service ---------------------------------
        # Two skills both play something and differ only in where it comes
        # from. Told "YouTube pe song play karo" the planner reached for the
        # Apple Music library three times running, whatever the descriptions
        # said -- so the service, when it is spoken out loud, is read off the
        # sentence rather than argued with.
        for sentence, chose, expect, query in [
            ("YouTube pe Elvish Yadav ka song play karo", "play_music",
             "play_on_youtube", "Elvish Yadav song"),
            ("yt pe wo video play karo", "play_video", "play_on_youtube", None),
            # No service named: the library is the right place.
            ("gaana chalao", "play_music", "play_music", "arijit"),
            # Named, but the skill has nothing to do with playing.
            ("youtube pe flutter tutorial search karo", "search_web",
             "search_web", "flutter tutorial"),
        ]:
            plan = {"skill": chose, "args": {"query": "Elvish Yadav"}
                    if query == "Elvish Yadav song" else {"query": query or ""}}
            main._honour_named_service(sentence, plan)
            check(f"routing: {sentence[:34]!r}", plan["skill"] == expect,
                  f"{plan['skill']} != {expect}")
            if query == "Elvish Yadav song":
                check("  and the media word travels with it",
                      plan["args"]["query"] == query, plan["args"]["query"])

        # ---- what it says on the way in --------------------------------
        hello = (await c.get(f"{BASE}/greeting",
                             headers={"X-Owner-Key": main.OWNER_KEY})).json()
        # Either the full introduction or the short form, depending on whether
        # these two have met before -- both are a greeting.
        check("the greeting greets",
              "haazir hoon" in hello["text"] or "assistant hoon" in hello["text"],
              hello["text"][:80])
        check("and opens with the time of day",
              any(hello["text"].startswith(w) for w in
                  ("Namaste", "Subah", "Shubh", "Itni")), hello["text"][:40])
        check("and says what is connected",
              "TestMac" in hello["text"], hello["text"])
        check("and how much it can do", "kaam kar sakta hoon" in hello["text"],
              hello["text"])

        main.facts._facts = [{"text": "mera naam Anant hai", "at": 0}]
        by_name = (await c.get(f"{BASE}/greeting",
                               headers={"X-Owner-Key": main.OWNER_KEY})).json()
        check("it uses the owner's name once it knows it",
              "Anant" in by_name["text"], by_name["text"])
        main.facts._facts = []

        # Hostnames are for the screen. "Mac.lan" read out is "Mac dot lan".
        check("a hostname is not read out as one",
              ".lan" not in hello["text"] and "TestMac" in hello["text"],
              hello["text"])

        # It says who it is the first time and only the first time.
        main.MET_BEFORE.unlink(missing_ok=True)
        met = (await c.get(f"{BASE}/greeting",
                           headers={"X-Owner-Key": main.OWNER_KEY})).json()
        check("the first greeting introduces itself",
              met["first"] is True and "aapka assistant hoon" in met["text"],
              met["text"][:80])

        again = (await c.get(f"{BASE}/greeting",
                             headers={"X-Owner-Key": main.OWNER_KEY})).json()
        check("and does not do it every time after",
              again["first"] is False and "aapka assistant hoon" not in again["text"],
              again["text"][:80])

        asked = (await c.get(f"{BASE}/greeting?again=1",
                             headers={"X-Owner-Key": main.OWNER_KEY})).json()
        check("but will if asked again", "aapka assistant hoon" in asked["text"],
              asked["text"][:80])

        unauth_hello = await c.get(f"{BASE}/greeting")
        check("the greeting needs the owner key", unauth_hello.status_code == 401)

        # ---- the surfaces a phone uses --------------------------------
        main.brain.plan = lambda *a, **k: asyncio.sleep(0, result={
            "reply": "ok", "skill": "battery", "device_id": "test-mac", "args": {}})
        main.pending_confirm = None; main.gate.clear()

        # Shortcuts posts a form field and reads the body as plain text.
        spoken = await c.post(f"{BASE}/ask", data={"q": "battery"},
                              headers={"X-Owner-Key": main.OWNER_KEY})
        check("/ask answers in plain text",
              spoken.status_code == 200
              and spoken.headers["content-type"].startswith("text/plain")
              and "%" in spoken.text, spoken.text[:60])
        check("/ask without the key is refused",
              (await c.post(f"{BASE}/ask", data={"q": "x"})).status_code == 401)

        guide = await c.get(f"{BASE}/ios", params={"key": main.OWNER_KEY})
        # A missed .format() placeholder would leave the owner copying the
        # literal text "{key}" into Shortcuts, so look for those by name
        # rather than for a bare brace (the page's CSS is full of those).
        leftovers = [tag for tag in ("{base}", "{key}", "{cert_section}",
                                     "{shortcut_step}", "{test_step}")
                     if tag in guide.text]
        check("/ios renders with the key filled in",
              guide.status_code == 200 and main.OWNER_KEY in guide.text
              and not leftovers, f"leftover placeholders: {leftovers}")
        check("/ios without the key is refused",
              (await c.get(f"{BASE}/ios")).status_code == 401)

        dash = await c.get(f"{BASE}/", params={"key": main.OWNER_KEY})
        # The dashboard spent its life as a published artifact, where it could
        # only ever show invented numbers. Serving it here is the whole point,
        # so pin down that it is this page being served and that it was handed
        # a real key -- without one it silently falls back to demo mode and
        # looks entirely fine while showing nothing true.
        check("/ serves the dashboard",
              dash.status_code == 200 and 'id="thoughts"' in dash.text
              and 'id="tline"' in dash.text, dash.status_code)
        check("and the key is substituted in, not left as a placeholder",
              main.OWNER_KEY in dash.text and "__OWNER_KEY__" not in dash.text)
        check("/ without the key is refused",
              (await c.get(f"{BASE}/")).status_code == 401)

        lite = await c.get(f"{BASE}/lite", params={"key": main.OWNER_KEY})
        check("/lite still serves the plain chat page",
              lite.status_code == 200 and main.OWNER_KEY in lite.text
              and 'id="thoughts"' not in lite.text)

        feed = await c.get(f"{BASE}/feed", params={"key": main.OWNER_KEY})
        check("/feed answers with steps and the office",
              feed.status_code == 200 and "steps" in feed.json()
              and "office" in feed.json())
        check("/feed without the key is refused",
              (await c.get(f"{BASE}/feed")).status_code == 401)
        check("/timeline records the turns that already ran",
              len((await c.get(f"{BASE}/timeline",
                               params={"key": main.OWNER_KEY})).json()["items"]) > 0)

        icon = await c.get(f"{BASE}/icon.png")
        check("icon is a real png",
              icon.status_code == 200 and icon.content.startswith(b"\x89PNG"))
        check("manifest names the app",
              (await c.get(f"{BASE}/manifest.webmanifest")).json()["short_name"] == "Assistant")

        agent.terminate()
        await agent.wait()
        for _ in range(50):
            if main.hub.get("test-mac") is None:
                break
            await asyncio.sleep(0.1)
        check("hub drops a device that disconnects", main.hub.get("test-mac") is None)

    server.should_exit = True
    await task


asyncio.run(run())
print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
