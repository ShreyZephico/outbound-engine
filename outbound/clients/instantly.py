"""Instantly.ai API v2 client (https://api.instantly.ai/api/v2, Bearer auth).

Endpoints used
  POST /leads                              add a lead to a campaign with custom variables
  GET  /campaigns/{id}                     read campaign settings (doctor)
  GET  /campaigns/analytics                sent / bounced / unsubscribed / replies / leads counts
  POST /campaigns/{id}/pause               circuit breaker
  GET  /emails                             thread hydration for a lead
  POST /emails/reply                       reply inside an existing thread
  POST /block-lists-entries                hard-no / unsubscribe suppression
  POST /leads/update-interest-status       keep Instantly's lead status in sync (best effort)
"""
from __future__ import annotations

import html as htmllib
import logging
import re
from typing import Any

import httpx

from .http import ApiError, HttpClient

log = logging.getLogger("outbound.instantly")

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


class InstantlyClient:
    def __init__(self, api_key: str, blocklist_path: str = "/block-lists-entries",
                 transport: httpx.BaseTransport | None = None, sleep=None):
        kw = {"transport": transport}
        if sleep:
            kw["sleep"] = sleep
        self.http = HttpClient("instantly", "https://api.instantly.ai/api/v2",
                               {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}, **kw)
        self.blocklist_path = blocklist_path

    # --------------------------------------------------------------- leads
    def add_lead(self, campaign_id: str, *, email: str, first_name: str | None, last_name: str | None,
                 company_name: str | None, website: str | None, personalization: str | None,
                 custom_variables: dict[str, str | int | float | bool | None]) -> dict:
        body = {
            "campaign": campaign_id,
            "email": email,
            "first_name": first_name,
            "last_name": last_name,
            "company_name": company_name,
            "website": website,
            "personalization": personalization,
            "custom_variables": custom_variables,
            "skip_if_in_workspace": True,   # never double-mail someone already in any campaign
        }
        return self.http.post("/leads", json={k: v for k, v in body.items() if v is not None})

    def update_interest(self, lead_email: str, interest_value: int | None, campaign_id: str | None) -> None:
        """1 interested, -1 not interested, 0 out of office, -2 wrong person ... best effort."""
        try:
            body: dict[str, Any] = {"lead_email": lead_email, "interest_value": interest_value}
            if campaign_id:
                body["campaign_id"] = campaign_id
            self.http.post("/leads/update-interest-status", json=body)
        except ApiError as e:
            log.warning("interest status update failed (non-fatal): %s", e)

    def block(self, value: str) -> dict:
        return self.http.post(self.blocklist_path, json={"bl_value": value.lower()})

    # ------------------------------------------------------------ campaigns
    def get_campaign(self, campaign_id: str) -> dict:
        return self.http.get(f"/campaigns/{campaign_id}")

    def pause_campaign(self, campaign_id: str) -> dict:
        return self.http.post(f"/campaigns/{campaign_id}/pause")

    def activate_campaign(self, campaign_id: str) -> dict:
        return self.http.post(f"/campaigns/{campaign_id}/activate")

    def campaign_analytics(self, campaign_id: str, start_date: str | None = None,
                           end_date: str | None = None) -> dict:
        params: dict[str, Any] = {"id": campaign_id}
        if start_date:
            params["start_date"] = start_date
        if end_date:
            params["end_date"] = end_date
        data = self.http.get("/campaigns/analytics", params=params)
        rows = data if isinstance(data, list) else (data.get("items") or [data])
        row = next((r for r in rows if r.get("campaign_id") in (campaign_id, None)), rows[0] if rows else {})
        return {
            "leads": int(row.get("leads_count") or 0),
            "contacted": int(row.get("contacted_count") or 0),
            "sent": int(row.get("emails_sent_count") or 0),
            "bounced": int(row.get("bounced_count") or 0),
            "unsubscribed": int(row.get("unsubscribed_count") or 0),
            "replies": int(row.get("reply_count") or 0),
            "completed": int(row.get("completed_count") or 0),
            "raw": row,
        }

    # --------------------------------------------------------------- emails
    def list_emails(self, lead_email: str, campaign_id: str | None = None, limit: int = 25) -> list[dict]:
        params: dict[str, Any] = {"lead": lead_email, "limit": limit}
        if campaign_id:
            params["campaign_id"] = campaign_id
        data = self.http.get("/emails", params=params)
        items = data.get("items", data if isinstance(data, list) else [])
        out = []
        for e in items:
            body = e.get("body") or {}
            text = body.get("text") or (html_to_text(body["html"]) if body.get("html") else "")
            frm = (e.get("from_address_email") or "").lower()
            out.append({
                "id": e.get("id"),
                "at": e.get("timestamp_email") or e.get("timestamp_created"),
                "from": frm,
                "subject": e.get("subject"),
                "text": strip_quoted(text),
                "direction": "inbound" if frm == lead_email.lower() else "outbound",
                "eaccount": e.get("eaccount"),
                "thread_id": e.get("thread_id"),
            })
        out.sort(key=lambda x: x["at"] or "")
        return out

    def reply(self, *, reply_to_uuid: str, eaccount: str, subject: str, text: str,
              body_format: str = "html") -> dict:
        body = {"text": text}
        if body_format == "html":
            body["html"] = text_to_html(text)
        return self.http.post("/emails/reply", json={
            "reply_to_uuid": reply_to_uuid, "eaccount": eaccount, "subject": subject, "body": body,
        })
