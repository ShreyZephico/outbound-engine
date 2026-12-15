"""In-memory stand-ins for Apollo, Zoho Mail and LinkedIn with the same method signatures as the real
clients. Power `outbound demo`, MOCK_MODE=true and the test-suite. All companies are fictional."""
from __future__ import annotations

import itertools
from typing import Any

_COMPANIES = [
    # name, industry, employees, funding, demo_score, has_posts
    ("Northwind Freight", "logistics software", 85, "Series A", 9, True),
    ("Bluepine Health", "healthtech", 140, "Series B", 8, True),
    ("Quillstack", "developer tools", 32, "Seed", 7, False),
    ("Harbor & Vale", "consulting", 12, None, 3, False),
    ("Orbitly", "B2B SaaS", 60, "Series A", 8, True),
    ("Cedarline Payroll", "HR software", 210, "Series C", 6, False),
    ("Tessellate AI", "AI infrastructure", 45, "Seed", 9, True),
    ("Marigold Retail", "retail", 900, None, 2, False),
    ("Fernbrook Analytics", "data analytics", 75, "Series A", 8, False),
    ("Lumen Ledger", "fintech", 120, "Series B", 7, True),
    ("Copperleaf CRM", "B2B SaaS", 55, "Series A", 9, True),
    ("Driftwood Studio", "design agency", 8, None, 2, False),
    ("Kestrel Security", "cybersecurity", 95, "Series A", 8, True),
    ("Sproutly", "edtech", 40, "Seed", 6, False),
    ("Granite Ops", "devops tooling", 70, "Series A", 8, True),
    ("Ivory Lane Legal", "legal services", 30, None, 3, False),
    ("Pinecrest Robotics", "robotics", 150, "Series B", 7, False),
    ("Saltmarsh Media", "media", 22, None, 4, False),
    ("Velvet Metrics", "B2B SaaS", 48, "Seed", 8, True),
    ("Wavecrest Energy", "climate tech", 110, "Series B", 7, True),
]
_FIRST = ["Maya", "Arjun", "Lena", "Tomas", "Grace", "Ravi", "Sofia", "Daniel", "Aisha", "Noah",
          "Elena", "Kenji", "Priya", "Omar", "Hannah", "Luca", "Zara", "Ethan", "Ines", "Felix"]
_LAST = ["Okafor", "Mehta", "Novak", "Reyes", "Lindqvist", "Iyer", "Marchetti", "Brooks", "Haddad", "Klein",
         "Petrova", "Sato", "Raman", "Farouk", "Weber", "Conti", "Malik", "Hughes", "Duarte", "Becker"]
_TITLES = ["Head of Data", "VP Engineering", "CTO", "Director of Data Engineering", "Head of Data Platform", "VP of Data"]
_TZ = ["America/New_York", "America/Chicago", "America/Los_Angeles", "Europe/London", "America/Denver"]


def _tech(score: int, emp: int) -> list[str]:
    """Stronger demo companies run a Databricks/Spark stack; weaker ones only have sales tools."""
    if score >= 7:
        return ["Databricks", "Apache Spark", "AWS", "dbt"][: 2 + emp % 3]
    return ["HubSpot", "Salesforce"][: 1 + emp % 2]


def _slug(name: str) -> str:
    return "".join(ch for ch in name.lower() if ch.isalnum())


