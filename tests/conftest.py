import os
import tempfile
from datetime import date, datetime
from pathlib import Path

import pytest

from db.connection import connect
from db.init import init_db

# Tests must never write into the demo's courier sandbox database.
os.environ["COURIER_SANDBOX_DB"] = str(Path(tempfile.mkdtemp()) / "courier_sandbox.db")

START = date(2026, 12, 10)          # first day of kitchen capacity in tests
NOW = datetime(2026, 12, 10, 8, 0)  # "current time" in tests


@pytest.fixture
def conn(tmp_path):
    path = init_db(tmp_path / "test.db", seed=42, start=START)
    c = connect(path)
    yield c
    c.close()
