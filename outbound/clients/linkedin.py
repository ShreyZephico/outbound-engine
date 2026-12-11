"""LinkedIn signal providers.

Rule: never automate your own LinkedIn account / li_at cookie. Signals come from a third-party
data provider that runs its own infrastructure. Proxycurl (named in v1 of the design) shut down
in 2025, so the default pluggable provider here is Apify (any LinkedIn profile/posts actor).
Output schemas differ between actors, so `_normalize_*` is deliberately tolerant.
"""
from __future__ import annotations

import logging
from typing import Any, Protocol

import httpx

from .http import ApiError, HttpClient

log = logging.getLogger("outbound.linkedin")


class SignalProvider(Protocol):
    def fetch(self, linkedin_url: str) -> dict[str, Any]: ...


def _first(d: dict, *keys: str) -> Any:
    for k in keys:
        v = d.get(k)
        if v:
            return v
    return None


def _post_text(p: dict) -> str | None:
    t = _first(p, "text", "content", "commentary", "postText", "post_text", "description")
    if isinstance(t, dict):
        t = _first(t, "text", "content")
    return str(t).strip()[:1200] if t else None


def _normalize_profile(items: list[dict]) -> dict[str, Any]:
    if not items:
        return {}
    p = items[0]
    out = {
        "headline": _first(p, "headline", "occupation", "title"),
        "about": (_first(p, "about", "summary", "description") or "")[:1500] or None,
        "recent_posts": [],
    }
    for key in ("posts", "recentPosts", "activity", "recent_posts"):
        if isinstance(p.get(key), list):
            out["recent_posts"] = _normalize_posts(p[key])
            break
    return out


def _normalize_posts(items: list[dict]) -> list[dict]:
    posts = []
    for it in items:
        if not isinstance(it, dict):
            continue
        txt = _post_text(it)
        if not txt:
            continue
        date = _first(it, "postedAt", "posted_at", "date", "postedDate", "time", "publishedAt")
        if isinstance(date, dict):
            date = _first(date, "date", "timestamp")
        reshare = bool(_first(it, "isRepost", "is_repost", "reshared"))
        posts.append({"text": txt, "date": str(date) if date else None, "is_repost": reshare})
        if len(posts) >= 3:
            break
    return posts


class NoSignals:
    def fetch(self, linkedin_url: str) -> dict[str, Any]:
        return {}


class ApifySignals:
    def __init__(self, token: str, profile_actor: str, posts_actor: str, input_fn,
                 transport: httpx.BaseTransport | None = None):
        self.http = HttpClient("apify", "https://api.apify.com/v2",
                               {"Authorization": f"Bearer {token}"}, timeout=180, max_retries=2,
                               transport=transport)
        self.profile_actor, self.posts_actor, self.input_fn = profile_actor, posts_actor, input_fn

    def _run(self, actor: str, payload: dict) -> list[dict]:
        data = self.http.post(f"/acts/{actor}/run-sync-get-dataset-items", params={"timeout": 150}, json=payload)
        return data if isinstance(data, list) else data.get("items", [])

    def fetch(self, linkedin_url: str) -> dict[str, Any]:
        out: dict[str, Any] = {}
        try:
            if self.profile_actor:
                out = _normalize_profile(self._run(self.profile_actor, self.input_fn("profile", linkedin_url)))
            if self.posts_actor and not out.get("recent_posts"):
                out["recent_posts"] = _normalize_posts(self._run(self.posts_actor, self.input_fn("posts", linkedin_url)))
        except ApiError as e:
            log.warning("LinkedIn signal fetch failed for %s (continuing without): %s", linkedin_url, e)
        return {k: v for k, v in out.items() if v}

    def health(self) -> dict:
        return self.http.get("/users/me")
