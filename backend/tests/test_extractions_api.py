"""Тесты API извлечения правил из методички.

Проверяется контракт фонового извлечения: ``POST`` принимает DOCX/PDF до 20 МиБ,
создаёт запись ``queued`` с русской подписью и ставит задачу в очередь
``extractions``; ``GET`` отдаёт статус, а ``/result`` — готовый JSON. Redis в
тестах не нужен: enqueuer подменяется, как и в тестах проверок.

Каждый модуль работает на временной базе рядом с ``TEST_DATABASE_URL`` с
актуальными миграциями (включая ``extraction_job``) и удаляет её после прогона.
Без ``TEST_DATABASE_URL`` тесты пропускаются с явной причиной.
"""

from __future__ import annotations

import json
import os
import re
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ProgrammingError

from api.main import create_app
from app.database import create_database_engine
from app.errors import (
    EXTRACTION_QUEUE_UNAVAILABLE_MESSAGE,
    EXTRACTION_QUEUE_UNAVAILABLE_NEXT_STEP,
    QueueUnavailableError,
)
from app.migrations import apply_migrations
from app.models import ExtractionJob

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="Для API-тестов извлечения правил задайте TEST_DATABASE_URL PostgreSQL",
)


def _docx_bytes(marker: str = "Правила оформления") -> bytes:
    """создаёт минимальный корректный пакет OOXML для тестов API"""
    import io

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", f"<document>{marker}</document>")
    return buffer.getvalue()


def _pdf_bytes() -> bytes:
    """создаёт файл с сигнатурой PDF, достаточной для валидатора API"""
    return b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF\n"


@pytest.fixture(scope="module")
def database_url() -> str:
    """Создаёт временную базу с актуальной схемой и удаляет её после тестов."""
    url = make_url(TEST_DATABASE_URL or "")
    if not url.database:
        pytest.skip("TEST_DATABASE_URL не содержит имени базы")
    name = f"{url.database}_extr_{uuid4().hex[:8]}"
    if not re.fullmatch(r"[a-z0-9_]+", name):
        pytest.skip("Имя базы из TEST_DATABASE_URL не подходит для временной")
    temporary_url = url.set(database=name).render_as_string(hide_password=False)
    admin_url = url.set(database="postgres").render_as_string(hide_password=False)
    admin_engine = create_database_engine(admin_url).execution_options(
        isolation_level="AUTOCOMMIT"
    )
    try:
        try:
            with admin_engine.connect() as connection:
                connection.exec_driver_sql(f'CREATE DATABASE "{name}"')
        except ProgrammingError as exc:  # pragma: no cover - зависит от прав роли
            pytest.skip(f"Нет прав на создание временной базы: {exc}")
        apply_migrations(temporary_url)
        yield temporary_url
    finally:
        with admin_engine.connect() as connection:
            connection.exec_driver_sql(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                f"WHERE datname = '{name}' AND pid <> pg_backend_pid() "
                "AND backend_type = 'client backend'"
            )
            connection.exec_driver_sql(f'DROP DATABASE IF EXISTS "{name}"')
        admin_engine.dispose()


@pytest.fixture()
def storage_dir(tmp_path: Path) -> Path:
    """отдельный каталог файлов для каждого теста"""
    return tmp_path / "store"


def _make_client(
    storage_dir: Path,
    database_url: str,
    extraction_enqueuer: Callable[[str], None],
) -> TestClient:
    """клиент API без Redis: проверки и извлечения ставятся в очередь заглушкой"""
    return TestClient(
        create_app(
            storage_dir,
            database_url=database_url,
            admin_token="test-admin-token",
            enqueuer=lambda check_id: None,
            extraction_enqueuer=extraction_enqueuer,
        )
    )


def _set_completed(
    database_url: str,
    extraction_id: str,
    *,
    result_path: str | None,
    rules_count: int = 5,
) -> None:
    """переводит извлечение в completed, как это сделал бы воркер"""
    engine = create_database_engine(database_url)
    try:
        with engine.begin() as connection:
            connection.execute(
                update(ExtractionJob)
                .where(ExtractionJob.id == extraction_id)
                .values(
                    status="completed",
                    stage="save",
                    attempts=1,
                    finished_at=datetime.now(timezone.utc),
                    rules_count=rules_count,
                    result_path=result_path,
                )
            )
    finally:
        engine.dispose()


def test_create_extraction_queues_and_returns_status(
    storage_dir: Path, database_url: str
) -> None:
    """POST создаёт queued-извлечение с русской подписью и ставит его в очередь"""
    enqueued: list[str] = []

    with _make_client(storage_dir, database_url, enqueued.append) as client:
        response = client.post(
            "/api/v1/extractions",
            files={
                "guidelines": (
                    "methodic.docx",
                    _docx_bytes(),
                    "application/octet-stream",
                )
            },
            data={"model": "qwen3.5:4b"},
        )

        assert response.status_code == 201
        created = response.json()
        assert created["status"] == "queued"
        assert created["status_label"] == "в очереди"
        assert created["attempts"] == 0
        assert created["rules_count"] == 0
        assert created["result_available"] is False
        assert created["model"] == "qwen3.5:4b"
        assert created["error_code"] is None
        assert created["error_next_step"] is None
        assert created["retryable"] is False
        assert created["queued_at"] is not None
        assert created["id"]
        assert enqueued == [created["id"]]

        stored = (
            storage_dir / "extractions" / created["id"] / "guidelines.docx"
        )
        assert stored.read_bytes() == _docx_bytes()

        status_response = client.get(f"/api/v1/extractions/{created['id']}")
        assert status_response.status_code == 200
        assert status_response.json() == created


