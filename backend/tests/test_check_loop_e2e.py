"""Сквозной цикл проверки через RQ: API → Redis → воркер → PostgreSQL.

Тесты работают на временной PostgreSQL рядом с ``TEST_DATABASE_URL`` и на
настоящем Redis из ``REDIS_TEST_URL`` (отдельный номер базы). Воркер
``SimpleWorker`` запускается в burst-режиме в том же процессе, поэтому
проверяется именно связка API → RQ → пайплайн → API без docker и фоновых
процессов. Если Redis не настроен или недоступен, тесты пропускаются с явной
причиной — реальные ошибки пайплайна не маскируются.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from redis.exceptions import RedisError
from rq import Queue, SimpleWorker
from sqlalchemy import func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ProgrammingError

from api.main import create_app
from app import jobs, statuses
from app.database import create_database_engine, create_session_factory
from app.errors import QUEUE_UNAVAILABLE_MESSAGE, QueueUnavailableError
from app.migrations import apply_migrations
from app.models import Finding, UploadedCheck
from app.rq_queue import create_connection, enqueue_check

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
REDIS_TEST_URL = os.environ.get("REDIS_TEST_URL")
MANUAL_TEST_DIR = Path(__file__).resolve().parent.parent / "manual_test"
THESIS = "3.docx"
GUIDELINES = "2.docx"
EXPECTED_FINDINGS = 648
PDF_THESIS = "2_Смолина_Е_П_РИ_420943_Пояснительная_записка_к_ВКР_1.pdf"
PDF_EXPECTED_FINDINGS = 39

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="Для сквозного теста задайте TEST_DATABASE_URL PostgreSQL",
)


@pytest.fixture(scope="module")
def e2e_database_url() -> str:
    """Создаёт временную базу с миграциями и удаляет её после модуля."""
    url = make_url(TEST_DATABASE_URL or "")
    if not url.database:
        pytest.skip("TEST_DATABASE_URL не содержит имени базы")
    name = f"{url.database}_e2e_{uuid4().hex[:8]}"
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
                connection.execute(text(f'CREATE DATABASE "{name}"'))
        except ProgrammingError as exc:
            pytest.skip(f"Нет прав на создание временной базы: {exc}")
        engine = create_database_engine(temporary_url)
        try:
            apply_migrations(engine)
        finally:
            engine.dispose()
        yield temporary_url
    finally:
        with admin_engine.connect() as connection:
            connection.execute(
                text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = :name AND pid <> pg_backend_pid() "
                    "AND backend_type = 'client backend'"
                ),
                {"name": name},
            )
            connection.execute(text(f'DROP DATABASE IF EXISTS "{name}"'))
        admin_engine.dispose()


@pytest.fixture()
def storage_dir(tmp_path: Path) -> Path:
    """Отдельное хранилище на каждый тест."""
    directory = tmp_path / "storage"
    directory.mkdir()
    return directory


@pytest.fixture()
def rq_queue(e2e_database_url: str, storage_dir: Path, monkeypatch) -> Queue:
    """Тестовая очередь RQ и env, которые читает ``app.jobs``."""
    if not REDIS_TEST_URL:
        pytest.skip("Для сквозного RQ-теста задайте REDIS_TEST_URL (например, redis://localhost:6379/15)")
    connection = create_connection(REDIS_TEST_URL, socket_connect_timeout=1.0)
    try:
        connection.ping()
    except RedisError as exc:
        connection.close()
        pytest.skip(f"Redis недоступен по REDIS_TEST_URL: {exc}")
    queue = Queue(f"checks-e2e-{uuid4().hex[:8]}", connection=connection)
    monkeypatch.setenv("DATABASE_URL", e2e_database_url)
    monkeypatch.setenv("UPLOAD_STORAGE_DIR", str(storage_dir))
    monkeypatch.setenv("REDIS_URL", REDIS_TEST_URL)
    monkeypatch.setenv("PROCESSING_TIMEOUT", "600")
    jobs.dispose_engines()
    try:
        yield queue
    finally:
        queue.delete(delete_jobs=True)
        connection.close()
        jobs.dispose_engines()


def _app(storage_dir: Path, database_url: str, queue: Queue):
    """Приложение с реальной постановкой проверок в тестовую очередь."""

    def enqueuer(check_id: str) -> None:
        enqueue_check(check_id, queue=queue)

    return create_app(
        storage_dir=storage_dir,
        database_url=database_url,
        enqueuer=enqueuer,
    )


def _work(queue: Queue) -> None:
    """Обрабатывает очередь до опустошения в том же процессе."""
    worker = SimpleWorker([queue], connection=queue.connection)
    assert worker.work(burst=True) is True


def _require_document(filename: str) -> Path:
    path = MANUAL_TEST_DIR / filename
    if not path.is_file():
        pytest.skip(f"нет файла backend/manual_test/{filename}")
    return path


def _media_type(path: Path) -> str:
    """Возвращает Content-Type по расширению реального документа."""
    if path.suffix.lower() == ".pdf":
        return "application/pdf"
    return (
        "application/vnd.openxmlformats-officedocument."
        "wordprocessingml.document"
    )


def _upload(
    client: TestClient,
    thesis_name: str = THESIS,
    guidelines_name: str = GUIDELINES,
) -> dict[str, Any]:
    """Загружает реальную ВКР и методичку, возвращает ответ API."""
    thesis = _require_document(thesis_name)
    guidelines = _require_document(guidelines_name)
    with thesis.open("rb") as thesis_file, guidelines.open("rb") as guidelines_file:
        response = client.post(
            "/api/v1/checks",
            files={
                "thesis": (thesis.name, thesis_file, _media_type(thesis)),
                "guidelines": (
                    guidelines.name,
                    guidelines_file,
                    _media_type(guidelines),
                ),
                "ruleset_id": (None, "base"),
            },
        )
    assert response.status_code == 201, response.text
    payload = response.json()
    assert payload["status"] == "queued"
    return payload


def _finding_count(session_factory, check_id: str) -> int:
    with session_factory() as session:
        return session.scalar(
            select(func.count())
            .select_from(Finding)
            .where(Finding.check_id == check_id)
        )


def _stored_path(session_factory, check_id: str, field: str) -> Path:
    with session_factory() as session:
        check = session.get(UploadedCheck, check_id)
        assert check is not None
        return Path(getattr(check, field))


def test_upload_enqueues_and_worker_completes(
    e2e_database_url: str, storage_dir: Path, rq_queue: Queue
) -> None:
    """Загрузка → задание в Redis → шаг воркера → completed и артефакты."""
    application = _app(storage_dir, e2e_database_url, rq_queue)
    with TestClient(application) as client:
        payload = _upload(client)
        check_id = payload["id"]
        assert payload["total_findings"] == 0
        assert check_id in rq_queue.job_ids

        _work(rq_queue)

        status_response = client.get(f"/api/v1/checks/{check_id}")
        assert status_response.status_code == 200
        status = status_response.json()
        assert status["status"] == "completed"
        assert status["attempts"] == 1
        assert status["stage"] is None
        assert status["total_findings"] == EXPECTED_FINDINGS
        assert (
            status["error_count"]
            + status["warning_count"]
            + status["advice_count"]
            == EXPECTED_FINDINGS
        )
        assert status["result_available"] is True
        assert status["error_code"] is None
        assert status["error_message"] is None
        assert status["finished_at"] is not None

        report_response = client.get(f"/api/v1/checks/{check_id}/report")
        assert report_response.status_code == 200
        report = report_response.json()
        coverage = report["coverage"]
        assert coverage["rule_findings"] == EXPECTED_FINDINGS
        assert coverage["errors"] == status["error_count"]
        assert coverage["warnings"] == status["warning_count"]
        assert coverage["advice"] == status["advice_count"]
        assert coverage["parse_mode"] == "docx_only"

        annotated_response = client.get(f"/api/v1/checks/{check_id}/annotated")
        assert annotated_response.status_code == 200
        assert annotated_response.content.startswith(b"PK")
        disposition = annotated_response.headers["content-disposition"]
        assert "attachment" in disposition
        assert "_annotated.docx" in disposition

        findings = _finding_count(application.state.session_factory, check_id)
        assert findings == EXPECTED_FINDINGS


def test_pdf_thesis_passes_full_check_loop(
    e2e_database_url: str, storage_dir: Path, rq_queue: Queue
) -> None:
    """PDF-ВКР проходит загрузку, RQ-воркер, отчёт и скачивание PDF-артефакта."""
    pymupdf = pytest.importorskip("pymupdf")
    source = _require_document(PDF_THESIS)
    application = _app(storage_dir, e2e_database_url, rq_queue)
    with TestClient(application) as client:
        payload = _upload(client, thesis_name=PDF_THESIS)
        check_id = payload["id"]
        assert payload["total_findings"] == 0

        thesis_path = _stored_path(
            application.state.session_factory, check_id, "thesis_path"
        )
        assert thesis_path.name == "thesis.pdf"
        assert thesis_path.parent == storage_dir / "files" / check_id

        _work(rq_queue)

        status = client.get(f"/api/v1/checks/{check_id}").json()
        assert status["status"] == "completed"
        assert status["attempts"] == 1
        assert status["total_findings"] == PDF_EXPECTED_FINDINGS
        assert status["result_available"] is True
        assert status["error_code"] is None
        assert status["error_message"] is None

        report_response = client.get(f"/api/v1/checks/{check_id}/report")
        assert report_response.status_code == 200
        coverage = report_response.json()["coverage"]
        assert coverage["parse_mode"] == "pdf_only"
        assert coverage["rule_findings"] == PDF_EXPECTED_FINDINGS

        annotated_response = client.get(f"/api/v1/checks/{check_id}/annotated")
        assert annotated_response.status_code == 200
        assert annotated_response.headers["content-type"] == "application/pdf"
        assert annotated_response.content.startswith(b"%PDF-")
        disposition = annotated_response.headers["content-disposition"]
        assert "attachment" in disposition
        assert "_annotated.pdf" in disposition

        annotated_path = _stored_path(
            application.state.session_factory, check_id, "annotated_path"
        )
        if not annotated_path.is_absolute():
            annotated_path = storage_dir / annotated_path
        assert annotated_path.name == "annotated.pdf"

        with pymupdf.open(str(source)) as original, pymupdf.open(
            str(annotated_path)
        ) as annotated:
            assert annotated.page_count == original.page_count
            assert [page.get_text() for page in annotated] == [
                page.get_text() for page in original
            ]

        findings = _finding_count(application.state.session_factory, check_id)
        assert findings == PDF_EXPECTED_FINDINGS


def test_rerun_does_not_duplicate_findings(
    e2e_database_url: str, storage_dir: Path, rq_queue: Queue
) -> None:
    """Повторная постановка в RQ заменяет находки, а не добавляет новые."""
    application = _app(storage_dir, e2e_database_url, rq_queue)
    with TestClient(application) as client:
        check_id = _upload(client)["id"]
        _work(rq_queue)
        first = _finding_count(application.state.session_factory, check_id)
        assert first == EXPECTED_FINDINGS

        with application.state.session_factory.begin() as session:
            assert jobs.reset_for_rerun(session, check_id) is True
        enqueue_check(check_id, queue=rq_queue)
        _work(rq_queue)

        status = client.get(f"/api/v1/checks/{check_id}").json()
        assert status["status"] == "completed"
        assert status["attempts"] == 1
        assert status["total_findings"] == EXPECTED_FINDINGS
        second = _finding_count(application.state.session_factory, check_id)
        assert second == first == EXPECTED_FINDINGS

        with application.state.session_factory() as session:
            positions = list(
                session.scalars(
                    select(Finding.position)
                    .where(Finding.check_id == check_id)
                    .order_by(Finding.position)
                )
            )
        assert positions == list(range(EXPECTED_FINDINGS))


def test_broken_thesis_fails_with_human_error(
    e2e_database_url: str, storage_dir: Path, rq_queue: Queue
) -> None:
    """Битый DOCX даёт failed/corrupted_docx, понятный текст и без артефактов."""
    application = _app(storage_dir, e2e_database_url, rq_queue)
    with TestClient(application) as client:
        check_id = _upload(client)["id"]
        thesis_path = _stored_path(
            application.state.session_factory, check_id, "thesis_path"
        )
        thesis_path.write_bytes(b"this is definitely not a docx package")

        _work(rq_queue)

        status_response = client.get(f"/api/v1/checks/{check_id}")
        assert status_response.status_code == 200
        status = status_response.json()
        assert status["status"] == "failed"
        assert status["stage"] == "parse"
        assert status["error_code"] == "corrupted_docx"
        assert status["status_label"] == "ошибка"
        assert "Файл повреждён или это не .docx" in status["error_message"]
        assert "this is definitely not a docx package" not in status["error_message"]
        assert "C:\\" not in status["error_message"]
        assert str(thesis_path) not in status["error_message"]
        assert str(storage_dir) not in status["error_message"]
        assert status["total_findings"] == 0
        assert status["result_available"] is False

        assert client.get(f"/api/v1/checks/{check_id}/report").status_code == 409
        assert client.get(f"/api/v1/checks/{check_id}/annotated").status_code == 409
        assert _finding_count(application.state.session_factory, check_id) == 0


def test_queue_unavailable_returns_503_and_marks_check_failed(
    e2e_database_url: str, storage_dir: Path
) -> None:
    """Недоступный Redis: 503 с русским текстом, строка не остаётся в очереди."""

    def unavailable(check_id: str) -> None:
        raise QueueUnavailableError(QUEUE_UNAVAILABLE_MESSAGE)

    application = create_app(
        storage_dir=storage_dir,
        database_url=e2e_database_url,
        enqueuer=unavailable,
    )
    with TestClient(application) as client:
        thesis = _require_document(THESIS)
        guidelines = _require_document(GUIDELINES)
        with thesis.open("rb") as thesis_file, guidelines.open("rb") as guidelines_file:
            response = client.post(
                "/api/v1/checks",
                files={
                    "thesis": (thesis.name, thesis_file, _media_type(thesis)),
                    "guidelines": (
                        guidelines.name,
                        guidelines_file,
                        _media_type(guidelines),
                    ),
                    "ruleset_id": (None, "base"),
                },
            )
        assert response.status_code == 503, response.text
        assert response.json()["detail"] == QUEUE_UNAVAILABLE_MESSAGE
        assert "Redis" in response.json()["detail"]

    with application.state.session_factory() as session:
        check = session.scalars(
            select(UploadedCheck).order_by(UploadedCheck.created_at.desc())
        ).first()
    assert check is not None
    assert check.status == statuses.STATUS_FAILED
    assert check.error_code == "queue_unavailable"
    assert check.error_message == QUEUE_UNAVAILABLE_MESSAGE
