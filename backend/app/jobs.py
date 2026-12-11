"""RQ-задача проверки: состояние в ``upload_check``, работа — в пайплайне.

Очередь RQ хранит только задание и его повторы; источником правды о статусе,
попытках и результате остаётся строка ``upload_check``. Каждый запуск сначала
получает fencing-токен — увеличенный ``attempts`` — и передаёт его в
``services.check_pipeline.run_check``, поэтому устаревший исполнитель не
может перезаписать чужой результат.

Исключение пайплайна помечает проверку ``failed`` (код и безопасный текст
ошибки) и перебрасывается дальше: RQ по политике ``rq.Retry`` повторит задачу,
а повторный запуск снова переведёт строку в ``processing``.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit, urlunsplit

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from rq.timeouts import JobTimeoutException

from . import statuses
from .database import create_database_engine, create_session_factory
from .errors import (
    CheckNotFoundError,
    OwnershipLostError,
    error_retryable,
    failure_details,
    sanitize_failure_message,
)
from .models import UploadedCheck

LOGGER = logging.getLogger(__name__)

#: Каталог хранилища по умолчанию (совпадает с API и compose).
DEFAULT_STORAGE_DIR = "data/checks"

#: Сигнатура функции пайплайна и тестовых подмен.
Runner = Callable[..., Any]

_ENGINE_LOCK = threading.Lock()
_ENGINES: dict[str, Engine] = {}


def positive_float(raw: str | None, default: float) -> float:
    """Разбирает положительное число из env, иначе возвращает ``default``."""
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError:
        LOGGER.warning("Некорректное числовое значение %r, использую %s", raw, default)
        return default
    if value <= 0:
        LOGGER.warning("Числовое значение %r должно быть > 0, использую %s", raw, default)
        return default
    return value


def processing_timeout() -> float:
    """Сколько секунд задача может оставаться ``processing`` (env PROCESSING_TIMEOUT)."""
    return positive_float(
        os.environ.get("PROCESSING_TIMEOUT"), statuses.DEFAULT_PROCESSING_TIMEOUT
    )


def reaper_interval() -> float:
    """Как часто запускать реапер (env REAPER_INTERVAL, по умолчанию 60 с)."""
    return positive_float(
        os.environ.get("REAPER_INTERVAL"), statuses.DEFAULT_REAPER_INTERVAL
    )


def check_timeout() -> float:
    """Ограничение времени пайплайна для диагностики (env CHECK_TIMEOUT)."""
    return positive_float(
        os.environ.get("CHECK_TIMEOUT"), statuses.DEFAULT_CHECK_TIMEOUT
    )


def database_url() -> str:
    """Возвращает ``DATABASE_URL`` или объясняет, чего не хватает."""
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError(
            "Для обработки проверок задайте DATABASE_URL PostgreSQL "
            "(например, postgresql+psycopg://user:password@db:5432/vkr_checker_db)"
        )
    return url


def redacted_database_url() -> str:
    """``DATABASE_URL`` без пароля — для логов воркера."""
    try:
        parts = urlsplit(database_url())
    except RuntimeError:
        return "<DATABASE_URL не задан>"
    if parts.password is None:
        return urlunsplit(parts)
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    netloc = f"{parts.username or ''}:***@{host}"
    if parts.port:
        netloc = f"{netloc}:{parts.port}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def get_session_factory(url: str | None = None) -> sessionmaker:
    """Фабрика сессий для RQ-воркера; движок переиспользуется по URL."""
    resolved = url or database_url()
    with _ENGINE_LOCK:
        engine = _ENGINES.get(resolved)
        if engine is None:
            engine = create_database_engine(resolved)
            _ENGINES[resolved] = engine
    return create_session_factory(engine)


def dispose_engines() -> None:
    """Закрывает закэшированные движки (нужно тестам и штатной остановке)."""
    with _ENGINE_LOCK:
        engines = list(_ENGINES.values())
        _ENGINES.clear()
    for engine in engines:
        engine.dispose()


def storage_root(storage_dir: str | Path | None = None) -> Path:
    """Корень хранилища из аргумента или ``UPLOAD_STORAGE_DIR``."""
    value = storage_dir or os.environ.get("UPLOAD_STORAGE_DIR", DEFAULT_STORAGE_DIR)
    return Path(value).expanduser().resolve()


def _stale_before(timeout: float) -> datetime:
    """Граница, раньше которой ``processing`` считается зависшей."""
    return datetime.now(timezone.utc) - timedelta(seconds=float(timeout))


def start_attempt(
    session: Session,
    check_id: str,
    *,
    timeout: float | None = None,
) -> int | None:
    """Начинает новую попытку и возвращает её fencing-токен.

    Попытка разрешена для ``queued``/``failed`` (кроме ``failed`` с кодом
    ``timeout`` — такая строка терминальна). Строка в ``processing`` новую
    попытку не получает: если она висит дольше ``timeout``, это таймаут RQ или
    упавший воркер, и она закрывается терминальным ``failed`` с кодом
    ``timeout``. После ``statuses.MAX_ATTEMPTS`` попыток новый запуск тоже не
    начинается.

    ``None`` означает, что задача не готова к запуску (уже обрабатывается,
    завершена, закрыта по таймауту или не найдена — последнее поднимает
    ``CheckNotFoundError``).
    """
    resolved_timeout = processing_timeout() if timeout is None else float(timeout)
    if resolved_timeout <= 0:
        raise ValueError("timeout должен быть положительным")
    stale_before = _stale_before(resolved_timeout)
    # Проверка, закрытая по таймауту, терминальна: отложенный повтор RQ не
    # должен «воскрешать» её. Повторная отправка пользователем сбрасывает
    # error_code через reset_for_rerun и снова делает строку queued.
    runnable = and_(
        UploadedCheck.status.in_(tuple(statuses.RUNNABLE_STATUSES)),
        or_(
            UploadedCheck.error_code.is_(None),
            UploadedCheck.error_code != statuses.STALE_ERROR_CODE,
        ),
    )
    statement = (
        update(UploadedCheck)
        .where(
            UploadedCheck.id == check_id,
            runnable,
            func.coalesce(UploadedCheck.attempts, 0) < statuses.MAX_ATTEMPTS,
        )
        .values(
            status=statuses.STATUS_PROCESSING,
            attempts=func.coalesce(UploadedCheck.attempts, 0) + 1,
            started_at=datetime.now(timezone.utc),
            finished_at=None,
            next_attempt_at=None,
            stage=None,
            error_code=None,
            error_message=None,
        )
        .returning(UploadedCheck.attempts)
        .execution_options(synchronize_session=False)
    )
    attempts = session.execute(statement).scalar_one_or_none()
    if attempts is not None:
        return int(attempts)

    check = session.scalar(
        select(UploadedCheck)
        .where(UploadedCheck.id == check_id)
        .execution_options(populate_existing=True)
    )
    if check is None:
        raise CheckNotFoundError(f"проверка {check_id} не найдена в upload_check")
    if (
        check.status == statuses.STATUS_PROCESSING
        and check.started_at is not None
        and check.started_at < stale_before
    ):
        # Не перехватываем строку новой попыткой: processing дольше таймаута —
        # это либо RQ-таймаут, либо упавший воркер. И то, и другое терминально.
        mark_timed_out(session, check_id, timeout=resolved_timeout, require_stale=True)
        LOGGER.warning(
            "Проверка %s висит в processing дольше %s с — закрыта по таймауту",
            check_id,
            int(round(resolved_timeout)),
        )
    return None


def mark_failed(
    session: Session,
    check_id: str,
    code: str,
    message: str,
    *,
    expected_attempt: int | None = None,
) -> bool:
    """Переводит проверку в терминальный ``failed`` с кодом и текстом ошибки.

    При заданном ``expected_attempt`` обновляется только своя попытка в
    ``processing``: проигравший исполнитель не трогает чужую строку.
    """
    statement = update(UploadedCheck).where(UploadedCheck.id == check_id)
    if expected_attempt is not None:
        statement = statement.where(
            UploadedCheck.status == statuses.STATUS_PROCESSING,
            UploadedCheck.attempts == expected_attempt,
        )
    result = session.execute(
        statement.values(
            status=statuses.STATUS_FAILED,
            finished_at=datetime.now(timezone.utc),
            next_attempt_at=None,
            error_code=str(code)[:64],
            error_message=message,
        ).execution_options(synchronize_session=False)
    )
    return result.rowcount > 0


def mark_timed_out(
    session: Session,
    check_id: str,
    *,
    timeout: float | None = None,
    require_stale: bool = False,
) -> bool:
    """Закрывает ``processing``-проверку ошибкой ``timeout``.

    Таймаут терминален: строка сразу получает ``failed``/``timeout``, а не
    остаётся в ``processing`` до следующего повтора. Поэтому повтор RQ,
    поставленный планировщиком, при запуске увидит ``error_code=timeout`` и
    пропустит задачу (см. :func:`start_attempt`).

    ``require_stale=True`` обновляет строку, только если она действительно
    зависла дольше ``timeout`` (вызывается из ``start_attempt``).
    """
    resolved_timeout = processing_timeout() if timeout is None else float(timeout)
    attempts = session.scalar(
        select(func.coalesce(UploadedCheck.attempts, 0)).where(
            UploadedCheck.id == check_id
        )
    )
    statement = update(UploadedCheck).where(
        UploadedCheck.id == check_id,
        UploadedCheck.status == statuses.STATUS_PROCESSING,
    )
    if require_stale:
        statement = statement.where(
            UploadedCheck.started_at.is_not(None),
            UploadedCheck.started_at < _stale_before(resolved_timeout),
        )
    result = session.execute(
        statement.values(
            status=statuses.STATUS_FAILED,
            finished_at=datetime.now(timezone.utc),
            next_attempt_at=None,
            error_code=statuses.STALE_ERROR_CODE,
            error_message=statuses.reaper_timeout_message(
                resolved_timeout, int(attempts or 1)
            ),
        ).execution_options(synchronize_session=False)
    )
    return result.rowcount > 0


def reset_for_rerun(session: Session, check_id: str) -> bool:
    """Возвращает проверку в ``queued`` и стирает следы прошлого запуска.

    Используется повторной постановкой в очередь: находки и артефакты
    заменяются пайплайном, а счётчики и ошибки должны начаться с нуля.
    """
    result = session.execute(
        update(UploadedCheck)
        .where(UploadedCheck.id == check_id)
        .values(
            status=statuses.STATUS_QUEUED,
            queued_at=func.now(),
            next_attempt_at=None,
            started_at=None,
            finished_at=None,
            stage=None,
            error_code=None,
            error_message=None,
            total_findings=0,
            error_count=0,
            warning_count=0,
            advice_count=0,
            unchecked_count=0,
            report_path=None,
            annotated_path=None,
            parse_mode=None,
            ruleset_id=None,
            attempts=0,
        )
        .execution_options(synchronize_session=False)
    )
    return result.rowcount > 0


def _run_pipeline(
    check_id: str,
    session_factory: sessionmaker,
    storage_dir: Path,
    *,
    expected_attempt: int,
) -> Any:
    """Лениво импортирует тяжёлый пайплайн и запускает проверку."""
    from services.check_pipeline import run_check

    return run_check(
        check_id,
        session_factory,
        storage_dir,
        expected_attempt=expected_attempt,
    )


def run_check_job(
    check_id: str,
    *,
    session_factory: sessionmaker | None = None,
    storage_dir: str | Path | None = None,
    runner: Runner | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """RQ-задача ``run_check_job(check_id)``.

    Выставляет ``processing``/``started_at``/``attempts``, вызывает пайплайн с
    fencing-токеном и возвращает краткий итог. При исключении помечает строку
    ``failed`` и перебрасывает исключение, чтобы RQ выполнил повтор.

    Аргументы ``session_factory``, ``storage_dir``, ``runner`` и ``timeout``
    нужны тестам; в RQ передаётся только ``check_id``, остальное берётся из
    ``DATABASE_URL`` и ``UPLOAD_STORAGE_DIR``.
    """
    factory = session_factory or get_session_factory()
    storage = storage_root(storage_dir)
    with factory.begin() as session:
        attempts = start_attempt(session, check_id, timeout=timeout)
    if attempts is None:
        LOGGER.info(
            "Проверка %s пропущена: задача уже обрабатывается или завершена",
            check_id,
            extra={"check_id": check_id, "stage": "start", "status": "skipped"},
        )
        return {"check_id": check_id, "status": "skipped", "attempts": None}

    resolved_timeout = int(processing_timeout() if timeout is None else timeout)
    LOGGER.info(
        "Проверка %s: начата попытка %s из %s (стадия запуска, таймаут %s c)",
        check_id,
        attempts,
        statuses.MAX_ATTEMPTS,
        resolved_timeout,
        extra={
            "check_id": check_id,
            "stage": "start",
            "attempts": attempts,
            "timeout": resolved_timeout,
            "status": statuses.STATUS_PROCESSING,
        },
    )
    started = time.monotonic()
    pipeline = runner or _run_pipeline
    try:
        result = pipeline(
            check_id,
            factory,
            storage,
            expected_attempt=attempts,
        )
    except OwnershipLostError:
        # Строку уже забрал другой исполнитель: не помечаем failed и не
        # повторяем задачу, иначе повтор отнял бы её у победителя.
        LOGGER.warning(
            "Проверка %s: попытка %s потеряла владение, результат не записан",
            check_id,
            attempts,
            extra={
                "check_id": check_id,
                "stage": "publish",
                "attempts": attempts,
                "status": "ownership_lost",
            },
        )
        return {
            "check_id": check_id,
            "status": "ownership_lost",
            "attempts": attempts,
        }
    except JobTimeoutException:
        # Таймаут — не ошибка пайплайна: строку закрывает колбэк
        # app.jobs.mark_job_failure (или реапер, если воркер убит). Здесь
        # нельзя помечать internal_error, иначе терминальный timeout потеряется.
        LOGGER.warning(
            "Проверка %s: попытка %s прервана таймаутом RQ; закрываю как timeout",
            check_id,
            attempts,
            extra={
                "check_id": check_id,
                "stage": "timeout",
                "attempts": attempts,
                "status": statuses.STATUS_PROCESSING,
            },
        )
        raise
    except Exception as exc:
        code, message = failure_details(exc)
        safe_message = sanitize_failure_message(message, storage_dir=storage)
        retryable = error_retryable(code)
        with factory.begin() as session:
            marked = mark_failed(
                session,
                check_id,
                code,
                safe_message,
                expected_attempt=attempts,
            )
        LOGGER.exception(
            "Проверка %s: попытка %s завершилась ошибкой %s%s; %s",
            check_id,
            attempts,
            code,
            "" if marked else " (строка уже принадлежит другой попытке)",
            "RQ повторит задачу" if retryable else "повтор не нужен: ошибка постоянная",
            extra={
                "check_id": check_id,
                "stage": "error",
                "attempts": attempts,
                "error_code": code,
                "status": statuses.STATUS_FAILED,
            },
        )
        if not retryable:
            # Неретраибельная ошибка (например, corrupted_docx): строка уже
            # терминально failed, поэтому не отдаём исключение RQ — иначе он
            # сделает две лишние попытки, которые ничего не изменят.
            return {
                "check_id": check_id,
                "status": statuses.STATUS_FAILED,
                "attempts": attempts,
                "error_code": code,
            }
        raise

    status = str(getattr(result, "status", statuses.STATUS_COMPLETED))
    duration = time.monotonic() - started
    if status == statuses.STATUS_FAILED:
        LOGGER.warning(
            "Проверка %s: попытка %s завершилась failed (%s) за %.1f c",
            check_id,
            attempts,
            statuses.status_label(statuses.STATUS_FAILED),
            duration,
            extra={
                "check_id": check_id,
                "stage": "done",
                "attempts": attempts,
                "duration": round(duration, 3),
                "error_code": getattr(result, "error_code", None),
                "status": statuses.STATUS_FAILED,
            },
        )
    else:
        LOGGER.info(
            "Проверка %s: попытка %s завершилась %s (%s) за %.1f c",
            check_id,
            attempts,
            status,
            statuses.status_label(status),
            duration,
            extra={
                "check_id": check_id,
                "stage": "done",
                "attempts": attempts,
                "duration": round(duration, 3),
                "status": status,
            },
        )
    return {
        "check_id": check_id,
        "status": status,
        "attempts": attempts,
        "duration_seconds": round(duration, 3),
    }


def reap_stale_checks(
    session: Session,
    *,
    timeout: float | None = None,
) -> list[str]:
    """Закрывает зависшие ``processing``-строки как терминальный ``failed/timeout``.

    Реапер видит строки по ``upload_check`` (не по RQ): ``status=processing`` и
    ``started_at`` старше ``PROCESSING_TIMEOUT``. Так закрываются и задания,
    чей воркер упал (``AbandonedJobError``, нет колбэка), и промежуточные
    таймауты RQ, чей отложенный повтор уже не может начать новую попытку.

    Возвращает id закрытых проверок. Каждое закрытие пишется в лог.
    """
    resolved_timeout = processing_timeout() if timeout is None else float(timeout)
    stale_before = _stale_before(resolved_timeout)
    rows = session.execute(
        select(UploadedCheck.id, func.coalesce(UploadedCheck.attempts, 0)).where(
            UploadedCheck.status == statuses.STATUS_PROCESSING,
            UploadedCheck.started_at.is_not(None),
            UploadedCheck.started_at < stale_before,
        )
    ).all()
    closed: list[str] = []
    for check_id, attempts in rows:
        result = session.execute(
            update(UploadedCheck)
            .where(
                UploadedCheck.id == check_id,
                UploadedCheck.status == statuses.STATUS_PROCESSING,
                UploadedCheck.started_at.is_not(None),
                UploadedCheck.started_at < stale_before,
            )
            .values(
                status=statuses.STATUS_FAILED,
                finished_at=datetime.now(timezone.utc),
                next_attempt_at=None,
                error_code=statuses.STALE_ERROR_CODE,
                error_message=statuses.reaper_timeout_message(
                    resolved_timeout, int(attempts or 1)
                ),
            )
            .execution_options(synchronize_session=False)
        )
        if result.rowcount:
            closed.append(str(check_id))
            LOGGER.warning(
                "Реапер: проверка %s закрыта как timeout — processing дольше %s с "
                "(попыток: %s); воркер, вероятно, упал или превысил таймаут",
                check_id,
                int(round(resolved_timeout)),
                attempts,
                extra={
                    "check_id": str(check_id),
                    "stage": "reaper",
                    "attempts": int(attempts or 0),
                    "status": statuses.STATUS_FAILED,
                    "error_code": statuses.STALE_ERROR_CODE,
                },
            )
    return closed


def reap_stale_checks_job() -> dict[str, Any]:
    """RQ-задача технического обслуживания: закрыть зависшие проверки.

    Запускается планировщиком RQ (``enqueue_in`` + ``with_scheduler=True``)
    и после работы ставит следующий запуск через ``REAPER_INTERVAL`` секунд.
    Если закрывать нечего, задача всё равно перепланирует себя — цепочка
    реапера живёт, пока жив воркер проверок.
    """
    closed: list[str] = []
    try:
        factory = get_session_factory()
        with factory.begin() as session:
            closed = reap_stale_checks(session)
        LOGGER.info(
            "Реапер завершён: закрыто проверок — %s", len(closed),
            extra={"stage": "reaper", "closed": len(closed)},
        )
    finally:
        _reschedule_reaper()
    return {"closed": closed, "count": len(closed)}


def _reschedule_reaper() -> None:
    """Планирует следующий запуск реапера; ошибки Redis не роняют задание."""
    try:
        from rq import get_current_job

        from . import rq_queue

        current = get_current_job()
        queue_name = current.origin if current is not None else None
        rq_queue.ensure_reaper_scheduled(name=queue_name)
    except Exception:  # noqa: BLE001 — обслуживание не должно ронять воркер
        LOGGER.exception("Не удалось запланировать следующий запуск реапера")


def mark_job_failure(
    job: Any,
    connection: Any,
    exc_type: type[BaseException],
    exc_value: BaseException,
    traceback: Any = None,
) -> None:
    """Колбэк RQ ``on_failure(job, connection, type, value, tb)``: закрывает проверку после таймаута.

    Таймаут терминален: строка сразу получает ``failed`` с кодом ``timeout``,
    независимо от номера попытки. Отложенный повтор RQ, если он уже был
    поставлен, при запуске пропустит строку (``start_attempt`` не воскрешает
    ``failed/timeout``), а реапер закроет случай, когда воркер убит и колбэк
    не успел выполниться.

    Обычные исключения уже обрабатывает ``run_check_job``, поэтому здесь они
    пропускаются.
    """
    try:
        from rq.timeouts import JobTimeoutException
    except Exception:  # pragma: no cover - rq обязателен для воркера
        return
    if not exc_type or not issubclass(exc_type, JobTimeoutException):
        return
    check_id = str(job.args[0]) if getattr(job, "args", None) else str(job.id)
    try:
        factory = get_session_factory()
        with factory.begin() as session:
            closed = mark_timed_out(session, check_id)
        if closed:
            LOGGER.warning(
                "Проверка %s закрыта по таймауту RQ как failed/timeout", check_id,
                extra={
                    "check_id": check_id,
                    "stage": "timeout",
                    "status": statuses.STATUS_FAILED,
                    "error_code": statuses.STALE_ERROR_CODE,
                },
            )
        else:
            LOGGER.warning(
                "Проверка %s: таймаут RQ, но строка уже не processing — ничего не меняю",
                check_id,
            )
    except Exception:  # noqa: BLE001 — колбэк не должен ронять воркер
        LOGGER.exception("Не удалось зафиксировать таймаут проверки %s", check_id)
