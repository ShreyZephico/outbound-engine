"""Apollo.io REST client (https://api.apollo.io/api/v1).

Endpoints used
  POST /mixed_companies/search      organisation search (no credits)
  POST /mixed_people/api_search     people search (no emails returned; falls back to /mixed_people/search)
  POST /people/match                enrichment -> reveals email + email_status (costs credits)
  GET  /organizations/enrich        optional company enrichment (costs credits)
  GET  /auth/health                 key check
"""
from __future__ import annotations

import logging
import re
from typing import Any

import httpx

from .http import ApiError, HttpClient

log = logging.getLogger("outbound.apollo")


def normalize_domain(value: str | None) -> str | None:
    if not value:
        return None
    v = value.strip().lower()
    v = re.sub(r"^https?://", "", v)
    v = v.split("/")[0].split("?")[0]
    if v.startswith("www."):
        v = v[4:]
    return v or None


class ApolloClient:
    def __init__(self, api_key: str, people_search_path: str = "/mixed_people/api_search",
                 transport: httpx.BaseTransport | None = None, sleep=None):
        kw = {"transport": transport}
        if sleep:
            kw["sleep"] = sleep
        self.http = HttpClient(
            "apollo", "https://api.apollo.io/api/v1",
            {"X-Api-Key": api_key, "Content-Type": "application/json", "Cache-Control": "no-cache",
             "accept": "application/json"},
            **kw,
        )
        self.people_search_path = people_search_path

    # ---------------------------------------------------------------- orgs
    def search_organizations(self, filters: dict[str, Any], page: int = 1, per_page: int = 25) -> list[dict]:
        body = {**filters, "page": page, "per_page": per_page}
        data = self.http.post("/mixed_companies/search", json=body)
        orgs = (data.get("organizations") or []) + (data.get("accounts") or [])
        out = []
        for o in orgs:
            domain = normalize_domain(o.get("primary_domain") or o.get("website_url") or o.get("domain"))
            if not domain:
                continue
            out.append({
                "apollo_id": o.get("organization_id") or o.get("id"),
                "name": o.get("name"),
                "domain": domain,
                "linkedin_url": o.get("linkedin_url"),
                "industry": o.get("industry"),
                "employees": o.get("estimated_num_employees"),
                "description": o.get("short_description") or o.get("seo_description"),
                "keywords": (o.get("keywords") or [])[:15],
                "technologies": (o.get("technology_names") or [])[:20],
                "funding_stage": o.get("latest_funding_stage"),
                "funding_date": o.get("latest_funding_round_date"),
                "founded_year": o.get("founded_year"),
                "country": o.get("country"),
                "city": o.get("city"),
            })
        return out

    def enrich_organization(self, domain: str) -> dict:
        data = self.http.get("/organizations/enrich", params={"domain": domain})
        o = data.get("organization") or {}
        return {
            "description": o.get("short_description") or o.get("seo_description"),
            "keywords": (o.get("keywords") or [])[:15],
            "technologies": (o.get("technology_names") or [])[:20],
            "funding_stage": o.get("latest_funding_stage"),
            "funding_date": o.get("latest_funding_round_date"),
            "total_funding": o.get("total_funding_printed"),
            "annual_revenue": o.get("annual_revenue_printed"),
            "employees": o.get("estimated_num_employees"),
        }

    # -------------------------------------------------------------- people
    def search_people(self, domain: str, person_filters: dict[str, Any], per_page: int = 10) -> list[dict]:
        body = {**person_filters, "q_organization_domains_list": [domain], "page": 1, "per_page": per_page}
        try:
            data = self.http.post(self.people_search_path, json=body)
        except ApiError as e:
            if e.status == 404 and self.people_search_path != "/mixed_people/search":
                log.warning("Apollo %s not found, falling back to /mixed_people/search", self.people_search_path)
                self.people_search_path = "/mixed_people/search"
                data = self.http.post(self.people_search_path, json=body)
            else:
                raise
        people = (data.get("people") or []) + (data.get("contacts") or [])
        return [{
            "apollo_id": p.get("id") or p.get("person_id"),
            "first_name": p.get("first_name"),
            "last_name": p.get("last_name") or p.get("last_name_obfuscated"),
            "title": p.get("title"),
            "linkedin_url": p.get("linkedin_url"),
            "seniority": p.get("seniority"),
        } for p in people if (p.get("id") or p.get("person_id"))]

    def enrich_person(self, apollo_id: str | None = None, *, first_name: str | None = None,
                      last_name: str | None = None, domain: str | None = None,
                      linkedin_url: str | None = None) -> dict | None:
        body: dict[str, Any] = {"reveal_personal_emails": False, "reveal_phone_number": False}
        if apollo_id:
            body["id"] = apollo_id
        for k, v in {"first_name": first_name, "last_name": last_name, "domain": domain,
                     "linkedin_url": linkedin_url}.items():
            if v:
                body[k] = v
        data = self.http.post("/people/match", json=body)
        p = data.get("person")
        if not p:
            return None
        org = p.get("organization") or {}
        return {
            "apollo_id": p.get("id"),
            "email": (p.get("email") or "").lower() or None,
            "email_status": p.get("email_status"),
            "first_name": p.get("first_name"),
            "last_name": p.get("last_name"),
            "title": p.get("title"),
            "headline": p.get("headline"),
            "linkedin_url": p.get("linkedin_url"),
            "city": p.get("city"),
            "state": p.get("state"),
            "country": p.get("country"),
            "time_zone": p.get("time_zone"),
            "seniority": p.get("seniority"),
            "departments": p.get("departments"),
            "employment_history": [
                {"title": e.get("title"), "org": e.get("organization_name"), "current": e.get("current"),
                 "start": e.get("start_date")}
                for e in (p.get("employment_history") or [])[:4]
            ],
            "org_description": org.get("short_description"),
        }

    def health(self) -> dict:
        return self.http.get("/auth/health")