@pytest.mark.parametrize(
    ("filename", "content", "stored_name"),
    [
        ("methodic.docx", _docx_bytes(), "guidelines.docx"),
        ("methodic.pdf", _pdf_bytes(), "guidelines.pdf"),
    ],
)
def test_create_extraction_accepts_docx_and_pdf(
    storage_dir: Path,
    database_url: str,
    filename: str,
    content: bytes,
    stored_name: str,
) -> None:
    """методичка DOCX и PDF принимается и сохраняется с исходным расширением"""
    with _make_client(storage_dir, database_url, lambda extraction_id: None) as client:
        response = client.post(
            "/api/v1/extractions",
            files={"guidelines": (filename, content, "application/octet-stream")},
        )

        assert response.status_code == 201
        extraction_id = response.json()["id"]
        stored = storage_dir / "extractions" / extraction_id / stored_name
        assert stored.read_bytes() == content


@pytest.mark.parametrize(
    ("filename", "content", "expected_detail"),
    [
        ("methodic.txt", b"plain text", "должно содержать файл .docx"),
        ("methodic.docx", b"not a zip", "не является корректным документом DOCX"),
        ("methodic.pdf", b"not a pdf", "не является корректным документом PDF"),
    ],
)
def test_create_extraction_rejects_invalid_files(
    storage_dir: Path,
    database_url: str,
    filename: str,
    content: bytes,
    expected_detail: str,
) -> None:
    """неподдерживаемый формат или повреждённый файл отклоняется с 415"""
    enqueued: list[str] = []

    with _make_client(storage_dir, database_url, enqueued.append) as client:
        response = client.post(
            "/api/v1/extractions",
            files={"guidelines": (filename, content, "application/octet-stream")},
        )

    assert response.status_code == 415
    assert expected_detail in response.json()["detail"]
    assert enqueued == []


def test_create_extraction_rejects_empty_file(
    storage_dir: Path, database_url: str
) -> None:
    """пустая методичка отклоняется с 400 и не ставится в очередь"""
    enqueued: list[str] = []

    with _make_client(storage_dir, database_url, enqueued.append) as client:
        response = client.post(
            "/api/v1/extractions",
            files={"guidelines": ("methodic.docx", b"", "application/octet-stream")},
        )

    assert response.status_code == 400
    assert "не должен быть пустым" in response.json()["detail"]
    assert enqueued == []


