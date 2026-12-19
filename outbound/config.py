"""Runtime configuration: environment variables + config/icp.yaml."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml
from dotenv import load_dotenv

def _find_root() -> Path:
    """Project root = $OUTBOUND_HOME, else the cwd if it has config/, else the source checkout."""
    env = os.getenv("OUTBOUND_HOME")
    if env:
        return Path(env).resolve()
    if (Path.cwd() / "config").is_dir():
        return Path.cwd().resolve()
    return Path(__file__).resolve().parent.parent


ROOT = _find_root()


def _bool(name: str, default: bool) -> bool:
    v = os.getenv(name)
    if v is None or v.strip() == "":
        return default
    return v.strip().lower() in {"1", "true", "yes", "on"}


def _int(name: str, default: int) -> int:
    v = os.getenv(name)
    return int(v) if v not in (None, "") else default


def _float(name: str, default: float) -> float:
    v = os.getenv(name)
    return float(v) if v not in (None, "") else default


def _str(name: str, default: str = "") -> str:
    v = os.getenv(name)
    return v.strip() if v not in (None, "") else default


def _range(name: str, default: str) -> tuple[int, int]:
    a, b = _str(name, default).split("-")
    return int(a), int(b)


def _path(name: str, default: str) -> Path:
    p = Path(_str(name, default))
    return p if p.is_absolute() else ROOT / p


@dataclass
class Settings:
    # safety
    dry_run: bool = True
    auto_reply_enabled: bool = False
    mock_mode: bool = False
    # claude
    anthropic_api_key: str = ""
    model_writer: str = "claude-sonnet-5-5"
    model_fast: str = "claude-haiku-5-5"
    # apollo
    apollo_api_key: str = ""
    apollo_people_search_path: str = "/mixed_people/api_search"
    apollo_enrich_orgs: bool = False
    # zoho mail: sends the sequence and receives replies
    zoho_dc: str = "in"
    zoho_client_id: str = ""
    zoho_client_secret: str = ""
    zoho_refresh_token: str = ""
    zoho_from_email: str = ""
    zoho_test_to: str = ""
    sender_name: str = ""
    # exact addresses that may be emailed even though their domain is suppressed (your own test inboxes)
    allow_test_emails: str = ""
    # linkedin
    linkedin_provider: str = "none"
    apify_token: str = ""
    apify_profile_actor: str = ""
    apify_profile_input: str = '{"profileUrls": ["{url}"]}'
    apify_posts_actor: str = ""
    apify_posts_input: str = '{"profileUrls": ["{url}"], "maxPosts": 3}'
    # notifications / server
    slack_webhook_url: str = ""
    public_base_url: str = "http://localhost:8000"
    database_url: str = "sqlite:///data/outbound.db"
    admin_user: str = "admin"
    admin_password: str = ""
    # volume & pacing
    daily_new_leads: int = 100
    max_org_pages_per_run: int = 5
    contacts_per_company: int = 1
    domain_cooldown_days: int = 180
    icp_min_score: int = 7
    sourcing_time: str = "06:00"
    guardrails_time: str = "00:05"
    # the zone the daily jobs (sourcing, guardrails) run in: Zephico works on India time
    schedule_timezone: str = "Asia/Kolkata"
    # fallback for a PROSPECT whose own timezone is unknown (emails land in their business hours)
    default_timezone: str = "America/New_York"
    business_hours: tuple[int, int] = (9, 17)
    reply_delay_minutes: tuple[int, int] = (15, 60)
    # sending: Zoho has no campaigns, so the engine runs the 3-step sequence and its own daily cap
    sequence_delays_days: tuple[int, int] = (3, 4)   # business days before email 2, then before email 3
    # daily cap per sending mailbox (new + follow-up emails), for a mailbox that is already warmed up:
    # WARMUP_START on day 1, +WARMUP_INCREMENT every WARMUP_INCREMENT_EVERY_DAYS days, never above DAILY_CAP_MAX
    warmup_start: int = 40
    warmup_increment: int = 5
    warmup_increment_every_days: int = 3
    daily_cap_max: int = 55
    warmup_start_date: str = ""     # YYYY-MM-DD; empty = the first day with a real (non-dry-run) send, stored in the DB
    send_gap_seconds: tuple[int, int] = (120, 420)  # random pause between two real sends (no bursts)
    inbox_poll_seconds: int = 120   # how often the Zoho inbox is checked for replies and bounces
    zoho_timeout_seconds: float = 20.0  # per Zoho API call; keeps a slow Zoho from blocking the scheduler
    zoho_max_retries: int = 3           # retries for reads; a send is retried only if it surely never arrived
    # only one process may run the scheduler (two = duplicate emails): it must hold this file lock
    scheduler_lock_file: Path = ROOT / "data/scheduler.lock"
    keepalive_seconds: int = 0      # >0: the engine calls its own PUBLIC_BASE_URL/health this often (hosts that sleep idle apps)
    # Slack reminders
    reminder_minutes: int = 30      # heads-up this long before a scheduled email / follow-up
    approval_nag_hours: int = 4     # remind once if a draft has waited this long for approval
    digest_time: str = "09:00"      # morning summary of the day (schedule timezone)
    # guardrails
    bounce_rate_max: float = 0.03
    unsub_rate_max: float = 0.015
    circuit_min_sends: int = 50
    guardrail_window_days: int = 3
    classify_min_confidence: float = 0.75
    learning_every_n_sends: int = 500
    learning_min_sample: int = 60
    # files
    icp_file: Path = ROOT / "config/icp.yaml"
    kb_dir: Path = ROOT / "config/knowledge_base"
    suppression_file: Path = ROOT / "config/suppression.txt"
    # loaded from icp.yaml
    icp: dict[str, Any] = field(default_factory=dict)

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.schedule_timezone)

    @property
    def offer(self) -> dict[str, Any]:
        return self.icp.get("offer", {})

    @property
    def copy_rules(self) -> dict[str, Any]:
        return self.icp.get("copy_rules", {})

    @property
    def apollo_filters(self) -> dict[str, Any]:
        return self.icp.get("apollo", {})

    def apify_input(self, which: str, url: str) -> dict[str, Any]:
        raw = self.apify_profile_input if which == "profile" else self.apify_posts_input
        return json.loads(raw.replace("{url}", url))


def load_settings(env_file: str | Path | None = None, **overrides: Any) -> Settings:
    load_dotenv(env_file or ROOT / ".env", override=False)
    s = Settings(
        dry_run=_bool("DRY_RUN", True),
        auto_reply_enabled=_bool("AUTO_REPLY_ENABLED", False),
        mock_mode=_bool("MOCK_MODE", False),
        anthropic_api_key=_str("ANTHROPIC_API_KEY"),
        model_writer=_str("CLAUDE_MODEL_WRITER", "claude-sonnet-5-5"),
        model_fast=_str("CLAUDE_MODEL_FAST", "claude-haiku-5-5"),
        apollo_api_key=_str("APOLLO_API_KEY"),
        apollo_people_search_path=_str("APOLLO_PEOPLE_SEARCH_PATH", "/mixed_people/api_search"),
        apollo_enrich_orgs=_bool("APOLLO_ENRICH_ORGS", False),
        zoho_dc=_str("ZOHO_DC", "in"),
        zoho_client_id=_str("ZOHO_CLIENT_ID"),
        zoho_client_secret=_str("ZOHO_CLIENT_SECRET"),
        zoho_refresh_token=_str("ZOHO_REFRESH_TOKEN"),
        zoho_from_email=_str("ZOHO_FROM_EMAIL"),
        zoho_test_to=_str("ZOHO_TEST_TO"),
        sender_name=_str("SENDER_NAME"),
        allow_test_emails=_str("ALLOW_TEST_EMAILS"),
        linkedin_provider=_str("LINKEDIN_PROVIDER", "none").lower(),
        apify_token=_str("APIFY_TOKEN"),
        apify_profile_actor=_str("APIFY_PROFILE_ACTOR"),
        apify_profile_input=_str("APIFY_PROFILE_INPUT", '{"profileUrls": ["{url}"]}'),
        apify_posts_actor=_str("APIFY_POSTS_ACTOR"),
        apify_posts_input=_str("APIFY_POSTS_INPUT", '{"profileUrls": ["{url}"], "maxPosts": 3}'),
        slack_webhook_url=_str("SLACK_WEBHOOK_URL"),
        public_base_url=_str("PUBLIC_BASE_URL", "http://localhost:8000").rstrip("/"),
        database_url=_str("DATABASE_URL", "sqlite:///data/outbound.db"),
        admin_user=_str("ADMIN_USER", "admin"),
        admin_password=_str("ADMIN_PASSWORD"),
        daily_new_leads=_int("DAILY_NEW_LEADS", 100),
        max_org_pages_per_run=_int("MAX_ORG_PAGES_PER_RUN", 5),
        contacts_per_company=_int("CONTACTS_PER_COMPANY", 1),
        domain_cooldown_days=_int("DOMAIN_COOLDOWN_DAYS", 180),
        icp_min_score=_int("ICP_MIN_SCORE", 7),
        sourcing_time=_str("SOURCING_TIME", "06:00"),
        guardrails_time=_str("GUARDRAILS_TIME", "00:05"),
        schedule_timezone=_str("SCHEDULE_TIMEZONE", "Asia/Kolkata"),
        default_timezone=_str("DEFAULT_TIMEZONE", "America/New_York"),
        business_hours=_range("BUSINESS_HOURS", "9-17"),
        reply_delay_minutes=_range("REPLY_DELAY_MINUTES", "15-60"),
        sequence_delays_days=_range("SEQUENCE_DELAYS_DAYS", "3-4"),
        warmup_start=_int("WARMUP_START", _int("SEND_START_LIMIT", 40)),     # old name still accepted
        warmup_increment=_int("WARMUP_INCREMENT", 5),
        warmup_increment_every_days=max(1, _int("WARMUP_INCREMENT_EVERY_DAYS", 3)),
        daily_cap_max=_int("DAILY_CAP_MAX", _int("DAILY_SEND_LIMIT", 55)),  # old name still accepted
        warmup_start_date=_str("WARMUP_START_DATE"),
        send_gap_seconds=_range("SEND_GAP_SECONDS", "120-420"),
        inbox_poll_seconds=_int("INBOX_POLL_SECONDS", 120),
        zoho_timeout_seconds=_float("ZOHO_TIMEOUT_SECONDS", 20.0),
        zoho_max_retries=_int("ZOHO_MAX_RETRIES", 3),
        scheduler_lock_file=_path("SCHEDULER_LOCK_FILE", "data/scheduler.lock"),
        keepalive_seconds=_int("KEEPALIVE_SECONDS", 0),
        reminder_minutes=_int("REMINDER_MINUTES", 30),
        approval_nag_hours=_int("APPROVAL_NAG_HOURS", 4),
        digest_time=_str("DIGEST_TIME", "09:00"),
        bounce_rate_max=_float("BOUNCE_RATE_MAX", 0.03),
        unsub_rate_max=_float("UNSUB_RATE_MAX", 0.015),
        circuit_min_sends=_int("CIRCUIT_MIN_SENDS", 50),
        guardrail_window_days=_int("GUARDRAIL_WINDOW_DAYS", 3),
        classify_min_confidence=_float("CLASSIFY_MIN_CONFIDENCE", 0.75),
        learning_every_n_sends=_int("LEARNING_EVERY_N_SENDS", 500),
        learning_min_sample=_int("LEARNING_MIN_SAMPLE", 60),
        icp_file=_path("ICP_FILE", "config/icp.yaml"),
        kb_dir=_path("KB_DIR", "config/knowledge_base"),
        suppression_file=_path("SUPPRESSION_FILE", "config/suppression.txt"),
    )
    for k, v in overrides.items():
        setattr(s, k, v)
    if s.icp_file.exists():
        s.icp = yaml.safe_load(s.icp_file.read_text(encoding="utf-8")) or {}
    # sqlite relative path -> anchor at project root so CLI works from any cwd
    if s.database_url.startswith("sqlite:///") and not s.database_url.startswith("sqlite:////"):
        rel = s.database_url[len("sqlite:///"):]
        if rel != ":memory:":
            p = ROOT / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            s.database_url = f"sqlite:///{p}"
    return s
