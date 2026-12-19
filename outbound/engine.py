"""Wires settings, DB and service clients into one Engine object passed to every loop."""
from __future__ import annotations

import logging
import random
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable

from sqlalchemy import select

from .config import Settings, load_settings
from .db import Database, Suppression, utcnow
from .kb import KnowledgeBase

log = logging.getLogger("outbound")


@dataclass
class Engine:
    s: Settings
    db: Database
    apollo: Any
    mail: Any
    linkedin: Any
    brain: Any
    notify: Any
    kb: KnowledgeBase
    rng: random.Random = field(default_factory=random.Random)
    now: Callable[[], datetime] = utcnow  # naive UTC; overridable for demo/tests

    def link(self, path: str) -> str:
        return f"{self.s.public_base_url}{path}"


def sync_suppression_file(eng: Engine) -> int:
    """Load config/suppression.txt (emails or domains, one per line, # comments) into the DB."""
    p = eng.s.suppression_file
    if not p.exists():
        return 0
    added = 0
    with eng.db.session() as s:
        existing = set(s.scalars(select(Suppression.value)).all())
        for line in p.read_text(encoding="utf-8").splitlines():
            v = line.split("#", 1)[0].strip().lower()
            if not v or v in existing:
                continue
            s.add(Suppression(value=v, kind="email" if "@" in v else "domain", reason="suppression file"))
            existing.add(v)
            added += 1
    return added


def build_engine(settings: Settings | None = None, *, mock: bool | None = None, brain: Any = None,
                 fake_brain: bool | None = None) -> Engine:
    from .clients.slack import Notifier

    s = settings or load_settings()
    mock = s.mock_mode if mock is None else mock
    s.mock_mode = mock
    db = Database(s.database_url)
    db.create_all()

    if mock:
        from .mocks import _COMPANIES, FakeApollo, FakeMail, FakeSignals, _slug
        apollo = FakeApollo()
        mail = FakeMail()
        linkedin = FakeSignals({_slug(c[0]) for c in _COMPANIES if c[5]})
    else:
        from .clients.apollo import ApolloClient
        from .clients.zoho import ZohoMailClient
        from .clients.linkedin import ApifySignals, NoSignals
        apollo = ApolloClient(s.apollo_api_key, s.apollo_people_search_path)
        mail = ZohoMailClient(client_id=s.zoho_client_id, client_secret=s.zoho_client_secret,
                              refresh_token=s.zoho_refresh_token, from_email=s.zoho_from_email, dc=s.zoho_dc,
                              timeout=s.zoho_timeout_seconds, max_retries=s.zoho_max_retries)
        if s.linkedin_provider == "apify" and s.apify_token:
            linkedin = ApifySignals(s.apify_token, s.apify_profile_actor, s.apify_posts_actor, s.apify_input)
        elif s.linkedin_provider == "mock":
            from .mocks import FakeSignals
            linkedin = FakeSignals()
        else:
            linkedin = NoSignals()

    if brain is None:
        use_fake = fake_brain if fake_brain is not None else (mock and not s.anthropic_api_key)
        if use_fake:
            from .brain.fake import FakeBrain
            brain = FakeBrain(s)
        else:
            from .brain.claude import ClaudeBrain
            brain = ClaudeBrain(s)

    eng = Engine(s=s, db=db, apollo=apollo, mail=mail, linkedin=linkedin, brain=brain,
                 notify=Notifier(s.slack_webhook_url), kb=KnowledgeBase(s.kb_dir))
    sync_suppression_file(eng)
    return eng
