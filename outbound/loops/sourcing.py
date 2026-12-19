"""Loop A (sourcing + enrichment) and Loop B (Claude gate + copy + queueing into the email sequence)."""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from sqlalchemy import func, select

from ..copy_check import check_copy
from ..db import Company, Lead, LeadStatus, Message, Suppression
from ..engine import Engine
from .sending import queue_lead

log = logging.getLogger("outbound.sourcing")


# ------------------------------------------------------------------ helpers
def is_suppressed(session, email: str | None = None, domain: str | None = None) -> bool:
    vals = [v for v in [(email or "").lower(), (domain or "").lower()] if v]
    if email and "@" in email:
        vals.append(email.split("@", 1)[1].lower())
    if not vals:
        return False
    return session.scalar(select(func.count()).select_from(Suppression).where(Suppression.value.in_(vals))) > 0


def compute_needed(eng: Engine) -> int:
    """How many new leads to source today = target buffer - leads still waiting for their first email."""
    target = eng.s.daily_new_leads
    with eng.db.session() as s:
        ready = s.scalar(select(func.count()).select_from(Lead).where(Lead.status == LeadStatus.READY)) or 0
    if eng.s.dry_run:
        return max(0, target - ready)
    with eng.db.session() as s:  # queued leads whose first email has not gone out yet
        waiting = s.scalar(select(func.count()).select_from(Lead).where(
            Lead.status == LeadStatus.QUEUED,
            ~select(Message.id).where(Message.lead_id == Lead.id, Message.direction == "out").exists())) or 0
    return max(0, target - waiting - ready)


def build_context(lead: Lead, company: Company | None) -> dict[str, Any]:
    p = lead.person_data or {}
    c = dict(company.data) if company else {}
    c.pop("_has_posts", None)
    ctx = {
        "person": {
            "first_name": lead.first_name, "last_name": lead.last_name, "title": lead.title,
            "headline": p.get("headline"), "seniority": p.get("seniority"),
            "location": ", ".join(x for x in [p.get("city"), p.get("country")] if x) or None,
            "employment_history": p.get("employment_history") or None,
        },
        "company": {k: v for k, v in c.items() if v not in (None, [], "")},
        "linkedin": lead.signals or None,
    }
    ctx["person"] = {k: v for k, v in ctx["person"].items() if v}
    return {k: v for k, v in ctx.items() if v}


