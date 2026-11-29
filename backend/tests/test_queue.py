"""Тесты очереди проверок и воркера на тестовой PostgreSQL.

Модуль создаёт временную базу рядом с ``TEST_DATABASE_URL``, применяет
миграции и удаляет её после прогона. Без ``TEST_DATABASE_URL`` тесты
пропускаются. Основная проверка гонки — два соединения: пока первое держит
блокировку строки, второе не должно получить ту же задачу.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ProgrammingError

from app import queue
from app.database import create_database_engine, create_session_factory
from app.migrations import apply_migrations
from app.models import UploadedCheck
from app.worker import CheckWorker

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
BACKEND_ROOT = Path(__file__).resolve().parent.parent

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="Для тестов очереди задайте TEST_DATABASE_URL PostgreSQL",
)


@pytest.fixture(scope="module")
def database_url() -> str:
    """Создаёт временную базу с актуальной схемой и удаляет её после тестов."""
    url = make_url(TEST_DATABASE_URL or "")
    if not url.database:
        pytest.skip("TEST_DATABASE_URL не содержит имени базы")
    name = f"{url.database}_queue_{uuid4().hex[:8]}"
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


def _insert_check(
    engine,
    *,
    status: str = "uploaded",
    attempts: int = 0,
    started_at: datetime | None = None,
) -> str:
    """Вставляет запись проверки в нужном состоянии очереди."""
    check_id = str(uuid4())
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO upload_check (id, status, created_at, thesis_filename, "
                "thesis_path, guidelines_filename, guidelines_path, attempts, "
                "started_at) VALUES (:id, :status, now(), 'thesis.docx', "
                "'/data/thesis.docx', 'guide.docx', '/data/guide.docx', "
                ":attempts, :started_at)"
            ),
            {
                "id": check_id,
                "status": status,
                "attempts": attempts,
                "started_at": started_at,
            },
        )
    return check_id


def _queued_check(engine) -> str:
    """Вставляет проверку и ставит её в очередь через ``enqueue``."""
    check_id = _insert_check(engine)
    with create_session_factory(engine).begin() as session:
        assert queue.enqueue(session, check_id) is True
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
            text(
                "UPDATE upload_check SET started_at = now() - :age WHERE id = :id"
            ),
            {"age": age, "id": check_id},
        )


def test_enqueue_marks_check_queued_and_resets_attempts(engine, session_factory) -> None:
    """Постановка в очередь заполняет queued_at и сбрасывает счётчик попыток."""
    check_id = _insert_check(engine, status="failed", attempts=2)

    with session_factory.begin() as session:
        assert queue.enqueue(session, check_id) is True

    row = _row(engine, check_id)
    assert row["status"] == "queued"
    assert row["queued_at"] is not None
    assert row["attempts"] == 0
    assert row["error_code"] is None
    assert row["error_message"] is None

    with session_factory.begin() as session:
        assert queue.enqueue(session, str(uuid4())) is False


@pytest.mark.parametrize("terminal_status", ["failed", "completed"])
def test_enqueue_clears_previous_result_fields(
    engine, session_factory, terminal_status: str
) -> None:
    """Повторная постановка стирает результат и ошибки прошлого запуска."""
    check_id = _insert_check(engine, status=terminal_status, attempts=2)
    with engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE upload_check SET total_findings = 4, error_count = 1, "
                "warning_count = 2, advice_count = 1, unchecked_count = 1, "
                "report_path = '/data/results/report.json', "
                "annotated_path = '/data/results/annotated.docx', "
                "parse_mode = 'docx_only', ruleset_id = '5.3.0', "
                "error_code = 'parse_error', error_message = 'старая ошибка', "
                "stage = 'annotation' WHERE id = :id"
            ),
            {"id": check_id},
        )

    with session_factory.begin() as session:
        assert queue.enqueue(session, check_id) is True

    row = _row(engine, check_id)
    assert row["status"] == "queued"
    assert row["attempts"] == 0
    assert row["total_findings"] == 0
    assert row["error_count"] == 0
    assert row["warning_count"] == 0
    assert row["advice_count"] == 0
    assert row["unchecked_count"] == 0
    assert row["report_path"] is None
    assert row["annotated_path"] is None
    assert row["parse_mode"] is None
    assert row["ruleset_id"] is None
    assert row["error_code"] is None
    assert row["error_message"] is None
    assert row["stage"] is None
    assert row["started_at"] is None
    assert row["finished_at"] is None
    assert row["next_attempt_at"] is None


def test_claim_is_exclusive_for_two_connections(engine, session_factory) -> None:
    """Пока одна транзакция держит строку, вторая не получает ту же задачу."""
    check_id = _queued_check(engine)
    first = session_factory()
    second = session_factory()
    try:
        claimed = queue.claim_next(first)
        assert claimed is not None
        assert claimed.id == check_id
        assert claimed.attempts == 1

        # Первое соединение ещё не зафиксировало захват: строка заблокирована,
        # поэтому SKIP LOCKED должен пропустить её и вернуть None.
        assert queue.claim_next(second) is None

        first.commit()
        assert queue.claim_next(second) is None
    finally:
        first.close()
        second.close()

    assert _row(engine, check_id)["status"] == "processing"


def test_parallel_claims_have_exactly_one_winner(engine, session_factory) -> None:
    """Два потока одновременно претендуют на одну задачу: выигрывает ровно один."""
    check_id = _queued_check(engine)
    barrier = threading.Barrier(2)
    results: list[queue.ClaimedCheck | None] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def claim() -> None:
        try:
            barrier.wait(timeout=10)
            with session_factory.begin() as session:
                item = queue.claim_next(session)
            with lock:
                results.append(item)
        except BaseException as exc:  # noqa: BLE001 — ошибку покажем в тесте
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=claim) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)

    assert not errors, errors
    assert len(results) == 2
    winners = [item for item in results if item is not None]
    assert len(winners) == 1
    assert winners[0].id == check_id
    assert _row(engine, check_id)["attempts"] == 1


def test_claim_returns_none_for_empty_queue(engine, session_factory) -> None:
    """Пустая очередь не выдаёт задачу."""
    with session_factory.begin() as session:
        assert queue.claim_next(session) is None


def test_requeue_stale_returns_hung_check(engine, session_factory) -> None:
    """Зависшая задача возвращается в очередь с паузой до следующей попытки."""
    check_id = _queued_check(engine)
    with session_factory.begin() as session:
        assert queue.claim_next(session) is not None
    _age_started_at(engine, check_id, timedelta(minutes=11))

    with session_factory.begin() as session:
        recovery = queue.requeue_stale(session, timedelta(minutes=10))

    assert recovery.requeued == (check_id,)
    assert recovery.failed == ()
    row = _row(engine, check_id)
    assert row["status"] == "queued"
    assert row["attempts"] == 1
    assert row["started_at"] is None
    assert row["next_attempt_at"] is not None
    assert row["next_attempt_at"] > datetime.now(timezone.utc)

    # Пауза не истекла, поэтому задача ещё не выдаётся повторно.
    with session_factory.begin() as session:
        assert queue.claim_next(session) is None


def test_requeue_stale_fails_check_after_three_attempts(engine, session_factory) -> None:
    """После третьей попытки зависшая задача закрывается терминальным failed."""
    started_at = datetime.now(timezone.utc) - timedelta(minutes=11)
    check_id = _insert_check(
        engine, status="processing", attempts=queue.MAX_ATTEMPTS, started_at=started_at
    )

    with session_factory.begin() as session:
        recovery = queue.requeue_stale(session, timedelta(minutes=10))

    assert recovery.requeued == ()
    assert recovery.failed == (check_id,)
    row = _row(engine, check_id)
    assert row["status"] == "failed"
    assert row["error_code"] == queue.STALE_ERROR_CODE
    assert row["error_message"]
    assert row["finished_at"] is not None
    assert row["next_attempt_at"] is None


def test_mark_completed_writes_times_and_counts(engine, session_factory) -> None:
    """Завершение проверки пишет времена, счётчики и пути артефактов."""
    check_id = _queued_check(engine)
    with session_factory.begin() as session:
        assert queue.claim_next(session) is not None

    with session_factory.begin() as session:
        assert (
            queue.mark_completed(
                session,
                check_id,
                total_findings=7,
                error_count=2,
                warning_count=3,
                advice_count=1,
                unchecked_count=1,
                report_path="/data/results/report.json",
                annotated_path="/data/results/annotated.docx",
                parse_mode="docx_only",
                ruleset_id="5.3.0",
            )
            is True
        )

    row = _row(engine, check_id)
    assert row["status"] == "completed"
    assert row["attempts"] == 1
    assert row["started_at"] is not None
    assert row["finished_at"] is not None
    assert row["finished_at"] >= row["started_at"]
    assert row["stage"] is None
    assert row["next_attempt_at"] is None
    assert row["error_code"] is None
    assert row["error_message"] is None
    assert row["total_findings"] == 7
    assert row["error_count"] == 2
    assert row["warning_count"] == 3
    assert row["advice_count"] == 1
    assert row["unchecked_count"] == 1
    assert row["report_path"] == "/data/results/report.json"
    assert row["annotated_path"] == "/data/results/annotated.docx"
    assert row["parse_mode"] == "docx_only"
    assert row["ruleset_id"] == "5.3.0"


def test_mark_completed_rejects_lost_ownership(engine, session_factory) -> None:
    """Токен первой попытки не может завершить задачу после повторного захвата."""
    check_id = _queued_check(engine)
    with session_factory.begin() as session:
        first = queue.claim_next(session)
    assert first is not None and first.attempts == 1

    # Имитируем возврат зависшей задачи: второй захват получает attempts=2.
    _age_started_at(engine, check_id, timedelta(minutes=11))
    with session_factory.begin() as session:
        assert queue.requeue_stale(session, timedelta(minutes=10)).requeued == (
            check_id,
        )
    # Снимаем паузу повтора, чтобы второй захват состоялся сразу.
    with session_factory.begin() as session:
        check = session.get(UploadedCheck, check_id)
        assert check is not None
        check.next_attempt_at = datetime.now(timezone.utc)
    with session_factory.begin() as session:
        second = queue.claim_next(session)
    assert second is not None and second.attempts == 2

    with session_factory.begin() as session:
        assert (
            queue.mark_completed(
                session,
                check_id,
                expected_attempt=first.attempts,
                total_findings=999,
            )
            is False
        )
    row = _row(engine, check_id)
    assert row["status"] == "processing"
    assert row["attempts"] == 2
    assert row["total_findings"] == 0

    with session_factory.begin() as session:
        assert (
            queue.mark_completed(
                session,
                check_id,
                expected_attempt=second.attempts,
                total_findings=5,
            )
            is True
        )
    row = _row(engine, check_id)
    assert row["status"] == "completed"
    assert row["attempts"] == 2
    assert row["total_findings"] == 5


def test_mark_failed_rejects_lost_ownership(engine, session_factory) -> None:
    """Проигравший не может перевести чужую processing-попытку в failed."""
    check_id = _queued_check(engine)
    with session_factory.begin() as session:
        claimed = queue.claim_next(session)
    assert claimed is not None

    with session_factory.begin() as session:
        assert (
            queue.mark_failed(
                session,
                check_id,
                "internal_error",
                "старый исполнитель",
                expected_attempt=claimed.attempts + 1,
            )
            is False
        )
    row = _row(engine, check_id)
    assert row["status"] == "processing"
    assert row["error_code"] is None
    assert row["error_message"] is None


def test_worker_processes_check_with_runner(engine, session_factory) -> None:
    """Воркер забирает задачу, зовёт runner и переносит итог в запись проверки."""
    check_id = _queued_check(engine)
    seen: list[str] = []

    def runner(claimed_id: str) -> dict[str, object]:
        seen.append(claimed_id)
        return {
            "total_findings": 4,
            "error_count": 1,
            "warning_count": 2,
            "advice_count": 1,
            "report_path": "/data/results/report.json",
            "annotated_path": "/data/results/annotated.docx",
            "parse_mode": "docx_only",
            "ruleset_id": "5.3.0",
        }

    worker = CheckWorker(session_factory, runner=runner, poll_interval=0.01)
    assert worker.run_once() is True
    assert seen == [check_id]

    row = _row(engine, check_id)
    assert row["status"] == "completed"
    assert row["attempts"] == 1
    assert row["finished_at"] is not None
    assert row["total_findings"] == 4
    assert row["error_count"] == 1
    assert row["report_path"] == "/data/results/report.json"
    assert row["ruleset_id"] == "5.3.0"

    # Очередь пуста: следующий цикл ничего не берёт.
    assert worker.run_once() is False


def test_worker_marks_check_failed_when_runner_raises(engine, session_factory) -> None:
    """Ошибка пайплайна закрывает задачу терминальным failed с кодом и текстом."""
    check_id = _queued_check(engine)

    class PipelineError(Exception):
        error_code = "parse_error"
        error_message = "Не удалось разобрать документ"

    def runner(_: str) -> None:
        with session_factory.begin() as session:
            session.execute(
                text("UPDATE upload_check SET stage = 'rules' WHERE id = :id"),
                {"id": check_id},
            )
        raise PipelineError("внутренности пайплайна")

    worker = CheckWorker(session_factory, runner=runner, poll_interval=0.01)
    assert worker.run_once() is True

    row = _row(engine, check_id)
    assert row["status"] == "failed"
    assert row["stage"] == "rules"
    assert row["error_code"] == "parse_error"
    assert row["error_message"] == "Не удалось разобрать документ"
    assert row["finished_at"] is not None
    assert row["next_attempt_at"] is None


def test_worker_sanitizes_paths_in_failure_message(engine, session_factory) -> None:
    """Текст ошибки воркера не отдаёт абсолютные пути через API."""
    check_id = _queued_check(engine)

    class PipelineError(Exception):
        error_code = "parse_error"
        error_message = (
            r"Failed to open file 'C:\\secret\\thesis.pdf' and /var/tmp/other.pdf"
        )

    def runner(_: str) -> None:
        raise PipelineError("внутренности пайплайна")

    worker = CheckWorker(session_factory, runner=runner, poll_interval=0.01)
    assert worker.run_once() is True

    message = _row(engine, check_id)["error_message"]
    assert "C:\\" not in message
    assert "secret" not in message
    assert "/var/tmp" not in message
    assert "thesis.pdf" in message


def test_worker_cleans_orphaned_temp_dirs_on_start(
    engine, session_factory, tmp_path: Path
) -> None:
    """Первый цикл воркера убирает старый временный каталог и не трогает свежий."""
    storage_dir = tmp_path / "storage"
    results = storage_dir / "results"
    results.mkdir(parents=True)
    old_tmp = results / ".tmp-deadbeef"
    fresh_tmp = results / ".tmp-fresh"
    winner = results / "check-winner"
    for path in (old_tmp, fresh_tmp, winner):
        path.mkdir()
    (winner / "report.json").write_text("{}", encoding="utf-8")

    old_time = time.time() - 100
    os.utime(old_tmp, (old_time, old_time))
    os.utime(winner, (old_time, old_time))

    worker = CheckWorker(
        session_factory,
        runner=lambda _: None,
        storage_dir=storage_dir,
        poll_interval=0.01,
        processing_timeout=10,
    )
    assert worker.run_once() is False

    assert not old_tmp.exists()
    assert fresh_tmp.exists()
    assert (winner / "report.json").is_file()


def test_worker_stops_without_starting_cycles(session_factory) -> None:
    """Запрос остановки завершает цикл потоков без обработки задач."""
    worker = CheckWorker(session_factory, runner=lambda _: None, poll_interval=0.01)
    worker.request_stop()
    started = time.monotonic()
    worker.run_forever()
    assert time.monotonic() - started < 5


def test_worker_requires_storage_for_default_pipeline(session_factory) -> None:
    """Без runner и storage_dir воркер не может вызвать пайплайн по умолчанию."""
    with pytest.raises(ValueError, match="storage_dir"):
        CheckWorker(session_factory)


@pytest.mark.skipif(
    os.name != "posix", reason="SIGTERM проверяется только на POSIX-платформах"
)
def test_worker_exits_zero_on_sigterm(database_url: str, tmp_path: Path) -> None:
    """Процесс ``python -m app.worker`` штатно завершается по SIGTERM."""
    import select
    import signal

    env = os.environ.copy()
    env.update(
        {
            "DATABASE_URL": database_url,
            "UPLOAD_STORAGE_DIR": str(tmp_path / "storage"),
            "POLL_INTERVAL": "0.1",
            "WORKER_CONCURRENCY": "1",
            "PYTHONUNBUFFERED": "1",
        }
    )
    process = subprocess.Popen(
        [sys.executable, "-m", "app.worker"],
        cwd=str(BACKEND_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    assert process.stdout is not None
    try:
        deadline = time.monotonic() + 20
        output = ""
        while "worker started" not in output and time.monotonic() < deadline:
            ready, _, _ = select.select([process.stdout], [], [], 0.5)
            if not ready:
                if process.poll() is not None:
                    break
                continue
            line = process.stdout.readline()
            if not line:
                break
            output += line

        assert "worker started" in output, output
        process.send_signal(signal.SIGTERM)
        rest, _ = process.communicate(timeout=20)
        output += rest
        assert process.returncode == 0, output
        assert "worker stopped" in output
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)
