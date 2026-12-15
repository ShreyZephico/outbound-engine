"""Small text helpers for email bodies (HTML <-> plain text, quoted-history removal)."""
from __future__ import annotations

import html as htmllib
import re

_QUOTE_MARKERS = [
    re.compile(r"^On .{0,200}wrote:\s*$", re.M | re.S),
    re.compile(r"^-{2,}\s*Original Message\s*-{2,}", re.M | re.I),
    re.compile(r"^From:\s.+$", re.M),
    re.compile(r"^>.*$", re.M),
]


def html_to_text(h: str) -> str:
    h = re.sub(r"(?is)<(script|style).*?</\1>", "", h)
    h = re.sub(r"(?i)<br\s*/?>|</p>|</div>", "\n", h)
    h = re.sub(r"<[^>]+>", "", h)
    return re.sub(r"\n{3,}", "\n\n", htmllib.unescape(h)).strip()


def strip_quoted(text: str) -> str:
    """Drop quoted history so Claude sees only what this person actually wrote."""
    cut = len(text)
    for rx in _QUOTE_MARKERS[:3]:
        m = rx.search(text)
        if m:
            cut = min(cut, m.start())
    text = text[:cut]
    text = _QUOTE_MARKERS[3].sub("", text)
    return text.strip()


def text_to_html(text: str) -> str:
    paras = [p.strip() for p in re.split(r"\n\s*\n", text.strip()) if p.strip()]
    return "<br><br>".join(htmllib.escape(p).replace("\n", "<br>") for p in paras)


def base_email(email: str) -> str:
    """ram+vishal@x.com -> ram@x.com. Plus-addressing lets several test leads share one real mailbox."""
    local, _, domain = (email or "").strip().lower().partition("@")
    return f"{local.split('+', 1)[0]}@{domain}"


_ADDR = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")


def parse_cc(raw: str, exclude: tuple[str, ...] = ()) -> list[str]:
    """'a@x.com, b@y.com' -> ['a@x.com', 'b@y.com']. Commas, semicolons, spaces and new lines all separate."""
    out: list[str] = []
    for part in re.split(r"[,;\s]+", raw or ""):
        part = part.strip().lower()
        if not part:
            continue
        if not _ADDR.match(part):
            raise ValueError(f"'{part}' is not a valid email address for CC.")
        if part not in out and part not in {e.lower() for e in exclude}:
            out.append(part)
    if len(out) > 10:
        raise ValueError("At most 10 CC addresses.")
    return out