# ------------------------------------------------------------------ Loop A
def run_sourcing(eng: Engine, limit: int | None = None, *, push: bool = True, credit_factor: int = 3,
                 label: str = "Daily sourcing", enrich_orgs: bool | None = None) -> dict[str, Any]:
    """Find `limit` new leads. push=False stops at READY so a person decides; credit_factor caps how many Apollo
    email reveals (credits) one run may spend per wanted lead; enrich_orgs=False skips the paid company enrichment."""
    stats = {"needed": 0, "orgs_seen": 0, "orgs_skipped": 0, "people_enriched": 0, "leads_created": 0,
             "qualified": 0, "discarded": 0, "copy_failed": 0, "pushed": 0, "errors": 0, "unverified_skipped": 0}
    breaker = eng.db.kv_get("circuit_open")
    if breaker:
        eng.notify.send(f"Sourcing skipped: circuit breaker is open ({breaker.get('reason')}). "
                        "Run `outbound circuit reset` after fixing deliverability.", urgent=True)
        return {**stats, "skipped": "circuit_open"}

    needed = limit if limit is not None else compute_needed(eng)
    stats["needed"] = needed
    if needed <= 0:
        log.info("Queue is full; nothing to source today.")
        return stats

    f = eng.s.apollo_filters
    org_filters = f.get("organization_filters", {})
    person_filters = f.get("person_filters", {})
    exclude_countries = {c.lower() for c in f.get("exclude_countries", [])}
    exclude_industries = {c.lower() for c in f.get("exclude_industries", [])}
    max_enrich = needed * max(1, credit_factor)  # credit guard
    cooldown = timedelta(days=eng.s.domain_cooldown_days)
    page = int(eng.db.kv_get("apollo_org_page", 1))
    new_lead_ids: list[int] = []

    for _ in range(eng.s.max_org_pages_per_run):
        if len(new_lead_ids) >= needed or stats["people_enriched"] >= max_enrich:
            break
        orgs = eng.apollo.search_organizations(org_filters, page=page, per_page=25)
        if not orgs:
            eng.notify.send("Apollo search exhausted for current ICP filters — restarting from page 1. "
                            "Consider widening filters in config/icp.yaml.")
            page = 1
            break
        page += 1
        for org in orgs:
            if len(new_lead_ids) >= needed or stats["people_enriched"] >= max_enrich:
                break
            stats["orgs_seen"] += 1
            domain = org["domain"]
            if (org.get("country") or "").lower() in exclude_countries or \
               (org.get("industry") or "").lower() in exclude_industries:
                stats["orgs_skipped"] += 1
                continue
            with eng.db.session() as s:
                existing = s.scalar(select(Company).where(Company.domain == domain))
                if is_suppressed(s, domain=domain) or (
                        existing and (existing.last_contacted_at or existing.first_seen_at) > eng.now() - cooldown):
                    stats["orgs_skipped"] += 1
                    continue
                if existing:
                    existing.data, existing.first_seen_at = org, eng.now()
                    company_id = existing.id
                else:
                    comp = Company(domain=domain, name=org.get("name"), apollo_id=org.get("apollo_id"), data=org,
                                   first_seen_at=eng.now())
                    s.add(comp)
                    s.flush()
                    company_id = comp.id
            if eng.s.apollo_enrich_orgs and not eng.s.mock_mode and enrich_orgs is not False:
                try:
                    extra = eng.apollo.enrich_organization(domain)
                    with eng.db.session() as s:
                        comp = s.get(Company, company_id)
                        comp.data = {**comp.data, **{k: v for k, v in extra.items() if v}}
                except Exception as e:
                    log.warning("org enrich failed for %s: %s", domain, e)
            try:
                new_lead_ids += _extract_contacts(eng, company_id, domain, person_filters, stats)
            except Exception as e:
                stats["errors"] += 1
                log.exception("contact extraction failed for %s: %s", domain, e)

    eng.db.kv_set("apollo_org_page", page)

    # Loop B runs immediately for each new lead (event-driven in spirit, sequential in practice)
    for lid in new_lead_ids:
        try:
            outcome = process_lead(eng, lid, push=push)
            stats[{"discarded": "discarded", "copy_failed": "copy_failed", "ready": "qualified",
                   "pushed": "pushed"}[outcome]] += 1
            if outcome == "pushed":
                stats["qualified"] += 1
        except Exception as e:
            stats["errors"] += 1
            log.exception("processing lead %s failed: %s", lid, e)
            eng.db.audit("process_error", lid, error=str(e))

    eng.db.audit("sourcing_run", None, **stats)
    log.warning("sourcing: %d leads created, %d contacts skipped because their email was not verified",
                stats["leads_created"], stats["unverified_skipped"])
    eng.notify.send(
        f"{label}: {stats['leads_created']} new verified contacts -> {stats['qualified']} qualified "
        f"({stats['discarded']} below ICP, {stats['copy_failed']} failed copy QA), "
        f"{stats['pushed']} queued to email{' [DRY RUN]' if eng.s.dry_run else ''}. "
        f"Apollo email reveals used: {stats['people_enriched']} ({stats['unverified_skipped']} skipped: not verified). "
        f"Claude calls so far: {eng.brain.usage['calls']}.")
    return stats


def _extract_contacts(eng: Engine, company_id: int, domain: str, person_filters: dict,
                      stats: dict) -> list[int]:
    created: list[int] = []
    candidates = eng.apollo.search_people(domain, person_filters)
    for cand in candidates[:3]:
        if len(created) >= eng.s.contacts_per_company:
            break
        person = eng.apollo.enrich_person(cand["apollo_id"])
        stats["people_enriched"] += 1
        if not person or not person.get("email") or person.get("email_status") != "verified":
            # only Apollo-verified addresses: catch-all / guessed / unavailable ones bounce and hurt the domain
            stats["unverified_skipped"] += 1
            log.info("skipped %s: email status %r", (person or {}).get("email") or cand.get("apollo_id"),
                     (person or {}).get("email_status"))
            continue
        email = person["email"].lower()
        with eng.db.session() as s:
            if is_suppressed(s, email=email) or s.scalar(select(Lead).where(Lead.email == email)):
                continue
            lead = Lead(
                email=email, first_name=person.get("first_name") or cand.get("first_name"),
                last_name=person.get("last_name") or cand.get("last_name"),
                title=person.get("title") or cand.get("title"),
                linkedin_url=person.get("linkedin_url") or cand.get("linkedin_url"),
                timezone=person.get("time_zone"), apollo_person_id=person.get("apollo_id"),
                company_id=company_id, person_data=person, status=LeadStatus.NEW,
            )
            s.add(lead)
            s.flush()
            created.append(lead.id)
        stats["leads_created"] += 1
    return created


