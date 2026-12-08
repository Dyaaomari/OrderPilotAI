from datetime import date, datetime

import pytest

from db.connection import connect
from db.init import init_db

START = date(2026, 12, 10)          # first day of kitchen capacity in tests
NOW = datetime(2026, 12, 10, 8, 0)  # "current time" in tests


@pytest.fixture
def conn(tmp_path):
    path = init_db(tmp_path / "test.db", seed=42, start=START)
    c = connect(path)
    yield c
    c.close()