class FakeApollo:
    def __init__(self, per_page_cap: int = 25):
        self.calls: list[tuple[str, Any]] = []
        self.per_page_cap = per_page_cap

    def search_organizations(self, filters: dict, page: int = 1, per_page: int = 25) -> list[dict]:
        self.calls.append(("orgs", page))
        per_page = min(per_page, self.per_page_cap)
        rows = _COMPANIES[(page - 1) * per_page: page * per_page]
        return [{
            "apollo_id": f"org_{_slug(n)}", "name": n, "domain": f"{_slug(n)}.example",
            "linkedin_url": f"https://www.linkedin.com/company/{_slug(n)}", "industry": ind, "employees": emp,
            "description": f"{n} builds {ind} for mid-market teams.", "keywords": [ind], "technologies": _tech(score, emp),
            "funding_stage": fund, "funding_date": "2026-09-15" if fund else None, "country": "United States",
            "_demo_score": score, "_has_posts": posts,
        } for (n, ind, emp, fund, score, posts) in rows]

    def enrich_organization(self, domain: str) -> dict:
        return {}

    def search_people(self, domain: str, person_filters: dict, per_page: int = 10) -> list[dict]:
        self.calls.append(("people", domain))
        i = sum(map(ord, domain))
        return [{"apollo_id": f"per_{domain}_{k}", "first_name": _FIRST[(i + k) % 20], "last_name": _LAST[(i + 3 * k) % 20],
                 "title": _TITLES[(i + k) % len(_TITLES)], "linkedin_url": f"https://www.linkedin.com/in/{_slug(_FIRST[(i + k) % 20])}-{domain.split('.')[0]}",
                 "seniority": "vp"} for k in range(2)]

    def enrich_person(self, apollo_id: str | None = None, **kw) -> dict | None:
        self.calls.append(("enrich", apollo_id))
        _, domain, k = apollo_id.split("_", 2)
        i = sum(map(ord, domain))
        k = int(k)
        first, last = _FIRST[(i + k) % 20], _LAST[(i + 3 * k) % 20]
        status = "unavailable" if (i % 7 == 0 and k == 0) else "verified"
        return {"apollo_id": apollo_id, "email": f"{first.lower()}@{domain}", "email_status": status,
                "first_name": first, "last_name": last, "title": _TITLES[(i + k) % len(_TITLES)],
                "headline": f"{_TITLES[(i + k) % len(_TITLES)]} at {domain.split('.')[0].title()}",
                "linkedin_url": f"https://www.linkedin.com/in/{first.lower()}-{domain.split('.')[0]}",
                "city": "Austin", "country": "United States", "time_zone": _TZ[i % len(_TZ)],
                "seniority": "vp", "employment_history": []}

    def health(self) -> dict:
        return {"is_logged_in": True, "mock": True}


class FakeSignals:
    def __init__(self, posts_for: set[str] | None = None):
        self.posts_for = posts_for

    def fetch(self, linkedin_url: str) -> dict:
        slug = linkedin_url.rstrip("/").split("/")[-1]
        company = slug.split("-", 1)[-1]
        if self.posts_for is not None and company not in self.posts_for:
            return {"headline": f"Building at {company.title()}"}
        return {"headline": f"Building at {company.title()} | ex-operator",
                "recent_posts": [{"text": f"We're moving {company.title()}'s data platform onto a Databricks lakehouse this "
                                          "quarter and are hiring senior data engineers to get the Spark pipelines over.",
                                  "date": "2026-11-20", "is_repost": False}]}


class FakeMail:
    """Same methods as ZohoMailClient, but everything stays in memory."""
    from_email = "alex@try-acme.example"

    def __init__(self):
        self.sent: list[dict] = []        # every email "sent" (cold sequence and replies)
        self.inbox: list[dict] = []       # what the poller will see
        self._ids = itertools.count(1)
        self._ms = itertools.count(1_000)  # strictly increasing received time

    def _id(self) -> str:
        return f"m{next(self._ids)}"

    def send(self, *, to: str, subject: str, text: str, html: bool = True, cc: str | None = None) -> dict:
        mid = self._id()
        self.sent.append({"id": mid, "to": to, "subject": subject, "text": text, "reply_to": None, "cc": cc})
        return {"message_id": mid}

    def reply(self, *, reply_to: str | None, to: str, subject: str, text: str, html: bool = True,
              cc: str | None = None) -> dict:
        mid = self._id()
        self.sent.append({"id": mid, "to": to, "subject": subject, "text": text, "reply_to": reply_to, "cc": cc})
        return {"message_id": mid}

    def simulate_inbound(self, email: str, text: str, subject: str | None = None, sender: str | None = None) -> dict:
        """Drop a prospect reply (or a bounce notice, with sender='mailer-daemon@...') into the fake inbox."""
        mid = self._id()
        row = {"id": mid, "folder_id": "inbox", "from": (sender or email).lower(), "subject": subject or "Re: hello",
               "received_ms": next(self._ms), "summary": text[:80], "thread_id": "", "_text": text}
        self.inbox.append(row)
        return row

    def list_inbox(self, limit: int = 50, start: int = 1) -> list[dict]:
        return [{k: v for k, v in m.items() if k != "_text"} for m in reversed(self.inbox)][:limit]

    def get_text(self, folder_id: str, message_id: str) -> str:
        from .textutil import strip_quoted
        return strip_quoted(self.get_raw(folder_id, message_id))

    def get_raw(self, folder_id: str, message_id: str) -> str:
        return next((m["_text"] for m in self.inbox if m["id"] == message_id), "")
