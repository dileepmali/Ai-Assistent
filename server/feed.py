"""What the assistant is doing right now, and what it did today.

The dashboard has two empty columns either side of the orb, and until now
there was nothing to put in them: a request arrived, disappeared into the
server for four seconds, and came back as one line. That was survivable when
every request was one skill. It is not survivable once a mission runs twenty
steps -- the owner is entitled to see which one it is on.

Two lists, both in memory, both deliberately short. Nothing here is worth a
database: a step from an hour ago is history, and history already lives in the
conversation. The page polls this rather than holding a socket open, for the
same reason alerts are polled -- a step that shows up half a second late is
still the step.
"""

import itertools
import logging
import time

log = logging.getLogger("feed")

# The live column: what is happening this second.
STREAM_KEEP = 40
# The right column: one entry per finished request, not per step.
TIMELINE_KEEP = 30

_ids = itertools.count(1)
_stream: list[dict] = []
_timeline: list[dict] = []


def note(text: str, kind: str = "step", actor: str = "jarvis") -> dict:
    """Say what is happening, one short line.

    `kind` is what the page colours by -- think, act, done, fail -- and `actor`
    is who is speaking, which matters once the office has four agents working
    at once and their steps interleave in one list.
    """
    # A retried or double-sent request used to stack identical "Suna: ..."
    # lines in the thought stream. Same line inside ten seconds is the
    # same event, not a new one.
    now = time.time()
    for old in reversed(_stream[-6:]):
        if old["text"] == text[:200] and old["kind"] == kind \
                and now - old["at"] < 10:
            old["at"] = now
            return old
    entry = {"id": next(_ids), "text": text[:200], "kind": kind,
             "actor": actor, "at": now}
    _stream.append(entry)
    del _stream[:-STREAM_KEEP]
    log.info("[%s] %s", actor, text[:120])
    return entry


def finished(what: str, outcome: str = "", ok: bool = True) -> dict:
    """Record one completed request for the timeline."""
    now = time.time()
    for old in reversed(_timeline[-4:]):
        if old["what"] == what[:120] and now - old["at"] < 15:
            old.update(outcome=outcome[:200], ok=ok, at=now)
            return old
    entry = {"id": next(_ids), "what": what[:120], "outcome": outcome[:200],
             "ok": ok, "at": now}
    _timeline.append(entry)
    del _timeline[:-TIMELINE_KEEP]
    return entry


def stream(since: int = 0) -> list[dict]:
    return [e for e in _stream if e["id"] > since]


def timeline(limit: int = TIMELINE_KEEP) -> list[dict]:
    return list(reversed(_timeline[-limit:]))


def clear() -> None:
    """Wipe the live column. The timeline is history and survives."""
    _stream.clear()
