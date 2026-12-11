from datetime import datetime
from pathlib import Path

import pytest

from outbound.config import load_settings
from outbound.engine import build_engine

# Tests run against a fixed example business (tests/fixtures), never the live config/ folder,
# so editing config/icp.yaml or the knowledge base for your own company can't break them.
FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def eng(tmp_path):
    s = load_settings(database_url=f"sqlite:///{tmp_path}/t.db", mock_mode=True, dry_run=False,
                      auto_reply_enabled=True, slack_webhook_url="", daily_new_leads=10,
                      webhook_secret="s3cret", admin_password="pw", suppression_file=tmp_path / "none.txt",
                      icp_file=FIXTURES / "icp.yaml", kb_dir=FIXTURES / "knowledge_base")
    e = build_engine(s, mock=True, fake_brain=True)
    clock = [datetime(2026, 12, 2, 15, 0)]  # Wednesday, 10:00 in New York
    e.now = lambda: clock[0]
    e.clock = clock
    e.rng.seed(1)
    return e
