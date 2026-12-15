"""State database. SQLite by default; any SQLAlchemy URL (Postgres/Supabase) works."""
from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

from sqlalchemy import (
    JSON, Boolean, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint,
    create_engine, func, select,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship, sessionmaker


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)  # store naive UTC everywhere


class Base(DeclarativeBase):
    pass


class LeadStatus:
    NEW = "NEW"
    DISCARDED_LOW_ICP = "DISCARDED_LOW_ICP"
    COPY_FAILED = "COPY_FAILED"
    READY = "READY"                  # copy written, waiting for push (dry-run / review)
    REJECTED = "REJECTED"            # human rejected in review
    QUEUED = "QUEUED"                # in the email sequence (emails going out / waiting for a reply)
    REPLIED = "REPLIED"
    INFO_REPLY_PENDING = "INFO_REPLY_PENDING"
    INFO_REPLIED = "INFO_REPLIED"
    OOO = "OOO"
    NOT_NOW = "NOT_NOW"
    REFERRAL = "REFERRAL"
    HANDED_OFF = "HANDED_OFF"
    DO_NOT_CONTACT = "DO_NOT_CONTACT"
    BOUNCED = "BOUNCED"


class Company(Base):
    __tablename__ = "companies"
    id: Mapped[int] = mapped_column(primary_key=True)
    domain: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    name: Mapped[str | None] = mapped_column(String(255))
    apollo_id: Mapped[str | None] = mapped_column(String(64))
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_contacted_at: Mapped[datetime | None] = mapped_column(DateTime)
    leads: Mapped[list["Lead"]] = relationship(back_populates="company")


class Lead(Base):
    __tablename__ = "leads"
    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True)
    first_name: Mapped[str | None] = mapped_column(String(120))
    last_name: Mapped[str | None] = mapped_column(String(120))
    title: Mapped[str | None] = mapped_column(String(255))
    linkedin_url: Mapped[str | None] = mapped_column(String(500))
    timezone: Mapped[str | None] = mapped_column(String(64))
    apollo_person_id: Mapped[str | None] = mapped_column(String(64))
    company_id: Mapped[int | None] = mapped_column(ForeignKey("companies.id"))
    company: Mapped[Company | None] = relationship(back_populates="leads")
    person_data: Mapped[dict] = mapped_column(JSON, default=dict)
    signals: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(32), default=LeadStatus.NEW, index=True)
    icp_score: Mapped[int | None] = mapped_column(Integer)
    icp_reasoning: Mapped[str | None] = mapped_column(Text)
    angle: Mapped[str | None] = mapped_column(String(64), index=True)
    copy: Mapped[dict] = mapped_column(JSON, default=dict)
    linkedin_note: Mapped[str | None] = mapped_column(Text)
    linkedin_task_done: Mapped[bool] = mapped_column(Boolean, default=False)
    auto_reply_locked: Mapped[bool] = mapped_column(Boolean, default=False)
    positive_reply: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    pushed_at: Mapped[datetime | None] = mapped_column(DateTime)
    first_reply_at: Mapped[datetime | None] = mapped_column(DateTime)
    meeting_booked_at: Mapped[datetime | None] = mapped_column(DateTime, index=True)  # set by a person: a meeting was booked

    @property
    def full_name(self) -> str:
        return " ".join(x for x in [self.first_name, self.last_name] if x)


class InboundEvent(Base):
    """Every inbox event (reply, bounce, unsubscribe) is persisted before processing -> no lost replies, idempotent."""
    __tablename__ = "inbound_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    source: Mapped[str] = mapped_column(String(32), default="zoho")
    event_type: Mapped[str] = mapped_column(String(64))
    dedupe_key: Mapped[str] = mapped_column(String(255), unique=True)
    payload: Mapped[dict] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)  # pending|done|failed|ignored
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text)
    received_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime)


