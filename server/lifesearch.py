"""Finding things by what they mean, not by what they are called.

Spotlight already searches filenames and contents, and search_files already
exposes it. Both fail at the same thing: the owner remembers what a document
was ABOUT and not one word that is actually inside it. "Wo ghar wala agreement"
matches nothing, because the file says "lease" and "tenant" and "premises" and
never once says ghar.

So each file is cut into chunks, each chunk becomes a vector, and a question
becomes a vector too. Nearest wins. That is the whole idea, and it is the one
part of this project where the cloud earns its keep quietly -- embeddings cost
a fraction of a rupee for a whole folder and never need re-running until the
file changes.

The index lives beside the data, in two files: metadata as text, and the
vectors as raw float32. The vectors were JSON once. Four thousand chunks came
to ninety megabytes and took eleven seconds to load, which is why they are not
JSON any more.
"""

import array
import json
import logging
import math
import os
import time
from pathlib import Path

from . import config, feed
from .gpt import GPT, Unavailable

log = logging.getLogger("lifesearch")

META_FILE = config.DATA_DIR / "lifesearch.meta.jsonl"
VEC_FILE = config.DATA_DIR / "lifesearch.vec"

# Short enough that a hit points at a paragraph rather than a whole document,
# long enough that the paragraph still makes sense on its own.
DIMS = 512
CHUNK_CHARS = 1200
CHUNK_OVERLAP = 200
MAX_FILE_BYTES = 2_000_000
MAX_CHUNKS_PER_FILE = 40
EMBED_BATCH = 64

# Where a personal document plausibly lives. Deliberately not the whole home
# folder: ~/Library alone is a hundred thousand files nobody ever means.
DEFAULT_ROOTS = ["Documents", "Desktop", "Downloads", "Notes"]

TEXT_SUFFIXES = {".txt", ".md", ".markdown", ".rtf", ".csv", ".json", ".yaml",
                 ".yml", ".py", ".js", ".ts", ".html", ".css", ".sh", ".log",
                 ".org", ".tex"}

SKIP_DIRS = {"node_modules", ".git", "venv", ".venv", "__pycache__", "build",
             "dist", ".next", "Library", "site-packages", ".cache"}


def _chunks(text: str) -> list[str]:
    """Overlapping windows, so a sentence split across a boundary still matches."""
    body = " ".join(text.split())
    if len(body) <= CHUNK_CHARS:
        return [body] if body else []
    out, start = [], 0
    while start < len(body) and len(out) < MAX_CHUNKS_PER_FILE:
        out.append(body[start:start + CHUNK_CHARS])
        start += CHUNK_CHARS - CHUNK_OVERLAP
    return out


def _read(path: Path) -> str:
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            return ""
        return path.read_text(errors="ignore")
    except OSError:
        return ""


def _normalise(vector: list[float]) -> list[float]:
    """Unit length at write time, so searching is a dot product and nothing more."""
    length = math.sqrt(sum(v * v for v in vector)) or 1.0
    return [v / length for v in vector]


