"""Тесты воркера извлечения правил из методички (без живой Ollama).

Проверяется фоновый сценарий ``app.extraction_jobs.run_extraction_job``:
успешное извлечение с ``EXTRACTION_FAKE=1``, нераспознанная методичка, недоступный
сервис извлечения и терминальный таймаут RQ через колбэк
``mark_extraction_failure``. Ollama и Redis не нужны: LLM подменяется
``FakeExtractor``, а задание вызывается как обычная функция.

Каждый модуль работает на временной базе рядом с ``TEST_DATABASE_URL`` с
актуальными миграциями и удаляет её после прогона. Без ``TEST_DATABASE_URL``
тесты пропускаются с явной причиной.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ProgrammingError

from api.extraction_store import ExtractionStore
from app.database import create_database_engine, create_session_factory
from app.errors import error_message
from app.extraction_jobs import mark_extraction_failure, run_extraction_job
from app.jobs import dispose_engines
from app.migrations import apply_migrations
from app.models import ExtractionJob
from app.statuses import STATUS_COMPLETED, STATUS_FAILED, STATUS_QUEUED
from extraction import ml_adapter
from extraction.errors import ExtractionUnavailableError

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="Для тестов воркера извлечения задайте TEST_DATABASE_URL PostgreSQL",
)


@pytest.fixture(scope="module")
def database_url() -> str:
    """Создаёт временную базу с актуальной схемой и удаляет её после тестов."""
    url = make_url(TEST_DATABASE_URL or "")
    if not url.database:
        pytest.skip("TEST_DATABASE_URL не содержит имени базы")
    name = f"{url.database}_extw_{uuid_suffix()}"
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
                f"WHERE datname = '{name}' AND pid <> pg_backend_pid()"
            )
            connection.exec_driver_sql(f'DROP DATABASE IF EXISTS "{name}"')
        admin_engine.dispose()


def uuid_suffix() -> str:
    """Короткий уникальный суффикс имени временной базы."""
    from uuid import uuid4

    return uuid4().hex[:8]


@pytest.fixture()
def worker_env(
    database_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Path:
    """Окружение воркера: временная база, хранилище и двойник LLM."""
    storage_dir = tmp_path / "store"
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("UPLOAD_STORAGE_DIR", str(storage_dir))
    monkeypatch.setenv("EXTRACTION_FAKE", "1")
    yield storage_dir
    dispose_engines()


def _engine(database_url: str):
    """Engine для проверок состояния прямо из теста."""
    return create_database_engine(database_url)


def _write_docx(path: Path, paragraphs: list[str]) -> Path:
    """Собирает настоящий DOCX с заданными абзацами (python-docx)."""
    from docx import Document

    document = Document()
    for text in paragraphs:
        document.add_paragraph(text)
    path.parent.mkdir(parents=True, exist_ok=True)
    document.save(path)
    return path


def _create_job(database_url: str, source_path: Path, *, model: str | None = None) -> str:
    """Создаёт строку ``extraction_job`` в статусе ``queued``, как это делает API."""
    from uuid import uuid4

    extraction_id = str(uuid4())
    engine = _engine(database_url)
    factory = create_session_factory(engine)
    now = datetime.now(timezone.utc)
    try:
        with factory.begin() as session:
            session.add(
                ExtractionJob(
                    id=extraction_id,
                    status=STATUS_QUEUED,
                    filename=source_path.name,
                    source_path=str(source_path),
                    model=model,
                    created_at=now,
                    queued_at=now,
                    attempts=0,
                    rules_count=0,
                )
            )
    finally:
        engine.dispose()
    return extraction_id


def _job_row(database_url: str, extraction_id: str) -> dict[str, Any]:
    """Читает поля строки извлечения в словарь (без ORM-сессии)."""
    engine = _engine(database_url)
    factory = create_session_factory(engine)
    try:
        with factory() as session:
            job = session.get(ExtractionJob, extraction_id)
            assert job is not None, "строка извлечения пропала"
            return {
                "status": job.status,
                "stage": job.stage,
                "attempts": job.attempts,
                "error_code": job.error_code,
                "error_message": job.error_message,
                "rules_count": job.rules_count,
                "ruleset_id": job.ruleset_id,
                "result_path": job.result_path,
            }
    finally:
        engine.dispose()


class _FakeJob:
    """Минимальный объект RQ-задания для колбэка ``on_failure``."""

    def __init__(self, extraction_id: str) -> None:
        self.args = [extraction_id]
        self.id = extraction_id


def test_fake_extraction_completes(database_url: str, worker_env: Path) -> None:
    """FakeExtractor: методичка с требованиями даёт completed и rules_count."""
    source = _write_docx(
        worker_env / "guidelines.docx",
        [
            "Правила оформления ВКР",
            "1. Шрифт Times New Roman, 14 пт",
            "- Поля: левое 30 мм, правое 15 мм",
        ],
    )
    extraction_id = _create_job(database_url, source)

    result = run_extraction_job(extraction_id)

    row = _job_row(database_url, extraction_id)
    assert row["status"] == STATUS_COMPLETED
    assert row["stage"] is None
    assert row["attempts"] == 1
    assert row["error_code"] is None
    assert row["rules_count"] == 2
    assert row["ruleset_id"] == "fake-guideline"
    assert row["result_path"] == f"extractions/{extraction_id}/result.json"

    result_path = Path(result)
    assert result_path.is_file()
    payload = json.loads(result_path.read_text(encoding="utf-8"))
    assert payload["ruleset"]["ruleset_id"] == "fake-guideline"
    assert len(payload["ruleset"]["rules"]) == 2
    assert payload["extraction"]["extraction_id"] == extraction_id

    engine = _engine(database_url)
    try:
        store = ExtractionStore(worker_env, create_session_factory(engine))
        response = store.get_extraction(extraction_id)
    finally:
        engine.dispose()
    assert response is not None
    assert response.status_label == "готово"
    assert response.result_available is True


def test_unrecognized_guidelines_fail(database_url: str, worker_env: Path) -> None:
    """Методичка без требований: failed с кодом guideline_not_recognized."""
    source = _write_docx(
        worker_env / "empty.docx",
        ["Общие положения", "Документ не содержит требований к оформлению."],
    )
    extraction_id = _create_job(database_url, source)

    assert run_extraction_job(extraction_id) == ""

    row = _job_row(database_url, extraction_id)
    assert row["status"] == STATUS_FAILED
    assert row["error_code"] == "guideline_not_recognized"
    assert row["error_message"] == error_message("guideline_not_recognized")
    assert row["stage"] == "extract"
    assert row["rules_count"] == 0
    assert not (worker_env / "extractions" / extraction_id / "result.json").exists()


def test_unavailable_ml_marks_failed(
    database_url: str,
    worker_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Недоступная Ollama: failed с кодом extraction_unavailable и понятным текстом."""
    source = _write_docx(worker_env / "guidelines.docx", ["1. Шрифт 14 пт"])
    extraction_id = _create_job(database_url, source)

    def unavailable(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise ExtractionUnavailableError("Ollama недоступна на http://ollama:11434")

    monkeypatch.setattr(ml_adapter, "extract", unavailable)

    assert run_extraction_job(extraction_id) == ""

    row = _job_row(database_url, extraction_id)
    assert row["status"] == STATUS_FAILED
    assert row["error_code"] == "extraction_unavailable"
    assert row["error_message"] == error_message("extraction_unavailable")
    assert "недоступен" in (row["error_message"] or "")
    assert row["stage"] == "extract"


def test_timeout_callback_marks_failed(database_url: str, worker_env: Path) -> None:
    """Колбэк таймаута RQ закрывает извлечение кодом timeout."""
    from rq.timeouts import JobTimeoutException

    source = _write_docx(worker_env / "guidelines.docx", ["1. Шрифт 14 пт"])
    extraction_id = _create_job(database_url, source)

    mark_extraction_failure(
        _FakeJob(extraction_id),
        None,
        JobTimeoutException,
        JobTimeoutException("превышен таймаут"),
    )

    row = _job_row(database_url, extraction_id)
    assert row["status"] == STATUS_FAILED
    assert row["error_code"] == "timeout"
    assert "слишком много времени" in (row["error_message"] or "")


def test_parse_guidelines_requires_text(worker_env: Path) -> None:
    """Пустой документ не доходит до модели: parse_error с понятным текстом."""
    from extraction.errors import GuidelineParseError
    from extraction.runner import parse_guidelines

    missing = worker_env / "nope.docx"
    with pytest.raises(GuidelineParseError):
        parse_guidelines(missing)
