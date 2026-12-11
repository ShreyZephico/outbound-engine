"""Company knowledge base for answering prospect questions.

Small KBs (the common case: a few pages of product/pricing/FAQ) are passed to Claude whole — that beats
any retrieval. Larger KBs fall back to BM25 over paragraph chunks; no vector DB to run or pay for."""
from __future__ import annotations

import math
import re
from collections import Counter
from pathlib import Path

_TOK = re.compile(r"[a-z0-9]{2,}")
STOP = set("the and for are you your with that this from have has was were will can our not but how what "
           "when which who does into about they them their there then than also just any all its it's".split())


def _tokens(s: str) -> list[str]:
    return [t for t in _TOK.findall(s.lower()) if t not in STOP]


class KnowledgeBase:
    def __init__(self, kb_dir: Path, whole_kb_max_chars: int = 15000):
        self.chunks: list[tuple[str, str]] = []  # (source, text)
        self.whole_max = whole_kb_max_chars
        if kb_dir.exists():
            for p in sorted(kb_dir.glob("**/*")):
                if p.suffix.lower() in {".md", ".txt"} and p.is_file():
                    self._add(p.name, p.read_text(encoding="utf-8", errors="ignore"))
        self._index()

    def _add(self, source: str, text: str) -> None:
        section = ""
        buf: list[str] = []
        for block in re.split(r"\n\s*\n", text):
            b = block.strip()
            if not b:
                continue
            if b.startswith("#"):
                if buf:
                    self.chunks.append((source, (section + "\n" + "\n\n".join(buf)).strip()))
                    buf = []
                section = b.splitlines()[0]
                rest = "\n".join(b.splitlines()[1:]).strip()
                if rest:
                    buf.append(rest)
                continue
            buf.append(b)
            if sum(len(x) for x in buf) > 700:
                self.chunks.append((source, (section + "\n" + "\n\n".join(buf)).strip()))
                buf = []
        if buf:
            self.chunks.append((source, (section + "\n" + "\n\n".join(buf)).strip()))

    def _index(self) -> None:
        self.docs = [_tokens(t) for _, t in self.chunks]
        self.avgdl = (sum(len(d) for d in self.docs) / len(self.docs)) if self.docs else 0
        df: Counter[str] = Counter()
        for d in self.docs:
            df.update(set(d))
        n = len(self.docs)
        self.idf = {t: math.log(1 + (n - f + 0.5) / (f + 0.5)) for t, f in df.items()}

    @property
    def total_chars(self) -> int:
        return sum(len(t) for _, t in self.chunks)

    def search(self, query: str, k: int = 6) -> list[tuple[float, str, str]]:
        q = _tokens(query)
        scored = []
        for i, d in enumerate(self.docs):
            tf = Counter(d)
            s = 0.0
            for t in q:
                if t in tf:
                    f = tf[t]
                    s += self.idf.get(t, 0) * f * 2.2 / (f + 1.2 * (0.25 + 0.75 * len(d) / (self.avgdl or 1)))
            if s > 0:
                scored.append((s, self.chunks[i][0], self.chunks[i][1]))
        return sorted(scored, reverse=True)[:k]

    def context_for(self, query: str) -> str:
        if not self.chunks:
            return "(knowledge base is empty — escalate every question)"
        if self.total_chars <= self.whole_max:
            return "\n\n".join(f"[{src}]\n{txt}" for src, txt in self.chunks)
        hits = self.search(query)
        return "\n\n".join(f"[{src}]\n{txt}" for _, src, txt in hits) or "(no relevant knowledge found)"