class LifeSearch:
    def __init__(self, gpt: GPT):
        self.gpt = gpt
        self.meta: list[dict] = []
        self.vectors = array.array("f")
        self.indexing = False
        self._load()

    def available(self) -> bool:
        return self.gpt.available()

    def size(self) -> int:
        return len(self.meta)

    # ---- disk -----------------------------------------------------------

    def _load(self) -> None:
        if not (META_FILE.exists() and VEC_FILE.exists()):
            return
        try:
            self.meta = [json.loads(line) for line in
                         META_FILE.read_text().splitlines() if line.strip()]
            self.vectors = array.array("f")
            with open(VEC_FILE, "rb") as handle:
                self.vectors.frombytes(handle.read())
        except (OSError, ValueError) as exc:
            log.warning("index unreadable (%s) -- starting empty", exc)
            self.meta, self.vectors = [], array.array("f")
            return
        # A half-written index is worse than none: every search after the
        # truncation point would read another chunk's vector as this one's.
        if len(self.vectors) != len(self.meta) * DIMS:
            log.warning("index is inconsistent -- discarding it")
            self.meta, self.vectors = [], array.array("f")
            return
        log.info("life index: %d chunks", len(self.meta))

    def _save(self) -> None:
        META_FILE.write_text("\n".join(json.dumps(m) for m in self.meta))
        with open(VEC_FILE, "wb") as handle:
            handle.write(self.vectors.tobytes())

    # ---- building -------------------------------------------------------

    def _walk(self, roots: list[str]) -> list[Path]:
        found: list[Path] = []
        home = Path.home()
        for name in roots:
            root = Path(name).expanduser()
            if not root.is_absolute():
                root = home / name
            if not root.is_dir():
                continue
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames
                               if d not in SKIP_DIRS and not d.startswith(".")]
                for filename in filenames:
                    path = Path(dirpath) / filename
                    if path.suffix.lower() in TEXT_SUFFIXES:
                        found.append(path)
        return found

    async def build(self, roots: list[str] | None = None,
                    limit: int = 1500) -> str:
        """Index (or re-index) the owner's documents.

        Files whose mtime has not moved keep the vectors they already have.
        Re-embedding an unchanged folder is pure waste, and the second run of
        this over Documents used to cost as much as the first.
        """
        if not self.gpt.available():
            raise Unavailable("Life search ke liye OpenAI key chahiye.")
        if self.indexing:
            return "Index already ban raha hai, thoda ruko."

        self.indexing = True
        started = time.time()
        try:
            files = self._walk(roots or DEFAULT_ROOTS)[:limit]
            known = {(m["path"], m["mtime"]) for m in self.meta}
            fresh = [p for p in files
                     if (str(p), int(p.stat().st_mtime)) not in known]
            feed.note(f"{len(fresh)} nayi files index kar raha hoon", kind="think")
            log.info("indexing: %d files seen, %d changed", len(files), len(fresh))

            # What survives is everything still on disk and still unchanged;
            # a file that was edited has its old chunks dropped before the new
            # ones go in, or the search returns yesterday's paragraph.
            alive = {str(p) for p in files}
            changed = {str(p) for p in fresh}
            self._keep(lambda m: m["path"] in alive and m["path"] not in changed)

            pending: list[dict] = []
            for path in fresh:
                text = _read(path)
                for index, chunk in enumerate(_chunks(text)):
                    pending.append({"path": str(path), "name": path.name,
                                    "mtime": int(path.stat().st_mtime),
                                    "chunk": index, "text": chunk})

            for start in range(0, len(pending), EMBED_BATCH):
                batch = pending[start:start + EMBED_BATCH]
                vectors = await self.gpt.embed([b["text"] for b in batch],
                                               dimensions=DIMS)
                for entry, vector in zip(batch, vectors):
                    if len(vector) != DIMS:
                        continue
                    self.meta.append(entry)
                    self.vectors.extend(_normalise(vector))

            self._save()
            took = round(time.time() - started)
            return (f"Index taiyaar: {len(files)} files dekhi, {len(pending)} "
                    f"naye tukde jode. Kul {len(self.meta)} chunks, {took}s lage.")
        finally:
            self.indexing = False

    def _keep(self, predicate) -> None:
        """Filter metadata and its vectors together, or they drift apart."""
        kept_meta: list[dict] = []
        kept_vectors = array.array("f")
        for position, entry in enumerate(self.meta):
            if predicate(entry):
                kept_meta.append(entry)
                kept_vectors.extend(
                    self.vectors[position * DIMS:(position + 1) * DIMS])
        self.meta, self.vectors = kept_meta, kept_vectors

    # ---- searching ------------------------------------------------------

    async def search(self, query: str, top: int = 5) -> list[dict]:
        if not self.meta:
            return []
        vectors = await self.gpt.embed([query], dimensions=DIMS)
        if not vectors or len(vectors[0]) != DIMS:
            return []
        probe = _normalise(vectors[0])

        scored: list[tuple[float, int]] = []
        for position in range(len(self.meta)):
            base = position * DIMS
            score = 0.0
            for offset in range(DIMS):
                score += probe[offset] * self.vectors[base + offset]
            scored.append((score, position))
        scored.sort(reverse=True)

        # One hit per file. Three chunks of the same lease is one answer
        # wearing three hats, and it crowds out the second-best document.
        seen: set[str] = set()
        results: list[dict] = []
        for score, position in scored:
            entry = self.meta[position]
            if entry["path"] in seen:
                continue
            seen.add(entry["path"])
            results.append({**entry, "score": round(score, 3)})
            if len(results) >= top:
                break
        return results

    async def ask(self, question: str) -> str:
        """Search, then answer from what was found."""
        if not self.gpt.available():
            raise Unavailable("Life search ke liye OpenAI key chahiye.")
        if not self.meta:
            return ("Abhi kuch index nahi hua hai. Ek baar bolo \"apni files "
                    "index karo\" -- Documents, Desktop aur Downloads padh lunga.")

        hits = await self.search(question)
        if not hits:
            return "Aapki files mein iske baare mein kuch nahi mila."

        sources = "\n\n".join(
            f"[{i}] {h['name']}  ({h['path']})\n{h['text'][:900]}"
            for i, h in enumerate(hits, 1))
        return await self.gpt.say([
            {"role": "system", "content":
                "You answer from the owner's own files and nothing else. Say "
                "what the files say, then name the file it came from on its own "
                "line as 'File: <full path>'. If the excerpts do not actually "
                "answer the question, say so and name the closest file instead "
                "of stretching. Hinglish -- Hindi words in English letters, "
                "never Devanagari, never plain English. Address them as 'aap'."},
            {"role": "user", "content": f"Sawaal: {question}\n\nUnki files se:\n{sources}"},
        ], tier="fast", max_tokens=600)  # synthesis from excerpts: fast tier
