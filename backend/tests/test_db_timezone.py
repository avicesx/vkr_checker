"""Время в БД и API всегда в UTC, независимо от зоны хоста.

PostgreSQL отдаёт ``timestamptz`` в зоне сессии, а сессия по умолчанию
наследует зону сервера или ОС: на хосте вне UTC POST отдавал ``…Z``, а GET
того же поля — ``…+05:00``. Тесты фиксируют, что зона соединения прибита к
UTC на уровне ``app.database.create_database_engine`` и что ответы API
содержат одинаковое время с суффиксом ``Z``.
"""

from __future__ import annotations

import io
import os
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.engine import Engine

from api.main import create_app
from app.database import create_database_engine


def _database_url() -> str:
    """возвращает URL тестовой PostgreSQL или пропускает тест без базы"""
    database_url = os.environ.get("TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("Для тестов БД задайте TEST_DATABASE_URL PostgreSQL")
    return database_url


def _docx_bytes() -> bytes:
    """создаёт минимальный пакет OOXML для загрузки через API"""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", "<document/>")
    return buffer.getvalue()


@pytest.fixture()
def engine() -> Engine:
    """движок, созданный тем же помощником, что и в API и воркерах"""
    engine = create_database_engine(_database_url())
    try:
        yield engine
    finally:
        engine.dispose()


def test_engine_session_timezone_is_utc(engine: Engine) -> None:
    """зона соединения зафиксирована в UTC, а не взята из зоны хоста"""
    with engine.connect() as connection:
        assert connection.execute(text("SHOW TimeZone")).scalar_one() == "UTC"


def test_timestamptz_is_read_in_utc(engine: Engine) -> None:
    """timestamptz с любым смещением читается как момент времени в UTC"""
    with engine.connect() as connection:
        value = connection.execute(
            text("SELECT '2026-01-02 03:04:05+05'::timestamptz")
        ).scalar_one()

    assert value.utcoffset() == timedelta(0)
    assert value.replace(tzinfo=None) == datetime(2026, 1, 1, 22, 4, 5)


def test_post_and_get_timestamps_match_in_utc(tmp_path: Path) -> None:
    """POST и GET одной проверки отдают одинаковое время с суффиксом Z"""
    files = {
        "thesis": ("thesis.docx", _docx_bytes(), "application/octet-stream"),
        "guidelines": ("guide.docx", _docx_bytes(), "application/octet-stream"),
        "ruleset_id": (None, "base"),
    }
    app = create_app(
        tmp_path / "store",
        database_url=_database_url(),
        admin_token="test-admin-token",
        enqueuer=lambda check_id: None,
    )

    with TestClient(app) as client:
        created_response = client.post("/api/v1/checks", files=files)
        assert created_response.status_code == 201
        created = created_response.json()

        status_response = client.get(f"/api/v1/checks/{created['id']}")
        assert status_response.status_code == 200
        status_body = status_response.json()

    assert status_body == created
    for field in ("created_at", "queued_at"):
        assert created[field].endswith("Z"), field
