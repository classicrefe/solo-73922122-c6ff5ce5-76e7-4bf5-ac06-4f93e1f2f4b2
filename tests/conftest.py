"""Shared pytest fixtures."""

import os
import tempfile

import pytest

os.environ.setdefault("REPAIR_DB_PATH", tempfile.mktemp(suffix=".db"))

from app import db  # noqa: E402
from app.main import app  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


@pytest.fixture()
def client(tmp_path, monkeypatch):
    path = str(tmp_path / "test.db")
    db.init_db(path)
    with TestClient(app) as c:
        yield c