# ------------------------------------------------------------------ Loop B
def process_lead(eng: Engine, lead_id: int, push: bool = True) -> str:
    """Signals -> ICP gate -> copy -> QA -> (push). Returns discarded|copy_failed|ready|pushed."""
    with eng.db.session() as s:
        lead = s.get(Lead, lead_id)
        company = lead.company
        if lead.linkedin_url and not lead.signals:
            lead.signals = eng.linkedin.fetch(lead.linkedin_url) or {}
        context = build_context(lead, company)

    score = eng.brain.score(context)
    with eng.db.session() as s:
        lead = s.get(Lead, lead_id)
        lead.icp_score, lead.icp_reasoning = score.icp_score, score.reasoning
        if score.icp_score < eng.s.icp_min_score or score.disqualifier:
            lead.status = LeadStatus.DISCARDED_LOW_ICP
            eng.db.audit("discarded_low_icp", lead_id, score=score.icp_score, why=score.disqualifier or score.reasoning)
            return "discarded"

    learnings = eng.db.kv_get("copy_learnings", []) or []
    copy = eng.brain.write_copy(context, score.best_hook, learnings)
    copy, errs = check_copy(copy, context, eng.s.copy_rules, eng.s.offer)
    if errs:
        copy = eng.brain.write_copy(context, score.best_hook, learnings, feedback=errs)
        copy, errs = check_copy(copy, context, eng.s.copy_rules, eng.s.offer)
    with eng.db.session() as s:
        lead = s.get(Lead, lead_id)
        lead.copy = copy.model_dump()
        lead.angle = copy.angle
        lead.linkedin_note = copy.linkedin_note
        if errs:
            lead.status = LeadStatus.COPY_FAILED
            lead.copy = {**lead.copy, "qa_errors": errs}
            eng.db.audit("copy_failed", lead_id, errors=errs)
            return "copy_failed"
        lead.status = LeadStatus.READY
    if eng.s.dry_run or not push:
        return "ready"
    push_lead(eng, lead_id)
    return "pushed"


def push_lead(eng: Engine, lead_id: int, send_at=None, cc: list[str] | None = None) -> int:
    """Start the email sequence for a READY lead. Email 1 goes out at `send_at` if given, else in business hours."""
    return queue_lead(eng, lead_id, send_at, cc)


MAX_MANUAL_FETCH = 50


def manual_fetch(eng: Engine, count: int) -> dict[str, Any]:
    """The 'Fetch leads now' button: find `count` leads right now, spending as few Apollo credits as possible
    (at most 2 email reveals per wanted lead, no paid company enrichment). Leads stop at READY: nothing is emailed
    until a person presses Start emailing. Progress is kept in kv so the page can show it."""
    count = max(1, min(int(count), MAX_MANUAL_FETCH))
    state = eng.db.kv_get("manual_fetch") or {}
    if state.get("state") == "running":
        raise RuntimeError("A lead fetch is already running. Wait for it to finish.")
    eng.db.kv_set("manual_fetch", {"state": "running", "requested": count, "started": eng.now().isoformat()})
    try:
        stats = run_sourcing(eng, limit=count, push=False, credit_factor=2, label="Manual fetch", enrich_orgs=False)
        eng.db.kv_set("manual_fetch", {"state": "done", "requested": count, "finished": eng.now().isoformat(), "stats": stats})
        return stats
    except Exception as e:
        log.exception("manual fetch failed")
        eng.db.kv_set("manual_fetch", {"state": "failed", "requested": count, "finished": eng.now().isoformat(),
                                       "error": str(e)[:300]})
        eng.notify.send(f"Manual lead fetch failed: {e}", urgent=True)
        raise
