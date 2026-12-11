"""Тесты RQ-очереди проверок: Redis, задания, воркер и переходы статусов.

Модуль создаёт временную базу рядом с ``TEST_DATABASE_URL`` и использует
настоящий Redis из ``REDIS_TEST_URL`` (отдельный номер базы). Без этих
переменных тесты пропускаются с явной причиной: ошибки подключения в тестах
не маскируются.

Проверяется поведение очереди: ``POST`` в API ставит задание, воркер в
burst-режиме доводит проверку до ``completed``, ошибка пайплайна даёт
``failed`` с кодом и повтором RQ, зависшая попытка забирается повторно, а
таймаут закрывает строку терминальным ``failed``.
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
from rq import Queue, SimpleWorker
from rq.job import Job, JobStatus
from rq.registry import ScheduledJobRegistry
from rq.timeouts import JobTimeoutException
from sqlalchemy import func, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ProgrammingError

from app import jobs, statuses
from app.database import create_database_engine, create_session_factory
from app.errors import QUEUE_UNAVAILABLE_MESSAGE, QueueUnavailableError
from app.migrations import apply_migrations
from app.models import UploadedCheck
from app.rq_queue import create_connection, enqueue_check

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
                    "WHERE datname = :name AND pid <> pg_backend_pid()"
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
) -> str:
    """Вставляет запись проверки в нужном состоянии очереди."""
    check_id = str(uuid4())
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO upload_check (id, status, created_at, thesis_filename, "
                "thesis_path, guidelines_filename, guidelines_path, attempts, "
                "started_at, error_message) VALUES (:id, :status, now(), "
                "'thesis.docx', '/data/thesis.docx', 'guide.docx', "
                "'/data/guide.docx', :attempts, :started_at, :error_message)"
            ),
            {
                "id": check_id,
                "status": status,
                "attempts": attempts,
                "started_at": started_at,
                "error_message": error_message,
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


def _run_worker(queue: Queue) -> None:
    """Обрабатывает очередь до опустошения в том же процессе."""
    worker = SimpleWorker([queue], connection=queue.connection)
    assert worker.work(burst=True) is True


def test_enqueue_creates_idempotent_job(checks_queue: Queue, monkeypatch) -> None:
    """job_id=check_id и повторная постановка не создают второе задание."""
    monkeypatch.setenv("PROCESSING_TIMEOUT", "42")
    job = enqueue_check("check-1", queue=checks_queue)

    assert job.id == "check-1"
    assert job.func_name == "app.jobs.run_check_job"
    assert job.timeout == 42
    assert job.retries_left == 2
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
    """Исключение помечает failed с кодом и оставляет повтор RQ."""
    check_id = _insert_check(engine)
    enqueue_check(check_id, queue=checks_queue)

    def broken(check_id, factory, storage_dir, *, expected_attempt):
        raise ValueError(r"не удалось открыть C:\Users\secret\thesis.docx")

    monkeypatch.setattr(jobs, "_run_pipeline", broken)
    _run_worker(checks_queue)

    row = _row(engine, check_id)
    assert row["status"] == statuses.STATUS_FAILED
    assert row["error_code"] == "internal_error"
    assert row["error_message"] and "thesis.docx" in row["error_message"]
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


def test_stale_processing_check_is_reclaimed(
    job_env, engine, session_factory
) -> None:
    """Зависшая processing-строка (attempts < MAX) забирается новой попыткой."""
    check_id = _insert_check(engine)
    with session_factory.begin() as session:
        assert jobs.start_attempt(session, check_id, timeout=600) == 1
    _age_started_at(engine, check_id, timedelta(minutes=11))

    with session_factory.begin() as session:
        assert jobs.start_attempt(session, check_id, timeout=600) == 2
    row = _row(engine, check_id)
    assert row["status"] == statuses.STATUS_PROCESSING
    assert row["attempts"] == 2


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
    """Колбэк on_failure при последней попытке закрывает строку timeout."""
    check_id = _insert_check(
        engine,
        status=statuses.STATUS_PROCESSING,
        attempts=statuses.MAX_ATTEMPTS,
        started_at=datetime.now(timezone.utc),
    )
    job = SimpleNamespace(id=check_id, args=[check_id])

    jobs.mark_job_failure(job, None, JobTimeoutException, JobTimeoutException())

    row = _row(engine, check_id)
    assert row["status"] == statuses.STATUS_FAILED
    assert row["error_code"] == statuses.STALE_ERROR_CODE
    assert "600" in (row["error_message"] or "")


def test_rq_timeout_callback_keeps_check_for_retry(
    job_env, engine, session_factory
) -> None:
    """Промежуточный таймаут оставляет processing: RQ выполнит повтор."""
    check_id = _insert_check(
        engine,
        status=statuses.STATUS_PROCESSING,
        attempts=1,
        started_at=datetime.now(timezone.utc),
    )
    job = SimpleNamespace(id=check_id, args=[check_id])

    jobs.mark_job_failure(job, None, JobTimeoutException, JobTimeoutException())

    row = _row(engine, check_id)
    assert row["status"] == statuses.STATUS_PROCESSING
    assert row["error_code"] is None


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