class Message(Base):
    """Every email we sent or received, so the engine owns the thread (Zoho has no campaign/thread store)."""
    __tablename__ = "messages"
    id: Mapped[int] = mapped_column(primary_key=True)
    lead_id: Mapped[int] = mapped_column(ForeignKey("leads.id"), index=True)
    direction: Mapped[str] = mapped_column(String(8))  # out | in
    step: Mapped[int | None] = mapped_column(Integer)  # 1-3 for the cold sequence, null for replies
    subject: Mapped[str | None] = mapped_column(String(500))
    text: Mapped[str] = mapped_column(Text)
    provider_id: Mapped[str | None] = mapped_column(String(64), index=True)
    dry_run: Mapped[bool] = mapped_column(Boolean, default=False)
    cc: Mapped[str | None] = mapped_column(String(1000))  # comma-separated CC addresses of an outgoing email
    at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class Reply(Base):
    __tablename__ = "replies"
    id: Mapped[int] = mapped_column(primary_key=True)
    lead_id: Mapped[int | None] = mapped_column(ForeignKey("leads.id"), index=True)
    email_id: Mapped[str | None] = mapped_column(String(64))
    subject: Mapped[str | None] = mapped_column(String(500))
    text: Mapped[str] = mapped_column(Text)
    intent: Mapped[str | None] = mapped_column(String(32))
    confidence: Mapped[float | None] = mapped_column(Float)
    classification: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ScheduledAction(Base):
    """Delayed replies, approvals and re-engagements. Doubles as the human-approval queue."""
    __tablename__ = "scheduled_actions"
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(32))  # send_reply | reengage
    lead_id: Mapped[int] = mapped_column(ForeignKey("leads.id"), index=True)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    run_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    # awaiting_approval | pending | running | done | failed | cancelled | rejected
    status: Mapped[str] = mapped_column(String(24), default="pending", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    done_at: Mapped[datetime | None] = mapped_column(DateTime)


class Suppression(Base):
    __tablename__ = "suppression"
    __table_args__ = (UniqueConstraint("value", name="uq_suppression_value"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    value: Mapped[str] = mapped_column(String(320), index=True)  # email or domain, lowercase
    kind: Mapped[str] = mapped_column(String(8))  # email | domain
    reason: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class AuditLog(Base):
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(primary_key=True)
    lead_id: Mapped[int | None] = mapped_column(Integer, index=True)
    event: Mapped[str] = mapped_column(String(64))
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class KV(Base):
    __tablename__ = "kv"
    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    value: Mapped[Any] = mapped_column(JSON)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class Database:
    def __init__(self, url: str):
        kwargs: dict[str, Any] = {"future": True}
        if url.startswith("sqlite"):
            kwargs["connect_args"] = {"check_same_thread": False, "timeout": 30}
        self.engine = create_engine(url, **kwargs)
        self.Session = sessionmaker(self.engine, expire_on_commit=False)

    def create_all(self) -> None:
        Base.metadata.create_all(self.engine)
        if self.engine.dialect.name == "sqlite":  # older database files: add the column that is new
            with self.engine.begin() as c:
                cols = {r[1] for r in c.exec_driver_sql("PRAGMA table_info(messages)")}
                if cols and "cc" not in cols:
                    c.exec_driver_sql("ALTER TABLE messages ADD COLUMN cc VARCHAR(1000)")
                lcols = {r[1] for r in c.exec_driver_sql("PRAGMA table_info(leads)")}
                if lcols and "meeting_booked_at" not in lcols:
                    c.exec_driver_sql("ALTER TABLE leads ADD COLUMN meeting_booked_at DATETIME")

    @contextmanager
    def session(self) -> Iterator[Session]:
        s = self.Session()
        try:
            yield s
            s.commit()
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()

    # --- tiny helpers used everywhere ---------------------------------
    def kv_get(self, key: str, default: Any = None) -> Any:
        with self.session() as s:
            row = s.get(KV, key)
            return row.value if row else default

    def kv_set(self, key: str, value: Any) -> None:
        with self.session() as s:
            row = s.get(KV, key)
            if row:
                row.value = value
                row.updated_at = utcnow()
            else:
                s.add(KV(key=key, value=value))

    def audit(self, event: str, lead_id: int | None = None, **detail: Any) -> None:
        with self.session() as s:
            s.add(AuditLog(event=event, lead_id=lead_id, detail=json.loads(json.dumps(detail, default=str))))

    def status_counts(self) -> dict[str, int]:
        with self.session() as s:
            rows = s.execute(select(Lead.status, func.count()).group_by(Lead.status)).all()
            return {k: v for k, v in rows}
