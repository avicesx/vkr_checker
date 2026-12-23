"""Тесты RQ-очереди проверок: Redis, задания, воркер и переходы статусов.

Модуль создаёт временную базу рядом с ``TEST_DATABASE_URL`` и использует
настоящий Redis из ``REDIS_TEST_URL`` (отдельный номер базы). Без этих
переменных тесты пропускаются с явной причиной: ошибки подключения в тестах
не маскируются.

Проверяется поведение очереди: ``POST`` в API ставит задание, воркер в
burst-режиме доводит проверку до ``completed``, ошибка пайплайна даёт
``failed`` с кодом и повтором RQ, а зависшая или просроченная попытка
закрывается терминальным ``failed``/timeout, а не перехватывается заново.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from redis.exceptions import RedisError
from rq import Queue, Retry, SimpleWorker
from rq.job import Job, JobStatus
from rq.registry import ScheduledJobRegistry
from rq.timeouts import JobTimeoutException
from sqlalchemy import func, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ProgrammingError

from app import jobs, rq_worker, statuses
from app.database import create_database_engine, create_session_factory
from app.errors import (
    QUEUE_UNAVAILABLE_MESSAGE,
    QueueUnavailableError,
    error_message,
)
from app.migrations import apply_migrations
from app.models import UploadedCheck
from app.rq_queue import create_connection, enqueue_check, schedule_reaper

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
REDIS_TEST_URL = os.environ.get("REDIS_TEST_URL")
BACKEND_ROOT = Path(__file__).resolve().parent.parent

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="Для тестов RQ-очереди задайте TEST_DATABASE_URL PostgreSQL",
)


@pytest.fixture(scope="module")
def database_url() -> str:
    """Создаёт временную базу с актуальной схемой и удаляет её после тестов."""
    url = make_url(TEST_DATABASE_URL or "")
    if not url.database:
        pytest.skip("TEST_DATABASE_URL не содержит имени базы")
    name = f"{url.database}_rq_{uuid4().hex[:8]}"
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
def engine(database_url: str):
    """Движок временной базы с пустой таблицей проверок."""
    engine = create_database_engine(database_url)
    with engine.begin() as connection:
        connection.execute(text("TRUNCATE upload_check CASCADE"))
    yield engine
    engine.dispose()


@pytest.fixture()
def session_factory(engine):
    return create_session_factory(engine)


@pytest.fixture()
def redis_connection():
    """Подключение к тестовому Redis; без него тесты пропускаются."""
    if not REDIS_TEST_URL:
        pytest.skip("Для тестов RQ задайте REDIS_TEST_URL (например, redis://localhost:6379/15)")
    connection = create_connection(REDIS_TEST_URL, socket_connect_timeout=1.0)
    try:
        connection.ping()
    except RedisError as exc:
        connection.close()
        pytest.skip(f"Redis недоступен по REDIS_TEST_URL: {exc}")
    yield connection
    connection.close()


@pytest.fixture()
def checks_queue(redis_connection):
    """Уникальная очередь задания на тест; после теста удаляется."""
    name = f"checks-test-{uuid4().hex[:8]}"
    queue = Queue(name, connection=redis_connection)
    yield queue
    queue.delete(delete_jobs=True)


@pytest.fixture()
def job_env(monkeypatch, database_url: str, tmp_path: Path):
    """Env-переменные, которые читает ``app.jobs`` при выполнении задания."""
    storage = tmp_path / "storage"
    storage.mkdir()
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("UPLOAD_STORAGE_DIR", str(storage))
    monkeypatch.setenv("PROCESSING_TIMEOUT", "600")
    monkeypatch.setenv("REDIS_URL", REDIS_TEST_URL or "")
    jobs.dispose_engines()
    yield storage
    jobs.dispose_engines()


def _insert_check(
    engine,
    *,
    status: str = "queued",
    attempts: int = 0,
    started_at: datetime | None = None,
    error_message: str | None = None,
    error_code: str | None = None,
) -> str:
    """Вставляет запись проверки в нужном состоянии очереди."""
    check_id = str(uuid4())
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO upload_check (id, status, created_at, thesis_filename, "
                "thesis_path, guidelines_filename, guidelines_path, attempts, "
                "started_at, error_message, error_code) VALUES (:id, :status, now(), "
                "'thesis.docx', '/data/thesis.docx', 'guide.docx', "
                "'/data/guide.docx', :attempts, :started_at, :error_message, :error_code)"
            ),
            {
                "id": check_id,
                "status": status,
                "attempts": attempts,
                "started_at": started_at,
                "error_message": error_message,
                "error_code": error_code,
            },
        )
    return check_id


def _row(engine, check_id: str):
    with engine.connect() as connection:
        return connection.execute(
            text("SELECT * FROM upload_check WHERE id = :id"), {"id": check_id}
        ).mappings().one()


def _age_started_at(engine, check_id: str, age: timedelta) -> None:
    """Сдвигает начало обработки в прошлое, имитируя зависшую задачу."""
    with engine.begin() as connection:
        connection.execute(
            text("UPDATE upload_check SET started_at = now() - :age WHERE id = :id"),
            {"age": age, "id": check_id},
        )


def _completed_runner(check_id: str, factory, storage_dir, *, expected_attempt: int):
    """Фейковый пайплайн: фиксирует завершение под fencing-токеном."""

    def run():
        with factory.begin() as session:
            result = session.execute(
                update(UploadedCheck)
                .where(
                    UploadedCheck.id == check_id,
                    UploadedCheck.status == statuses.STATUS_PROCESSING,
                    UploadedCheck.attempts == expected_attempt,
                )
                .values(
                    status=statuses.STATUS_COMPLETED,
                    finished_at=datetime.now(timezone.utc),
                    total_findings=3,
                )
            )
            return result.rowcount

    updated = run()
    assert updated == 1
    return SimpleNamespace(status=statuses.STATUS_COMPLETED, total_findings=3)


def _run_worker(queue: Queue, *, with_scheduler: bool = False) -> None:
    """Обрабатывает очередь до опустошения в том же процессе.

    ``with_scheduler=True`` повторяет поведение боевого воркера: перед
    обработкой RQ переносит наступившие отложенные задания в очередь.
    """
    worker = SimpleWorker([queue], connection=queue.connection)
    assert (
        worker.work(
            burst=True,
            with_scheduler=with_scheduler,
            logging_level="WARNING",
        )
        is True
    )


def test_enqueue_creates_idempotent_job(checks_queue: Queue, monkeypatch) -> None:
    """job_id=check_id и повторная постановка не создают второе задание."""
    monkeypatch.setenv("PROCESSING_TIMEOUT", "42")
    job = enqueue_check("check-1", queue=checks_queue)

    assert job.id == "check-1"
    assert job.func_name == "app.jobs.run_check_job"
    assert job.timeout == 42
    assert job.retries_left == 2
    assert job.retry_intervals == [60, 180]
    assert job.failure_callback.__name__ == "mark_job_failure"
    assert len(checks_queue) == 1

    again = enqueue_check("check-1", queue=checks_queue)
    assert again.id == job.id
    assert len(checks_queue) == 1
    assert [item.id for item in checks_queue.jobs] == ["check-1"]


def test_worker_runs_job_to_completed(
    job_env, engine, checks_queue: Queue, monkeypatch
) -> None:
    """Воркер выполняет задание: строка processing → completed, attempts=1."""
    check_id = _insert_check(engine)
    enqueue_check(check_id, queue=checks_queue)
    monkeypatch.setattr(jobs, "_run_pipeline", _completed_runner)

    _run_worker(checks_queue)

    row = _row(engine, check_id)
    assert row["status"] == statuses.STATUS_COMPLETED
    assert row["attempts"] == 1
    assert row["started_at"] is not None
    assert row["finished_at"] is not None
    assert row["total_findings"] == 3

    job = Job.fetch(check_id, connection=checks_queue.connection)
    assert job.get_status() == JobStatus.FINISHED
    assert job.return_value()["check_id"] == check_id
    assert job.return_value()["status"] == statuses.STATUS_COMPLETED
    assert job.return_value()["attempts"] == 1


def test_failed_pipeline_marks_failed_and_schedules_retry(
    job_env, engine, checks_queue: Queue, monkeypatch
) -> None:
    """Исключение помечает failed человеческим текстом и оставляет повтор RQ."""
    check_id = _insert_check(engine)
    enqueue_check(check_id, queue=checks_queue)

    def broken(check_id, factory, storage_dir, *, expected_attempt):
        raise ValueError(r"не удалось открыть C:\\Users\\secret\\thesis.docx")

    monkeypatch.setattr(jobs, "_run_pipeline", broken)
    _run_worker(checks_queue)

    row = _row(engine, check_id)
    assert row["status"] == statuses.STATUS_FAILED
    assert row["error_code"] == "internal_error"
    assert row["error_message"] == error_message("internal_error")
    assert "thesis.docx" not in row["error_message"]
    assert "C:\\Users" not in row["error_message"]
    assert row["finished_at"] is not None
    assert row["attempts"] == 1

    job = Job.fetch(check_id, connection=checks_queue.connection)
    assert job.retries_left == 1
    registry = ScheduledJobRegistry(queue=checks_queue)
    assert check_id in registry


def test_second_attempt_reclaims_failed_check(
    job_env, engine, monkeypatch
) -> None:
    """Повторный запуск после failed увеличивает attempts и завершает проверку."""
    check_id = _insert_check(engine)
    sql_factory = create_session_factory(engine)

    def broken(check_id, factory, storage_dir, *, expected_attempt):
        raise RuntimeError("сбой первой попытки")

    monkeypatch.setattr(jobs, "_run_pipeline", broken)
    with pytest.raises(RuntimeError):
        jobs.run_check_job(
            check_id, session_factory=sql_factory, storage_dir=job_env
        )
    first = _row(engine, check_id)
    assert first["status"] == statuses.STATUS_FAILED
    assert first["attempts"] == 1

    monkeypatch.setattr(jobs, "_run_pipeline", _completed_runner)
    result = jobs.run_check_job(
        check_id, session_factory=sql_factory, storage_dir=job_env
    )

    second = _row(engine, check_id)
    assert result["status"] == statuses.STATUS_COMPLETED
    assert result["attempts"] == 2
    assert second["status"] == statuses.STATUS_COMPLETED
    assert second["attempts"] == 2
    assert second["error_code"] is None
    assert second["error_message"] is None


def test_stale_processing_check_is_closed_as_timeout(
    job_env, engine, session_factory
) -> None:
    """Зависшая processing-строка не перехватывается, а закрывается timeout."""
    check_id = _insert_check(engine)
    with session_factory.begin() as session:
        assert jobs.start_attempt(session, check_id, timeout=600) == 1
    _age_started_at(engine, check_id, timedelta(minutes=11))

    with session_factory.begin() as session:
        assert jobs.start_attempt(session, check_id, timeout=600) is None
    row = _row(engine, check_id)
    assert row["status"] == statuses.STATUS_FAILED
    assert row["error_code"] == statuses.STALE_ERROR_CODE
    assert row["attempts"] == 1
    assert "600" in (row["error_message"] or "")


def test_fresh_processing_check_is_not_reclaimed(
    job_env, engine, session_factory
) -> None:
    """Свежая processing-строка не отдаётся второму исполнителю."""
    check_id = _insert_check(engine)
    with session_factory.begin() as session:
        assert jobs.start_attempt(session, check_id, timeout=600) == 1
    with session_factory.begin() as session:
        assert jobs.start_attempt(session, check_id, timeout=600) is None
    row = _row(engine, check_id)
    assert row["attempts"] == 1


def test_stale_check_with_exhausted_attempts_fails_by_timeout(
    job_env, engine, session_factory
) -> None:
    """После MAX_ATTEMPTS зависшая проверка закрывается failed/timeout."""
    check_id = _insert_check(
        engine,
        status=statuses.STATUS_PROCESSING,
        attempts=statuses.MAX_ATTEMPTS,
        started_at=datetime.now(timezone.utc) - timedelta(minutes=11),
    )
    with session_factory.begin() as session:
        assert jobs.start_attempt(session, check_id, timeout=600) is None

    row = _row(engine, check_id)
    assert row["status"] == statuses.STATUS_FAILED
    assert row["error_code"] == statuses.STALE_ERROR_CODE
    assert "600" in (row["error_message"] or "")


def test_rq_timeout_callback_marks_check_failed(job_env, engine, session_factory) -> None:
    """Колбэк on_failure закрывает строку timeout (таймаут уже случился)."""
    check_id = _insert_check(
        engine,
        status=statuses.STATUS_PROCESSING,
        attempts=statuses.MAX_ATTEMPTS,
        started_at=datetime.now(timezone.utc) - timedelta(minutes=11),
    )
    job = SimpleNamespace(id=check_id, args=[check_id])

    jobs.mark_job_failure(job, None, JobTimeoutException, JobTimeoutException())

    row = _row(engine, check_id)
    assert row["status"] == statuses.STATUS_FAILED
    assert row["error_code"] == statuses.STALE_ERROR_CODE
    assert "600" in (row["error_message"] or "")


def test_timeout_closes_check_and_delayed_retry_does_not_resurrect_it(
    job_env, engine, checks_queue: Queue, monkeypatch
) -> None:
    """Таймаут терминален: даже пришедший позже повтор RQ не оживляет строку."""
    check_id = _insert_check(
        engine,
        status=statuses.STATUS_PROCESSING,
        attempts=1,
        started_at=datetime.now(timezone.utc),
    )
    job = SimpleNamespace(id=check_id, args=[check_id])

    jobs.mark_job_failure(job, None, JobTimeoutException, JobTimeoutException())

    row = _row(engine, check_id)
    assert row["status"] == statuses.STATUS_FAILED
    assert row["error_code"] == statuses.STALE_ERROR_CODE
    assert "600" in (row["error_message"] or "")

    # Отложенный повтор RQ всё-таки приходит в очередь — строка не оживает.
    enqueue_check(check_id, queue=checks_queue)
    monkeypatch.setattr(jobs, "_run_pipeline", _completed_runner)
    _run_worker(checks_queue)

    row = _row(engine, check_id)
    assert row["status"] == statuses.STATUS_FAILED
    assert row["error_code"] == statuses.STALE_ERROR_CODE
    assert row["attempts"] == 1


def test_timeout_is_terminal_when_retry_arrives(
    job_env, engine, checks_queue: Queue, monkeypatch
) -> None:
    """Повтор после таймаута закрывает зависшую строку, а не начинает попытку."""
    check_id = _insert_check(
        engine,
        status=statuses.STATUS_PROCESSING,
        attempts=1,
        started_at=datetime.now(timezone.utc) - timedelta(minutes=11),
    )
    enqueue_check(
        check_id,
        queue=checks_queue,
        retry=Retry(max=2, interval=[1, 1]),
    )
    monkeypatch.setattr(jobs, "_run_pipeline", _completed_runner)

    _run_worker(checks_queue)

    row = _row(engine, check_id)
    assert row["status"] == statuses.STATUS_FAILED
    assert row["error_code"] == statuses.STALE_ERROR_CODE
    assert row["attempts"] == 1
    assert "600" in (row["error_message"] or "")
    assert Job.fetch(check_id, connection=checks_queue.connection).get_status() == (
        JobStatus.FINISHED
    )


def test_scheduled_retry_executes_after_delay_and_completes(
    job_env, engine, checks_queue: Queue, monkeypatch
) -> None:
    """Повтор RQ реально исполняется планировщиком: 1-я попытка падает, 2-я — успех."""
    check_id = _insert_check(engine)
    enqueue_check(
        check_id,
        queue=checks_queue,
        retry=Retry(max=2, interval=[1, 1]),
    )
    attempts_seen: list[int] = []

    def flaky(check_id, factory, storage_dir, *, expected_attempt):
        attempts_seen.append(expected_attempt)
        if expected_attempt == 1:
            raise RuntimeError("сбой первой попытки")
        return _completed_runner(
            check_id, factory, storage_dir, expected_attempt=expected_attempt
        )

    monkeypatch.setattr(jobs, "_run_pipeline", flaky)

    _run_worker(checks_queue, with_scheduler=True)
    first = _row(engine, check_id)
    assert first["status"] == statuses.STATUS_FAILED
    assert first["attempts"] == 1
    job = Job.fetch(check_id, connection=checks_queue.connection)
    assert job.get_status() == JobStatus.SCHEDULED
    assert job.retries_left == 1

    time.sleep(1.3)
    _run_worker(checks_queue, with_scheduler=True)

    row = _row(engine, check_id)
    assert row["status"] == statuses.STATUS_COMPLETED
    assert row["attempts"] == 2
    assert row["error_code"] is None
    assert attempts_seen == [1, 2]
    assert Job.fetch(check_id, connection=checks_queue.connection).get_status() == (
        JobStatus.FINISHED
    )


def test_retries_are_exhausted_after_three_attempts(
    job_env, engine, checks_queue: Queue, monkeypatch
) -> None:
    """После трёх падений строка failed/attempts=3, повторов больше нет."""
    check_id = _insert_check(engine)
    enqueue_check(
        check_id,
        queue=checks_queue,
        retry=Retry(max=2, interval=[1, 1]),
    )
    attempts_seen: list[int] = []

    def always_broken(check_id, factory, storage_dir, *, expected_attempt):
        attempts_seen.append(expected_attempt)
        raise RuntimeError("стабильный сбой пайплайна")

    monkeypatch.setattr(jobs, "_run_pipeline", always_broken)

    for attempt in range(3):
        _run_worker(checks_queue, with_scheduler=True)
        if attempt < 2:
            time.sleep(1.3)

    row = _row(engine, check_id)
    assert row["status"] == statuses.STATUS_FAILED
    assert row["error_code"] == "internal_error"
    assert row["attempts"] == 3
    assert row["error_message"] == error_message("internal_error")
    assert "стабильный сбой" not in (row["error_message"] or "")
    assert attempts_seen == [1, 2, 3]
    job = Job.fetch(check_id, connection=checks_queue.connection)
    assert job.get_status() == JobStatus.FAILED
    assert not job.retries_left

    # Третья попытка закрыла строку, и в отложенной очереди ничего не осталось.
    assert check_id not in ScheduledJobRegistry(queue=checks_queue)


def test_queue_unavailable_is_retried_and_completes(
    job_env, engine, checks_queue: Queue, monkeypatch
) -> None:
    """Retryable queue_unavailable по-прежнему уходит в повтор и доходит до completed."""
    check_id = _insert_check(engine)
    enqueue_check(
        check_id,
        queue=checks_queue,
        retry=Retry(max=2, interval=[1, 1]),
    )
    attempts_seen: list[int] = []

    def flaky(check_id, factory, storage_dir, *, expected_attempt):
        attempts_seen.append(expected_attempt)
        if expected_attempt == 1:
            raise QueueUnavailableError("Redis connection refused: 127.0.0.1:6379")
        return _completed_runner(
            check_id, factory, storage_dir, expected_attempt=expected_attempt
        )

    monkeypatch.setattr(jobs, "_run_pipeline", flaky)

    _run_worker(checks_queue, with_scheduler=True)
    first = _row(engine, check_id)
    assert first["status"] == statuses.STATUS_FAILED
    assert first["error_code"] == "queue_unavailable"
    assert first["error_message"] == QUEUE_UNAVAILABLE_MESSAGE
    assert first["attempts"] == 1
    job = Job.fetch(check_id, connection=checks_queue.connection)
    assert job.get_status() == JobStatus.SCHEDULED
    assert job.retries_left == 1

    time.sleep(1.3)
    _run_worker(checks_queue, with_scheduler=True)

    row = _row(engine, check_id)
    assert row["status"] == statuses.STATUS_COMPLETED
    assert row["attempts"] == 2
    assert attempts_seen == [1, 2]


def test_permanent_failure_is_not_retried(
    job_env, engine, checks_queue: Queue, monkeypatch
) -> None:
    """Неретраибельный corrupted_docx: attempts=1, failed, RQ не повторяет."""

    class CorruptedDocumentError(Exception):
        error_code = "corrupted_docx"
        error_message = "Файл повреждён или это не .docx. Пересохраните документ и загрузите снова."

    def broken(check_id, factory, storage_dir, *, expected_attempt):
        raise CorruptedDocumentError(
            "BadZipFile SECRET-TECH-DETAIL: /srv/private/thesis.docx"
        )

    check_id = _insert_check(engine)
    enqueue_check(
        check_id,
        queue=checks_queue,
        retry=Retry(max=2, interval=[1, 1]),
    )
    monkeypatch.setattr(jobs, "_run_pipeline", broken)

    _run_worker(checks_queue, with_scheduler=True)

    row = _row(engine, check_id)
    assert row["status"] == statuses.STATUS_FAILED
    assert row["error_code"] == "corrupted_docx"
    assert row["error_message"] == error_message("corrupted_docx")
    assert "SECRET-TECH-DETAIL" not in (row["error_message"] or "")
    assert row["attempts"] == 1
    assert row["finished_at"] is not None

    job = Job.fetch(check_id, connection=checks_queue.connection)
    assert job.get_status() == JobStatus.FINISHED
    assert job.retries_left == 2
    assert check_id not in ScheduledJobRegistry(queue=checks_queue)


def test_reaper_closes_abandoned_processing_check(
    job_env, engine, session_factory, monkeypatch
) -> None:
    """Реапер закрывает зависшую processing-строку как failed/timeout."""
    monkeypatch.setenv("PROCESSING_TIMEOUT", "5")
    check_id = _insert_check(
        engine,
        status=statuses.STATUS_PROCESSING,
        attempts=1,
        started_at=datetime.now(timezone.utc) - timedelta(minutes=1),
    )

    with session_factory.begin() as session:
        closed = jobs.reap_stale_checks(session)

    assert closed == [check_id]
    row = _row(engine, check_id)
    assert row["status"] == statuses.STATUS_FAILED
    assert row["error_code"] == statuses.STALE_ERROR_CODE
    assert "5" in (row["error_message"] or "")
    assert row["attempts"] == 1
    assert row["finished_at"] is not None

    # Закрытая таймаутом строка терминальна и не перезапускается.
    with session_factory.begin() as session:
        assert jobs.start_attempt(session, check_id, timeout=5) is None


def test_scheduled_reaper_job_closes_abandoned_check(
    job_env, engine, checks_queue: Queue, monkeypatch
) -> None:
    """Отложенная задача реапера исполняется воркером и закрывает строку."""
    monkeypatch.setenv("PROCESSING_TIMEOUT", "600")
    check_id = _insert_check(
        engine,
        status=statuses.STATUS_PROCESSING,
        attempts=1,
        started_at=datetime.now(timezone.utc) - timedelta(minutes=11),
    )
    schedule_reaper(queue=checks_queue, delay=0)
    time.sleep(0.05)

    _run_worker(checks_queue, with_scheduler=True)

    row = _row(engine, check_id)
    assert row["status"] == statuses.STATUS_FAILED
    assert row["error_code"] == statuses.STALE_ERROR_CODE
    assert "600" in (row["error_message"] or "")

    # Реапер перепланировал себя, чтобы цепочка не оборвалась.
    reaper_jobs = [
        job_id
        for job_id in ScheduledJobRegistry(queue=checks_queue).get_job_ids()
        if Job.fetch(job_id, connection=checks_queue.connection).func_name
        == "app.jobs.reap_stale_checks_job"
    ]
    assert len(reaper_jobs) == 1


def test_reap_on_start_closes_stale_check_and_schedules_chain(
    job_env, engine, checks_queue: Queue
) -> None:
    """Старт воркера чистит строки упавшего воркера и создаёт цепочку реапера."""
    check_id = _insert_check(
        engine,
        status=statuses.STATUS_PROCESSING,
        attempts=1,
        started_at=datetime.now(timezone.utc) - timedelta(minutes=11),
    )

    closed = rq_worker.reap_on_start(checks_queue)

    assert closed == [check_id]
    row = _row(engine, check_id)
    assert row["status"] == statuses.STATUS_FAILED
    assert row["error_code"] == statuses.STALE_ERROR_CODE
    registry = ScheduledJobRegistry(queue=checks_queue)
    assert any(
        Job.fetch(job_id, connection=checks_queue.connection).func_name
        == "app.jobs.reap_stale_checks_job"
        for job_id in registry.get_job_ids()
    )


def test_rq_worker_enables_scheduler_by_default_and_can_disable_it(
    job_env, checks_queue: Queue, monkeypatch
) -> None:
    """Боевой воркер поднимает планировщик, ``--no-scheduler`` его отключает."""
    captured: dict[str, object] = {}

    class FakeWorker:
        def __init__(self, queues, connection):
            self.queues = queues
            self.connection = connection

        def work(self, **kwargs):
            captured.update(kwargs)
            return True

    monkeypatch.setattr(rq_worker, "Worker", FakeWorker)
    base = [
        "--url",
        os.environ["REDIS_TEST_URL"],
        "--queue",
        checks_queue.name,
        "--burst",
    ]

    assert rq_worker.run(base) == 0
    assert captured["with_scheduler"] is True

    captured.clear()
    assert rq_worker.run([*base, "--no-scheduler"]) == 0
    assert captured["with_scheduler"] is False


def test_enqueue_raises_clear_error_when_redis_unavailable(monkeypatch) -> None:
    """Недоступный Redis даёт QueueUnavailableError с русским текстом."""
    connection = create_connection("redis://127.0.0.1:1/0", socket_connect_timeout=0.2)
    try:
        with pytest.raises(QueueUnavailableError) as excinfo:
            enqueue_check("check-1", connection=connection)
    finally:
        connection.close()
    assert str(excinfo.value) == QUEUE_UNAVAILABLE_MESSAGE
    assert "Redis" in str(excinfo.value)


def test_run_check_job_skips_completed_check(job_env, engine) -> None:
    """Завершённая проверка не перезапускается и не меняет счётчики."""
    check_id = _insert_check(engine, status=statuses.STATUS_COMPLETED, attempts=1)
    with create_session_factory(engine)() as session:
        before = session.get(UploadedCheck, check_id)
        assert before is not None
        finished_before = before.finished_at

    result = jobs.run_check_job(
        check_id,
        session_factory=create_session_factory(engine),
        storage_dir=job_env,
    )

    row = _row(engine, check_id)
    assert result["status"] == "skipped"
    assert row["status"] == statuses.STATUS_COMPLETED
    assert row["attempts"] == 1


def test_rq_worker_cli_help() -> None:
    """``python -m app.rq_worker --help`` работает без Redis."""
    completed = subprocess.run(
        [sys.executable, "-m", "app.rq_worker", "--help"],
        cwd=BACKEND_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert completed.returncode == 0, completed.stderr
    assert "checks" in completed.stdout
    assert "REDIS_URL" in completed.stdout
