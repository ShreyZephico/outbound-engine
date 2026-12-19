"""Zoho Mail API client (OAuth2 refresh-token flow, India/.com/.eu data centers).

Endpoints used
  POST accounts.zoho.<dc>/oauth/v2/token                       refresh the 1-hour access token
  GET  mail.zoho.<dc>/api/accounts                              find the accountId
  POST /api/accounts/{id}/messages                              send an email
  POST /api/accounts/{id}/messages/{messageId}                  reply inside an existing thread
  GET  /api/accounts/{id}/folders                               find the Inbox folder id
  GET  /api/accounts/{id}/messages/view?folderId=..             list inbox messages (newest first)
  GET  /api/accounts/{id}/folders/{fid}/messages/{mid}/content  read one message body

Scopes needed: ZohoMail.messages.ALL, ZohoMail.accounts.READ, ZohoMail.folders.READ
"""
from __future__ import annotations

import logging
import time
from typing import Any

import httpx

from .http import ApiError, HttpClient
from ..textutil import html_to_text, strip_quoted, text_to_html

log = logging.getLogger("outbound.zoho")

_TLD = {"in": "in", "com": "com", "eu": "eu", "au": "com.au", "jp": "jp", "ca": "zohocloud.ca"}


class ZohoMailClient:
    def __init__(self, *, client_id: str, client_secret: str, refresh_token: str, from_email: str,
                 dc: str = "in", transport: httpx.BaseTransport | None = None, sleep=None, now=time.time,
                 timeout: float = 20.0, max_retries: int = 3):
        tld = _TLD.get(dc.lower(), dc.lower())
        self.accounts_url = f"https://accounts.zoho.{tld}"
        self.from_email = from_email
        self._cred = {"client_id": client_id, "client_secret": client_secret, "refresh_token": refresh_token}
        self._now = now
        self._token: str | None = None
        self._token_exp = 0.0
        self._account_id: str | None = None
        self._inbox_id: str | None = None
        # short timeouts + few retries: a slow Zoho must never hold the scheduler thread for minutes
        kw: dict[str, Any] = {"transport": transport, "timeout": timeout, "max_retries": max_retries}
        if sleep:
            kw["sleep"] = sleep
        self.auth = HttpClient("zoho-auth", self.accounts_url, {}, **kw)
        self.http = HttpClient("zoho-mail", f"https://mail.zoho.{tld}", {}, **kw)

    # ----------------------------------------------------------------- auth
    def _access_token(self) -> str:
        if self._token and self._now() < self._token_exp - 60:
            return self._token
        res = self.auth.post("/oauth/v2/token", data={**self._cred, "grant_type": "refresh_token"})
        if "access_token" not in res:
            raise ApiError("zoho-auth", 400, str(res.get("error", "no access_token returned")), "/oauth/v2/token")
        self._token = res["access_token"]
        self._token_exp = self._now() + float(res.get("expires_in", 3600))
        return self._token

    def _call(self, method: str, path: str, *, idempotent: bool = True, **kw: Any) -> Any:
        headers = {"Authorization": f"Zoho-oauthtoken {self._access_token()}", "Accept": "application/json"}
        return self.http.request(method, path, headers=headers, idempotent=idempotent, **kw)

    # ------------------------------------------------------------- accounts
    @property
    def account_id(self) -> str:
        if not self._account_id:
            data = self._call("GET", "/api/accounts").get("data") or []
            if not data:
                raise ApiError("zoho-mail", 404, "no Zoho Mail account found for this token", "/api/accounts")
            mine = next((a for a in data if self.from_email.lower() in
                         [str(x.get("emailAddress") or "").lower() for x in a.get("emailAddress", [])
                          if isinstance(x, dict)] + [str(a.get("primaryEmailAddress") or "").lower()]), data[0])
            self._account_id = str(mine["accountId"])
        return self._account_id

    @property
    def inbox_id(self) -> str:
        if not self._inbox_id:
            folders = self._call("GET", f"/api/accounts/{self.account_id}/folders").get("data") or []
            inbox = next((f for f in folders if str(f.get("folderType", "")).lower() == "inbox"), None)
            if not inbox:
                raise ApiError("zoho-mail", 404, "Inbox folder not found", "/folders")
            self._inbox_id = str(inbox["folderId"])
        return self._inbox_id

    # ----------------------------------------------------------------- send
    def send(self, *, to: str, subject: str, text: str, html: bool = True, cc: str | None = None) -> dict:
        body: dict[str, Any] = {
            "fromAddress": self.from_email, "toAddress": to, "subject": subject,
            "content": text_to_html(text) if html else text,
            "mailFormat": "html" if html else "plaintext",
            "askReceipt": "no",
        }
        if cc:
            body["ccAddress"] = cc
        res = self._call("POST", f"/api/accounts/{self.account_id}/messages", json=body, idempotent=False)
        data = res.get("data") or {}
        return {"message_id": str(data.get("messageId") or ""), "raw": res}

    def reply(self, *, reply_to: str | None, to: str, subject: str, text: str, html: bool = True,
              cc: str | None = None) -> dict:
        """Reply inside the thread of message `reply_to`; falls back to a plain send if Zoho refuses."""
        if not reply_to:
            return self.send(to=to, subject=subject, text=text, html=html, cc=cc)
        body: dict[str, Any] = {
            "action": "reply", "fromAddress": self.from_email, "toAddress": to, "subject": subject,
            "content": text_to_html(text) if html else text,
            "mailFormat": "html" if html else "plaintext", "askReceipt": "no",
        }
        if cc:
            body["ccAddress"] = cc
        try:
            res = self._call("POST", f"/api/accounts/{self.account_id}/messages/{reply_to}", json=body,
                             idempotent=False)
        except ApiError as e:
            if e.status not in (400, 404):
                raise
            log.warning("threaded reply refused (%s); sending as a new message with the same subject", e.status)
            return self.send(to=to, subject=subject, text=text, html=html, cc=cc)
        data = res.get("data") or {}
        return {"message_id": str(data.get("messageId") or ""), "raw": res}

    # ---------------------------------------------------------------- inbox
    def list_inbox(self, limit: int = 50, start: int = 1) -> list[dict]:
        res = self._call("GET", f"/api/accounts/{self.account_id}/messages/view",
                         params={"folderId": self.inbox_id, "limit": limit, "start": start,
                                 "sortBy": "date", "sortorder": "false"})
        out = []
        for m in res.get("data") or []:
            out.append({
                "id": str(m.get("messageId")),
                "folder_id": str(m.get("folderId") or self.inbox_id),
                "from": str(m.get("fromAddress") or "").lower(),
                "subject": m.get("subject") or "",
                "received_ms": int(m.get("receivedTime") or 0),
                "summary": m.get("summary") or "",
                "thread_id": str(m.get("threadId") or ""),
            })
        return out

    def get_raw(self, folder_id: str, message_id: str) -> str:
        res = self._call("GET", f"/api/accounts/{self.account_id}/folders/{folder_id}/messages/{message_id}/content")
        return html_to_text((res.get("data") or {}).get("content") or "")

    def get_text(self, folder_id: str, message_id: str) -> str:
        """What the sender actually wrote, without the quoted history."""
        return strip_quoted(self.get_raw(folder_id, message_id))
