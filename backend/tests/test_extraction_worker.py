"""Тесты воркера извлечения правил из методички (без живой Ollama).

Проверяется фоновый сценарий ``app.extraction_jobs.run_extraction_job``:
успешное извлечение с ``EXTRACTION_FAKE=1``, нераспознанная методичка, недоступный
сервис извлечения, терминальный таймаут RQ через колбэк
``mark_extraction_failure`` и реапер брошенных ``processing``-строк. Ollama и Redis не нужны: LLM подменяется
``FakeExtractor``, а задание вызывается как обычная функция.

Каждый модуль работает на временной базе рядом с ``TEST_DATABASE_URL`` с
актуальными миграциями и удаляет её после прогона. Без ``TEST_DATABASE_URL``
тесты пропускаются с явной причиной.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ProgrammingError

from api.extraction_store import ExtractionStore
from app.database import create_database_engine, create_session_factory
from app.errors import error_message
from app.extraction_jobs import (
    mark_extraction_failure,
    reap_stale_extractions,
    reap_stale_extractions_job,
    run_extraction_job,
)
from app import rq_queue, rq_worker
from app.jobs import dispose_engines
from app.migrations import apply_migrations
from app.models import ExtractionJob, Guideline, Rule, RuleSet
from app.statuses import (
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_PROCESSING,
    STATUS_QUEUED,
)
from extraction import ml_adapter
from extraction.errors import (
    ExtractionTimeoutError,
    ExtractionUnavailableError,
    GuidelineNotRecognizedError,
)
from services.guideline_registry import guideline_text_hash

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
                f"WHERE datname = '{name}' AND pid <> pg_backend_pid() "
                "AND backend_type = 'client backend'"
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


def _set_job(database_url: str, extraction_id: str, **values: Any) -> None:
    """Меняет состояние строки напрямую, как это сделал бы другой воркер."""
    engine = _engine(database_url)
    factory = create_session_factory(engine)
    try:
        with factory.begin() as session:
            session.execute(
                update(ExtractionJob)
                .where(ExtractionJob.id == extraction_id)
                .values(**values)
            )
    finally:
        engine.dispose()


class _FakeJob:
    """Минимальный объект RQ-задания для колбэка ``on_failure``."""

    def __init__(self, extraction_id: str, *, attempt: int | None = None) -> None:
        self.args = [extraction_id]
        self.id = extraction_id
        self.meta = {} if attempt is None else {"extraction_attempt": attempt}


def test_lost_ownership_stops_worker(
    database_url: str,
    worker_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Потеря fencing-токена на этапе останавливает воркер до записи результата."""
    from extraction import runner

    source = _write_docx(worker_env / "guidelines.docx", ["Заглушка методички"])
    extraction_id = _create_job(database_url, source)

    def parse_and_lose(path: Path) -> str:
        # Пока старый воркер разбирал файл, строку забрала новая попытка.
        _set_job(
            database_url,
            extraction_id,
            attempts=2,
            status=STATUS_PROCESSING,
            stage=runner.STAGE_PARSE,
        )
        return "1. Шрифт Times New Roman, 14 пт"

    def extract_should_not_run(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError("извлечение не должно идти без владения заданием")

    monkeypatch.setattr(runner, "parse_guidelines", parse_and_lose)
    monkeypatch.setattr(runner, "extract_rules", extract_should_not_run)

    assert run_extraction_job(extraction_id) == ""
    row = _job_row(database_url, extraction_id)
    assert row["status"] == STATUS_PROCESSING
    assert row["attempts"] == 2
    assert row["result_path"] is None
    assert not (worker_env / "extractions" / extraction_id / "result.json").exists()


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

    from extraction import runner

    expected_hash = guideline_text_hash(runner.parse_guidelines(source))
    engine = _engine(database_url)
    try:
        with create_session_factory(engine)() as session:
            guideline = session.scalar(
                select(Guideline).where(Guideline.text_hash == expected_hash)
            )
            assert guideline is not None
            assert guideline.source == "extraction"
            assert guideline.title == source.name
            assert guideline.file_path == str(source)
            ruleset_row = session.scalar(select(RuleSet).where(RuleSet.guideline_id == guideline.id))
            assert ruleset_row is not None
            assert ruleset_row.name == "fake-guideline"
            assert ruleset_row.status == "review"
            assert ruleset_row.version == 1
            stored_rules = session.scalars(
                select(Rule).where(Rule.ruleset_id == ruleset_row.id).order_by(Rule.id)
            ).all()
            assert len(stored_rules) == 2
            assert all(rule.status == "review" and rule.origin == "llm" for rule in stored_rules)
    finally:
        engine.dispose()


def test_registry_error_rolls_back_extraction(
    database_url: str,
    worker_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Сбой записи рулсета откатывает транзакцию и закрывает задание ошибкой."""
    from app import extraction_jobs
    from services.guideline_registry import RulesetRegistryError

    source = _write_docx(
        worker_env / "registry_failure.docx",
        ["1. Шрифт Times New Roman, 14 пт", "- Поля: левое 30 мм"],
    )
    extraction_id = _create_job(database_url, source)
    calls = 0
    engine = _engine(database_url)
    try:
        with create_session_factory(engine)() as session:
            counts_before = (
                session.scalar(select(func.count(Guideline.id))),
                session.scalar(select(func.count(RuleSet.id))),
                session.scalar(select(func.count(Rule.id))),
            )
    finally:
        engine.dispose()

    def fail_registration(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        raise RulesetRegistryError("ruleset_invalid", "намеренный сбой реестра")

    monkeypatch.setattr(
        extraction_jobs, "register_extracted_ruleset", fail_registration
    )

    assert run_extraction_job(extraction_id) == ""
    assert calls == 1
    row = _job_row(database_url, extraction_id)
    assert row["status"] == STATUS_FAILED
    assert row["error_code"] == "ruleset_error"
    assert row["error_message"] == error_message("ruleset_error")
    assert row["rules_count"] == 0
    assert row["ruleset_id"] is None
    assert row["result_path"] is None
    assert not (worker_env / "extractions" / extraction_id / "result.json").exists()

    from extraction import runner

    source_hash = guideline_text_hash(runner.parse_guidelines(source))
    engine = _engine(database_url)
    try:
        with create_session_factory(engine)() as session:
            assert (
                session.scalar(
                    select(Guideline).where(Guideline.text_hash == source_hash)
                )
                is None
            )
            counts_after = (
                session.scalar(select(func.count(Guideline.id))),
                session.scalar(select(func.count(RuleSet.id))),
                session.scalar(select(func.count(Rule.id))),
            )
            assert counts_after == counts_before
    finally:
        engine.dispose()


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


def test_timeout_callback_marks_processing_attempt_failed(
    database_url: str, worker_env: Path
) -> None:
    """Колбэк таймаута RQ закрывает свою попытку извлечения кодом timeout."""
    from rq.timeouts import JobTimeoutException

    source = _write_docx(worker_env / "guidelines.docx", ["1. Шрифт 14 пт"])
    extraction_id = _create_job(database_url, source)
    _set_job(
        database_url,
        extraction_id,
        status=STATUS_PROCESSING,
        attempts=2,
        stage="extract",
        started_at=datetime.now(timezone.utc),
    )

    mark_extraction_failure(
        _FakeJob(extraction_id, attempt=2),
        None,
        JobTimeoutException,
        JobTimeoutException("превышен таймаут"),
    )

    row = _job_row(database_url, extraction_id)
    assert row["status"] == STATUS_FAILED
    assert row["attempts"] == 2
    assert row["error_code"] == "timeout"
    assert "слишком много времени" in (row["error_message"] or "")


def test_late_timeout_callback_keeps_completed(
    database_url: str, worker_env: Path
) -> None:
    """Поздний колбэк упавшей попытки не перезаписывает completed."""
    from rq.timeouts import JobTimeoutException

    source = _write_docx(worker_env / "guidelines.docx", ["1. Шрифт 14 пт"])
    extraction_id = _create_job(database_url, source)
    assert run_extraction_job(extraction_id) != ""

    mark_extraction_failure(
        _FakeJob(extraction_id, attempt=1),
        None,
        JobTimeoutException,
        JobTimeoutException("превышен таймаут"),
    )

    row = _job_row(database_url, extraction_id)
    assert row["status"] == STATUS_COMPLETED
    assert row["error_code"] is None
    assert row["rules_count"] == 1


def test_timeout_callback_ignores_other_attempt(
    database_url: str, worker_env: Path
) -> None:
    """Колбэк старой попытки не трогает строку, которую уже забрала новая."""
    from rq.timeouts import JobTimeoutException

    source = _write_docx(worker_env / "guidelines.docx", ["1. Шрифт 14 пт"])
    extraction_id = _create_job(database_url, source)
    _set_job(
        database_url,
        extraction_id,
        status=STATUS_PROCESSING,
        attempts=2,
        stage="extract",
        started_at=datetime.now(timezone.utc),
    )

    mark_extraction_failure(
        _FakeJob(extraction_id, attempt=1),
        None,
        JobTimeoutException,
        JobTimeoutException("превышен таймаут"),
    )

    row = _job_row(database_url, extraction_id)
    assert row["status"] == STATUS_PROCESSING
    assert row["attempts"] == 2
    assert row["error_code"] is None


def test_timeout_callback_without_attempt_is_noop(
    database_url: str, worker_env: Path
) -> None:
    """Без fencing-токена колбэк не меняет статус (например, задание ещё queued)."""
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
    assert row["status"] == STATUS_QUEUED
    assert row["error_code"] is None


def test_completed_extraction_is_not_rerun(
    database_url: str, worker_env: Path
) -> None:
    """Повторный запуск completed-задания — no-op, извлечение не стартует заново."""
    source = _write_docx(worker_env / "guidelines.docx", ["1. Шрифт 14 пт"])
    extraction_id = _create_job(database_url, source)

    assert run_extraction_job(extraction_id) != ""
    before = _job_row(database_url, extraction_id)

    assert run_extraction_job(extraction_id) == ""

    after = _job_row(database_url, extraction_id)
    assert after == before
    assert after["status"] == STATUS_COMPLETED
    assert after["attempts"] == 1


def test_fresh_processing_is_not_stolen(
    database_url: str, worker_env: Path
) -> None:
    """Свежий processing работает другой воркер — повторный запуск не отбирает строку."""
    source = _write_docx(worker_env / "guidelines.docx", ["1. Шрифт 14 пт"])
    extraction_id = _create_job(database_url, source)
    _set_job(
        database_url,
        extraction_id,
        status=STATUS_PROCESSING,
        attempts=1,
        stage="extract",
        started_at=datetime.now(timezone.utc),
    )

    assert run_extraction_job(extraction_id) == ""

    row = _job_row(database_url, extraction_id)
    assert row["status"] == STATUS_PROCESSING
    assert row["attempts"] == 1
    assert row["stage"] == "extract"


def test_stale_processing_is_reclaimed(
    database_url: str, worker_env: Path
) -> None:
    """Зависший processing старше EXTRACTION_TIMEOUT перехватывается новой попыткой."""
    source = _write_docx(worker_env / "guidelines.docx", ["1. Шрифт 14 пт"])
    extraction_id = _create_job(database_url, source)
    _set_job(
        database_url,
        extraction_id,
        status=STATUS_PROCESSING,
        attempts=1,
        stage="extract",
        started_at=datetime.now(timezone.utc) - timedelta(hours=4),
    )

    assert run_extraction_job(extraction_id) != ""

    row = _job_row(database_url, extraction_id)
    assert row["status"] == STATUS_COMPLETED
    assert row["attempts"] == 2
    assert row["rules_count"] == 1


@pytest.mark.parametrize(
    ("exc", "expected_code"),
    [
        (ConnectionResetError("соединение сброшено"), "extraction_unavailable"),
        (urllib.error.URLError("connection refused"), "extraction_unavailable"),
        (OSError("сеть недоступна"), "extraction_unavailable"),
        (TimeoutError("timed out"), "timeout"),
        (ValueError("invalid JSON: model http"), "guideline_not_recognized"),
        (json.JSONDecodeError("ожидался JSON", "{", 0), "guideline_not_recognized"),
        (RuntimeError("неизвестный сбой ML"), "internal_error"),
    ],
)
def test_ml_failure_classification_by_type(
    exc: BaseException, expected_code: str
) -> None:
    """Код ошибки определяется типом исключения, а не словами «model»/«http»."""
    classified = ml_adapter.classify_ml_failure(exc)
    assert classified.error_code == expected_code
    expected_message = (
        ExtractionTimeoutError().error_message
        if expected_code == "timeout"
        else error_message(expected_code)
    )
    assert classified.error_message == expected_message


def test_ml_failure_classification_keeps_typed_errors() -> None:
    """Уже классифицированные ошибки не переупаковываются."""
    original = ExtractionUnavailableError("Ollama недоступна")
    assert ml_adapter.classify_ml_failure(original) is original

    timeout = ExtractionTimeoutError("долго")
    assert ml_adapter.classify_ml_failure(timeout) is timeout

    unrecognized = GuidelineNotRecognizedError("нет правил")
    assert ml_adapter.classify_ml_failure(unrecognized) is unrecognized


def test_rq_timeout_is_classified_as_timeout() -> None:
    """JobTimeoutException RQ превращается в код timeout, а не internal_error."""
    from rq.timeouts import JobTimeoutException

    classified = ml_adapter.classify_ml_failure(JobTimeoutException("job_timeout"))
    assert classified.error_code == "timeout"


def test_enqueue_extraction_keeps_job_id_and_requeues_failed() -> None:
    """RQ job_id = extraction_id; после failed повторная постановка создаёт новое задание."""
    from redis import Redis
    from rq import Queue
    from rq.job import JobStatus

    from app.rq_queue import enqueue_extraction

    redis_url = os.environ.get("REDIS_TEST_URL")
    if not redis_url:
        pytest.skip("Для проверки RQ задайте REDIS_TEST_URL (например, redis://localhost:6379/15)")
    connection = Redis.from_url(redis_url, socket_connect_timeout=1.0)
    try:
        connection.ping()
    except Exception as exc:  # pragma: no cover - зависит от окружения
        connection.close()
        pytest.skip(f"Redis недоступен по REDIS_TEST_URL: {exc}")

    queue = Queue(f"extractions-test-{uuid4().hex[:8]}", connection=connection)
    extraction_id = str(uuid4())
    try:
        first = enqueue_extraction(extraction_id, queue=queue)
        assert first.id == extraction_id
        assert queue.count == 1

        same = enqueue_extraction(extraction_id, queue=queue)
        assert same.id == extraction_id
        assert queue.count == 1

        first.set_status(JobStatus.FAILED)
        replayed = enqueue_extraction(extraction_id, queue=queue)
        assert replayed.id == extraction_id
        assert queue.count == 1
        assert replayed.get_status() == JobStatus.QUEUED
    finally:
        queue.delete(delete_jobs=True)
        connection.close()


def test_parse_guidelines_requires_text(worker_env: Path) -> None:
    """Пустой документ не доходит до модели: parse_error с понятным текстом."""
    from extraction.errors import GuidelineParseError
    from extraction.runner import parse_guidelines

    missing = worker_env / "nope.docx"
    with pytest.raises(GuidelineParseError):
        parse_guidelines(missing)


def test_reaper_closes_stale_extraction(
    database_url: str, worker_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Брошенный processing старше EXTRACTION_TIMEOUT закрывается failed/timeout."""
    monkeypatch.setenv("EXTRACTION_TIMEOUT", "60")
    source = _write_docx(worker_env / "guidelines.docx", ["1. Шрифт 14 пт"])
    extraction_id = _create_job(database_url, source)
    _set_job(
        database_url,
        extraction_id,
        status=STATUS_PROCESSING,
        attempts=1,
        stage="extract",
        started_at=datetime.now(timezone.utc) - timedelta(minutes=5),
    )

    engine = _engine(database_url)
    try:
        with create_session_factory(engine).begin() as session:
            closed = reap_stale_extractions(session)
    finally:
        engine.dispose()

    # В общей тестовой базе могут быть и другие зависшие строки — проверяем свою.
    assert extraction_id in closed
    row = _job_row(database_url, extraction_id)
    assert row["status"] == STATUS_FAILED
    assert row["error_code"] == "timeout"
    assert "слишком много времени" in (row["error_message"] or "")
    assert row["attempts"] == 1


def test_reaper_keeps_fresh_processing(
    database_url: str, worker_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Свежий processing не закрывается: легитимное извлечение идёт до 3 часов."""
    monkeypatch.setenv("EXTRACTION_TIMEOUT", "3600")
    source = _write_docx(worker_env / "guidelines.docx", ["1. Шрифт 14 пт"])
    extraction_id = _create_job(database_url, source)
    _set_job(
        database_url,
        extraction_id,
        status=STATUS_PROCESSING,
        attempts=1,
        stage="extract",
        started_at=datetime.now(timezone.utc) - timedelta(minutes=5),
    )

    engine = _engine(database_url)
    try:
        with create_session_factory(engine).begin() as session:
            closed = reap_stale_extractions(session)
    finally:
        engine.dispose()

    assert extraction_id not in closed
    row = _job_row(database_url, extraction_id)
    assert row["status"] == STATUS_PROCESSING
    assert row["error_code"] is None


def test_reaper_is_idempotent(
    database_url: str, worker_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Повторный запуск реапера не меняет уже закрытую строку."""
    monkeypatch.setenv("EXTRACTION_TIMEOUT", "60")
    source = _write_docx(worker_env / "guidelines.docx", ["1. Шрифт 14 пт"])
    extraction_id = _create_job(database_url, source)
    _set_job(
        database_url,
        extraction_id,
        status=STATUS_PROCESSING,
        attempts=1,
        stage="extract",
        started_at=datetime.now(timezone.utc) - timedelta(minutes=5),
    )

    engine = _engine(database_url)
    try:
        factory = create_session_factory(engine)
        with factory.begin() as session:
            assert extraction_id in reap_stale_extractions(session)
        with factory.begin() as session:
            assert extraction_id not in reap_stale_extractions(session)
    finally:
        engine.dispose()

    row = _job_row(database_url, extraction_id)
    assert row["status"] == STATUS_FAILED
    assert row["error_code"] == "timeout"


def test_abandoned_job_callback_closes_processing(
    database_url: str, worker_env: Path
) -> None:
    """AbandonedJobError (OOM/SIGKILL) закрывает брошенный processing как timeout."""
    from rq.exceptions import AbandonedJobError

    source = _write_docx(worker_env / "guidelines.docx", ["1. Шрифт 14 пт"])
    extraction_id = _create_job(database_url, source)
    _set_job(
        database_url,
        extraction_id,
        status=STATUS_PROCESSING,
        attempts=2,
        stage="extract",
        started_at=datetime.now(timezone.utc),
    )

    mark_extraction_failure(
        _FakeJob(extraction_id, attempt=2),
        None,
        AbandonedJobError,
        AbandonedJobError("job was abandoned"),
    )

    row = _job_row(database_url, extraction_id)
    assert row["status"] == STATUS_FAILED
    assert row["attempts"] == 2
    assert row["error_code"] == "timeout"


def test_generic_failure_callback_closes_processing(
    database_url: str, worker_env: Path
) -> None:
    """Любое исключение on_failure закрывает брошенный processing, если он ещё не закрыт."""
    source = _write_docx(worker_env / "guidelines.docx", ["1. Шрифт 14 пт"])
    extraction_id = _create_job(database_url, source)
    _set_job(
        database_url,
        extraction_id,
        status=STATUS_PROCESSING,
        attempts=1,
        stage="extract",
        started_at=datetime.now(timezone.utc),
    )

    mark_extraction_failure(
        _FakeJob(extraction_id, attempt=1),
        None,
        OSError,
        OSError("worker crashed"),
    )

    row = _job_row(database_url, extraction_id)
    assert row["status"] == STATUS_FAILED
    assert row["error_code"] == "timeout"


def test_worker_reaps_extractions_on_start(
    database_url: str,
    worker_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Старт воркера extractions закрывает брошенную строку и планирует реапер в Redis."""
    redis_url = os.environ.get("REDIS_TEST_URL")
    if not redis_url:
        pytest.skip("Для проверки реапера задайте REDIS_TEST_URL")
    from redis import Redis

    monkeypatch.setenv("REDIS_URL", redis_url)
    monkeypatch.setenv("EXTRACTION_TIMEOUT", "60")
    monkeypatch.setenv("RQ_EXTRACTION_QUEUE_NAME", f"extractions-reaper-{uuid4().hex[:8]}")
    connection = Redis.from_url(redis_url, socket_connect_timeout=1.0)
    try:
        connection.ping()
    except Exception as exc:  # pragma: no cover - зависит от окружения
        connection.close()
        pytest.skip(f"Redis недоступен по REDIS_TEST_URL: {exc}")

    source = _write_docx(worker_env / "guidelines.docx", ["1. Шрифт 14 пт"])
    extraction_id = _create_job(database_url, source)
    _set_job(
        database_url,
        extraction_id,
        status=STATUS_PROCESSING,
        attempts=1,
        stage="extract",
        started_at=datetime.now(timezone.utc) - timedelta(minutes=5),
    )

    queue = rq_queue.get_extraction_queue(connection=connection)
    try:
        closed = rq_worker.reap_on_start(queue)
        assert extraction_id in closed
        assert _job_row(database_url, extraction_id)["status"] == STATUS_FAILED

        scheduled = queue.scheduled_job_registry.get_job_ids()
        assert len(scheduled) == 1
        from rq.job import Job

        reaper_job = Job.fetch(scheduled[0], connection=connection)
        assert reaper_job.func_name == rq_queue.EXTRACTION_REAPER_JOB_FUNCTION
        assert reaper_job.id.startswith("extractions-reaper-")
        assert reaper_job.description == "Реапер зависших извлечений"
    finally:
        queue.delete(delete_jobs=True)
        connection.close()

    row = _job_row(database_url, extraction_id)
    assert row["error_code"] == "timeout"


def test_ensure_extraction_reaper_chain_is_labelled(
    database_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ensure-цепочка реапера извлечений получает свой job_id, описание и живёт дальше."""
    # Выполнение звена реапера открывает БД через DATABASE_URL: без него
    # Job.perform() падал бы RuntimeError, а не проверял цепочку.
    monkeypatch.setenv("DATABASE_URL", database_url)
    redis_url = os.environ.get("REDIS_TEST_URL")
    if not redis_url:
        pytest.skip("Для проверки реапера задайте REDIS_TEST_URL")
    from redis import Redis
    from rq.job import Job

    monkeypatch.setenv("REDIS_URL", redis_url)
    monkeypatch.setenv("RQ_EXTRACTION_QUEUE_NAME", f"extractions-reaper-{uuid4().hex[:8]}")
    connection = Redis.from_url(redis_url, socket_connect_timeout=1.0)
    try:
        connection.ping()
    except Exception as exc:  # pragma: no cover - зависит от окружения
        connection.close()
        pytest.skip(f"Redis недоступен по REDIS_TEST_URL: {exc}")

    queue = rq_queue.get_extraction_queue(connection=connection)
    try:
        first = rq_queue.ensure_extraction_reaper_scheduled(queue=queue, delay=0)
        assert first is not None
        assert first.id.startswith("extractions-reaper-")
        assert first.description == "Реапер зависших извлечений"
        assert first.func_name == rq_queue.EXTRACTION_REAPER_JOB_FUNCTION

        # Повторный ensure переиспользует существующее звено цепочки.
        again = rq_queue.ensure_extraction_reaper_scheduled(queue=queue)
        assert again is not None
        assert again.id == first.id
        assert queue.scheduled_job_registry.get_job_ids() == [first.id]

        # Планировщик забирает созревшее задание из отложенных, а его
        # выполнение перепланирует следующее звено цепочки с тем же префиксом
        # и описанием.
        queue.scheduled_job_registry.remove(first)
        assert first.id not in queue.scheduled_job_registry.get_job_ids()
        Job.fetch(first.id, connection=connection).perform()

        scheduled = queue.scheduled_job_registry.get_job_ids()
        assert len(scheduled) == 1
        assert scheduled[0] != first.id
        successor = Job.fetch(scheduled[0], connection=connection)
        assert successor.id.startswith("extractions-reaper-")
        assert successor.description == "Реапер зависших извлечений"
        assert successor.func_name == rq_queue.EXTRACTION_REAPER_JOB_FUNCTION
    finally:
        dispose_engines()
        queue.delete(delete_jobs=True)
        connection.close()


def test_reaper_job_reschedules_itself(
    database_url: str, worker_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Задача реапера закрывает строки и ставит следующую цепочку в Redis."""
    redis_url = os.environ.get("REDIS_TEST_URL")
    if not redis_url:
        pytest.skip("Для проверки реапера задайте REDIS_TEST_URL")
    from redis import Redis

    monkeypatch.setenv("REDIS_URL", redis_url)
    monkeypatch.setenv("EXTRACTION_TIMEOUT", "60")
    monkeypatch.setenv("RQ_EXTRACTION_QUEUE_NAME", f"extractions-reaper-{uuid4().hex[:8]}")
    connection = Redis.from_url(redis_url, socket_connect_timeout=1.0)
    try:
        connection.ping()
    except Exception as exc:  # pragma: no cover - зависит от окружения
        connection.close()
        pytest.skip(f"Redis недоступен по REDIS_TEST_URL: {exc}")

    source = _write_docx(worker_env / "guidelines.docx", ["1. Шрифт 14 пт"])
    extraction_id = _create_job(database_url, source)
    _set_job(
        database_url,
        extraction_id,
        status=STATUS_PROCESSING,
        attempts=1,
        stage="extract",
        started_at=datetime.now(timezone.utc) - timedelta(minutes=5),
    )

    queue = rq_queue.get_extraction_queue(connection=connection)
    try:
        result = reap_stale_extractions_job()
        assert extraction_id in result["closed"]
        assert result["count"] >= 1
        scheduled = queue.scheduled_job_registry.get_job_ids()
        assert len(scheduled) == 1
        from rq.job import Job

        reaper_job = Job.fetch(scheduled[0], connection=connection)
        assert reaper_job.func_name == rq_queue.EXTRACTION_REAPER_JOB_FUNCTION
        assert reaper_job.id.startswith("extractions-reaper-")
        assert reaper_job.description == "Реапер зависших извлечений"
    finally:
        queue.delete(delete_jobs=True)
        connection.close()