def test_create_extraction_rejects_oversized_file(
    storage_dir: Path, database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """файл больше лимита отклоняется с 413 (лимит уменьшен для теста)"""
    monkeypatch.setattr("api.main.MAX_FILE_SIZE_BYTES", 64)
    enqueued: list[str] = []

    with _make_client(storage_dir, database_url, enqueued.append) as client:
        response = client.post(
            "/api/v1/extractions",
            files={"guidelines": ("methodic.docx", b"x" * 65, "application/octet-stream")},
        )

    assert response.status_code == 413
    assert "превышает ограничение" in response.json()["detail"]
    assert enqueued == []


def test_unknown_extraction_returns_404(
    storage_dir: Path, database_url: str
) -> None:
    """неизвестный id даёт 404 и на статусе, и на результате"""
    unknown = str(uuid4())

    with _make_client(storage_dir, database_url, lambda extraction_id: None) as client:
        status_response = client.get(f"/api/v1/extractions/{unknown}")
        result_response = client.get(f"/api/v1/extractions/{unknown}/result")

    assert status_response.status_code == 404
    assert status_response.json()["detail"] == "Извлечение не найдено"
    assert result_response.status_code == 404
    assert result_response.json()["detail"] == "Извлечение не найдено"


def test_result_is_404_until_ready(storage_dir: Path, database_url: str) -> None:
    """пока извлечение в очереди, result отвечает 404 без файла"""
    with _make_client(storage_dir, database_url, lambda extraction_id: None) as client:
        created = client.post(
            "/api/v1/extractions",
            files={
                "guidelines": (
                    "methodic.docx",
                    _docx_bytes(),
                    "application/octet-stream",
                )
            },
        ).json()

        result_response = client.get(f"/api/v1/extractions/{created['id']}/result")

    assert result_response.status_code == 404
    assert result_response.json()["detail"] == "Результат извлечения ещё не готов"


def test_completed_extraction_serves_result_json(
    storage_dir: Path, database_url: str
) -> None:
    """готовый result.json отдаётся с именем <id>_rules.json и статусом «готово»"""
    payload: dict[str, Any] = {
        "rules": [{"id": "R1", "text": "Поля — 2 см"}],
        "model": "qwen3.5:4b",
    }

    with _make_client(storage_dir, database_url, lambda extraction_id: None) as client:
        created = client.post(
            "/api/v1/extractions",
            files={
                "guidelines": (
                    "methodic.docx",
                    _docx_bytes(),
                    "application/octet-stream",
                )
            },
        ).json()
        extraction_id = created["id"]
        result_file = storage_dir / "extractions" / extraction_id / "result.json"
        result_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        _set_completed(
            database_url,
            extraction_id,
            result_path=f"extractions/{extraction_id}/result.json",
            rules_count=1,
        )

        status_response = client.get(f"/api/v1/extractions/{extraction_id}")
        result_response = client.get(f"/api/v1/extractions/{extraction_id}/result")

    assert status_response.status_code == 200
    status_body = status_response.json()
    assert status_body["status"] == "completed"
    assert status_body["status_label"] == "готово"
    assert status_body["result_available"] is True
    assert status_body["rules_count"] == 1
    assert status_body["stage"] == "save"
    assert status_body["attempts"] == 1
    assert status_body["finished_at"] is not None

    assert result_response.status_code == 200
    assert result_response.headers["content-type"].startswith("application/json")
    assert f'filename="{extraction_id}_rules.json"' in result_response.headers[
        "content-disposition"
    ]
    assert result_response.json() == payload


def test_enqueue_failure_marks_failed_and_returns_503(
    storage_dir: Path, database_url: str
) -> None:
    """недоступный Redis даёт 503, а извлечение помечается failed с понятной ошибкой"""

    def unavailable(extraction_id: str) -> None:
        raise QueueUnavailableError("Redis недоступен")

    with _make_client(storage_dir, database_url, unavailable) as client:
        response = client.post(
            "/api/v1/extractions",
            files={
                "guidelines": (
                    "methodic.docx",
                    _docx_bytes(),
                    "application/octet-stream",
                )
            },
        )

        assert response.status_code == 503
        assert response.json()["detail"] == EXTRACTION_QUEUE_UNAVAILABLE_MESSAGE
        assert "Проверк" not in response.json()["detail"]

        status_response = client.get(
            f"/api/v1/extractions/{_last_extraction_id(storage_dir)}"
        )

    body = status_response.json()
    assert body["status"] == "failed"
    assert body["status_label"] == "ошибка"
    assert body["error_code"] == "queue_unavailable"
    assert body["error_message"] == EXTRACTION_QUEUE_UNAVAILABLE_MESSAGE
    assert body["error_next_step"] == EXTRACTION_QUEUE_UNAVAILABLE_NEXT_STEP
    assert body["retryable"] is True
    assert body["result_available"] is False


def test_closed_redis_port_returns_extraction_specific_503(
    storage_dir: Path, database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """мёртвый Redis: 503 говорит про извлечение, строка failed, attempts=0"""
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:1/0")
    application = create_app(
        storage_dir,
        database_url=database_url,
        admin_token="test-admin-token",
        enqueuer=lambda check_id: None,
    )
    with TestClient(application) as client:
        response = client.post(
            "/api/v1/extractions",
            files={
                "guidelines": (
                    "methodic.docx",
                    _docx_bytes(),
                    "application/octet-stream",
                )
            },
        )

        assert response.status_code == 503
        detail = response.json()["detail"]
        assert detail == EXTRACTION_QUEUE_UNAVAILABLE_MESSAGE
        assert "Проверк" not in detail

        extraction_id = _last_extraction_id(storage_dir)
        status_response = client.get(f"/api/v1/extractions/{extraction_id}")

    body = status_response.json()
    assert body["status"] == "failed"
    assert body["error_code"] == "queue_unavailable"
    assert body["error_message"] == EXTRACTION_QUEUE_UNAVAILABLE_MESSAGE
    assert body["error_next_step"] == EXTRACTION_QUEUE_UNAVAILABLE_NEXT_STEP
    assert body["retryable"] is True

    engine = create_database_engine(database_url)
    try:
        with engine.connect() as connection:
            row = connection.execute(
                select(
                    ExtractionJob.attempts,
                    ExtractionJob.status,
                    ExtractionJob.error_code,
                    ExtractionJob.error_message,
                ).where(ExtractionJob.id == extraction_id)
            ).one()
    finally:
        engine.dispose()
    assert row.attempts == 0
    assert row.status == "failed"
    assert row.error_code == "queue_unavailable"
    assert row.error_message == EXTRACTION_QUEUE_UNAVAILABLE_MESSAGE


def _last_extraction_id(storage_dir: Path) -> str:
    """находит единственное сохранённое извлечение (после 503 клиент id не видит)"""
    candidates = sorted(
        path.name for path in (storage_dir / "extractions").iterdir() if path.is_dir()
    )
    assert len(candidates) == 1, candidates
    return candidates[0]
