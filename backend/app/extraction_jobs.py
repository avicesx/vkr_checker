"""RQ-задание извлечения правил из методички: оркестрация шагов и статусов.

Точка входа воркера — :func:`run_extraction_job` (её имя записано в
``app.rq_queue.EXTRACTION_JOB_FUNCTION``, RQ загружает функцию по строке).
Колбэк терминального таймаута — :func:`mark_extraction_failure`.

Жизненный цикл строки ``extraction_job``::

    queued -> processing -> completed
                          -> failed (код из app.errors)

Шаги ``parse_guidelines``, ``extract``, ``validate``, ``save`` выполняет
:mod:`extraction.runner`; здесь — смена стадии, номер попытки, длительности
этапов в логах и запись ``result.json``. Повторов у извлечения нет: оно
дорогое, а повтор оформляется новым POST (см. ``app.rq_queue``).

Каждый запуск сначала атомарно захватывает строку (:func:`start_extraction_attempt`)
и получает fencing-токен ``attempts``: ``completed`` не перезапускается, свежий
``processing`` не отбирается, а зависшая попытка старше ``EXTRACTION_TIMEOUT``
перехватывается. Все дальнейшие записи (стадии, ``completed``, ``failed`` и
колбэк таймаута) сверяют токен, поэтому поздний исполнитель не может
перезаписать чужой результат.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import and_, func, or_, select, update

from api.extraction_store import ExtractionStore
from app import statuses
from app.errors import DEFAULT_ERROR_CODE, error_message
from app.jobs import get_session_factory, storage_root
from app.logging_config import structured_extra
from app.models.extraction_job import ExtractionJob
from app.rq_queue import extraction_timeout
from extraction import runner
from extraction.errors import (
    EXTRACTION_TIMEOUT_MESSAGE,
    ExtractionError,
    ExtractionTimeoutError,
)
from extraction.ml_adapter import extraction_model, ollama_base_url
from services.guideline_registry import (
    RulesetRegistryError,
    register_extracted_ruleset,
)

LOGGER = logging.getLogger(__name__)


def _now() -> datetime:
    """Текущее время в UTC (в БД все метки времени с таймзоной)."""
    return datetime.now(timezone.utc)


def _load_job(factory: Any, extraction_id: str) -> ExtractionJob | None:
    """Читает строку извлечения; ``None`` — записи нет (удалена или не создана)."""
    with factory() as session:
        return session.scalar(
            select(ExtractionJob).where(ExtractionJob.id == extraction_id)
        )


def _update_job(
    factory: Any,
    extraction_id: str,
    *,
    expected_attempts: int | None = None,
    expected_status: str | None = None,
    **values: Any,
) -> bool:
    """Обновляет строку извлечения и сообщает, применилось ли изменение.

    ``expected_attempts`` — fencing-токен: UPDATE проходит, только если в
    строке всё ещё записана та же попытка. ``expected_status`` дополнительно
    требует текущий статус (например, ``processing`` для терминальной ошибки).
    ``False`` означает, что строки нет или её уже забрала другая попытка.
    """
    statement = update(ExtractionJob).where(ExtractionJob.id == extraction_id)
    if expected_attempts is not None:
        statement = statement.where(
            func.coalesce(ExtractionJob.attempts, 0) == expected_attempts
        )
    if expected_status is not None:
        statement = statement.where(ExtractionJob.status == expected_status)
    with factory.begin() as session:
        result = session.execute(
            statement.values(**values).execution_options(synchronize_session=False)
        )
        return result.rowcount > 0


def _stale_before(timeout: float) -> datetime:
    """Граница, раньше которой ``processing`` считается зависшей."""
    return _now() - timedelta(seconds=float(timeout))


def start_extraction_attempt(
    factory: Any,
    extraction_id: str,
    *,
    timeout: float | None = None,
) -> int | None:
    """Атомарно захватывает извлечение и возвращает fencing-токен ``attempts``.

    Захват разрешён для ``queued``/``failed`` и для ``processing``, зависшей
    дольше ``timeout`` (RQ мог убить воркер по ``job_timeout``, не записав
    ошибку). ``completed`` не перезапускается, а свежий ``processing`` не
    отбирается у работающего воркера.

    ``None`` — задание уже выполняется или завершено: вызывающий код должен
    завершиться no-op, не трогая строку.
    """
    resolved_timeout = extraction_timeout() if timeout is None else float(timeout)
    if resolved_timeout <= 0:
        raise ValueError("timeout должен быть положительным")
    runnable = or_(
        ExtractionJob.status.in_(
            (statuses.STATUS_QUEUED, statuses.STATUS_FAILED)
        ),
        and_(
            ExtractionJob.status == statuses.STATUS_PROCESSING,
            ExtractionJob.started_at.is_not(None),
            ExtractionJob.started_at < _stale_before(resolved_timeout),
        ),
    )
    statement = (
        update(ExtractionJob)
        .where(ExtractionJob.id == extraction_id, runnable)
        .values(
            status=statuses.STATUS_PROCESSING,
            stage=runner.STAGE_PARSE,
            started_at=_now(),
            attempts=func.coalesce(ExtractionJob.attempts, 0) + 1,
            finished_at=None,
            error_code=None,
            error_message=None,
        )
        .returning(ExtractionJob.attempts)
        .execution_options(synchronize_session=False)
    )
    with factory.begin() as session:
        return session.execute(statement).scalar_one_or_none()


def _relative_result_path(store: ExtractionStore, result_path: Path) -> str:
    """Путь результата относительно корня хранилища (он же отдаётся в API)."""
    try:
        return result_path.resolve().relative_to(store.storage_dir.resolve()).as_posix()
    except (OSError, ValueError):  # pragma: no cover - защита от нестандартных путей
        return str(result_path)


class _CompletionSuperseded(Exception):
    """Попытка потеряла владение заданием до записи результата."""


def _complete_with_registration(
    factory: Any,
    extraction_id: str,
    *,
    attempts: int,
    result: dict[str, Any],
    guideline_text: str,
    guideline_title: str,
    guideline_file_path: str,
    **job_values: Any,
) -> bool:
    """Атомарно сохраняет рулсет в БД и закрывает ``extraction_job``.

    Регистрация в ``guideline/ruleset/rule`` и перевод задания в ``completed``
    выполняются в одной транзакции. Если попытка устарела, транзакция
    откатывается целиком, и осиротевший рулсет не остаётся в реестре.
    """
    statement = (
        update(ExtractionJob)
        .where(
            ExtractionJob.id == extraction_id,
            func.coalesce(ExtractionJob.attempts, 0) == attempts,
        )
        .values(**job_values)
        .execution_options(synchronize_session=False)
    )
    try:
        with factory.begin() as session:
            register_extracted_ruleset(
                session,
                result,
                guideline_text=guideline_text,
                guideline_title=guideline_title,
                guideline_source="extraction",
                guideline_file_path=guideline_file_path,
                status="review",
                origin="llm",
            )
            if session.execute(statement).rowcount <= 0:
                raise _CompletionSuperseded
    except _CompletionSuperseded:
        return False
    return True


def _fail(
    factory: Any,
    extraction_id: str,
    *,
    attempt: int,
    error_code: str,
    error_message_text: str,
    stage: str | None,
) -> bool:
    """Переводит извлечение в терминальный ``failed`` с понятным текстом.

    Запись фехтуется попыткой и статусом ``processing``: поздняя ошибка
    устаревшего исполнителя не может переписать чужой результат.
    """
    closed = _update_job(
        factory,
        extraction_id,
        expected_attempts=attempt,
        expected_status=statuses.STATUS_PROCESSING,
        status=statuses.STATUS_FAILED,
        stage=stage,
        finished_at=_now(),
        error_code=error_code[:64],
        error_message=error_message_text,
    )
    if not closed:
        LOGGER.warning(
            "Извлечение %s: ошибка %s устаревшей попытки %s не записана",
            extraction_id,
            error_code,
            attempt,
            extra=structured_extra(
                extraction_id=extraction_id,
                stage=stage,
                status=statuses.STATUS_FAILED,
                error_code=error_code,
                attempts=attempt,
            ),
        )
        return False
    LOGGER.error(
        "Извлечение %s завершилось ошибкой %s",
        extraction_id,
        error_code,
        extra=structured_extra(
            extraction_id=extraction_id,
            stage=stage,
            status=statuses.STATUS_FAILED,
            error_code=error_code,
        ),
    )
    return True


def _remember_attempt(attempt: int) -> None:
    """Кладёт номер попытки в ``job.meta``, чтобы колбэк таймаута мог фехтовать.

    Вне RQ-воркера (тесты, ручной вызов) текущего задания нет — это штатная
    ситуация, поэтому ошибки метаданных только логируются.
    """
    try:
        from rq import get_current_job

        job = get_current_job()
    except Exception:  # pragma: no cover - rq без воркера
        return
    if job is None:
        return
    try:
        job.meta["extraction_attempt"] = int(attempt)
        job.save_meta()
    except Exception:  # pragma: no cover - защита от сбоев Redis
        LOGGER.warning(
            "Извлечение: не удалось сохранить номер попытки %s в job.meta",
            attempt,
            exc_info=True,
        )


def _attempt_from_job(job: Any) -> int | None:
    """Номер попытки из ``job.meta`` (ставит :func:`_remember_attempt`)."""
    meta = getattr(job, "meta", None)
    if not isinstance(meta, dict):
        return None
    value = meta.get("extraction_attempt")
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _is_job_timeout(exc: BaseException) -> bool:
    """Исключение RQ о превышении ``job_timeout`` (его обрабатывает колбэк)."""
    try:
        from rq.timeouts import JobTimeoutException
    except Exception:  # pragma: no cover - rq обязателен для воркера
        return False
    return isinstance(exc, JobTimeoutException)


def _lost_ownership(extraction_id: str, attempts: int, stage: str) -> None:
    """Логирует, что попытка потеряла право писать в строку, и просит выйти."""
    LOGGER.warning(
        "Извлечение %s: попытка %s больше не владеет заданием на этапе %s — остановка",
        extraction_id,
        attempts,
        stage,
        extra=structured_extra(
            extraction_id=extraction_id,
            stage=stage,
            status=statuses.STATUS_PROCESSING,
            attempts=attempts,
        ),
    )


def run_extraction_job(extraction_id: str) -> str:
    """Выполняет извлечение правил из методички и возвращает путь результата.

    :param extraction_id: идентификатор строки ``extraction_job`` (он же
        ``job_id`` RQ-задания).
    :returns: путь к ``result.json``; пустая строка, если извлечение уже
        завершилось ошибкой или строки нет.
    """
    started_at = time.monotonic()
    factory = get_session_factory()
    store = ExtractionStore(storage_root(), factory)

    job = _load_job(factory, extraction_id)
    if job is None:
        LOGGER.warning("Извлечение %s: записи нет, задание пропущено", extraction_id)
        return ""

    source_path = Path(job.source_path)
    attempts = start_extraction_attempt(factory, extraction_id)
    if attempts is None:
        LOGGER.warning(
            "Извлечение %s: задание уже выполняется или завершено — запуск пропущен",
            extraction_id,
            extra=structured_extra(
                extraction_id=extraction_id,
                status=job.status,
                attempts=job.attempts,
            ),
        )
        return ""
    _remember_attempt(attempts)
    LOGGER.info(
        "Извлечение %s: старт (попытка %s, модель %s, файл %s)",
        extraction_id,
        attempts,
        job.model or extraction_model(),
        source_path.name,
        extra=structured_extra(
            extraction_id=extraction_id,
            stage=runner.STAGE_PARSE,
            status=statuses.STATUS_PROCESSING,
            attempts=attempts,
        ),
    )

    stage: str = runner.STAGE_PARSE
    stage_started_at = time.monotonic()
    try:
        text = runner.parse_guidelines(source_path)
        LOGGER.info(
            "Извлечение %s: текст методички разобран (%s символов за %.1f с)",
            extraction_id,
            len(text),
            time.monotonic() - stage_started_at,
            extra=structured_extra(
                extraction_id=extraction_id,
                stage=runner.STAGE_PARSE,
                duration=round(time.monotonic() - stage_started_at, 3),
            ),
        )

        stage = runner.STAGE_EXTRACT
        stage_started_at = time.monotonic()
        if not _update_job(
            factory, extraction_id, expected_attempts=attempts, stage=stage
        ):
            _lost_ownership(extraction_id, attempts, stage)
            return ""
        model = job.model or extraction_model()
        base_url = ollama_base_url()
        result = runner.extract_rules(text, model=model, base_url=base_url)
        LOGGER.info(
            "Извлечение %s: модель %s вернула правила за %.1f с",
            extraction_id,
            model,
            time.monotonic() - stage_started_at,
            extra=structured_extra(
                extraction_id=extraction_id,
                stage=runner.STAGE_EXTRACT,
                duration=round(time.monotonic() - stage_started_at, 3),
            ),
        )

        stage = runner.STAGE_VALIDATE
        stage_started_at = time.monotonic()
        if not _update_job(
            factory, extraction_id, expected_attempts=attempts, stage=stage
        ):
            _lost_ownership(extraction_id, attempts, stage)
            return ""
        ruleset = runner.validate_ruleset(result.get("ruleset"))
        total_rules = runner.rules_count(ruleset)
        LOGGER.info(
            "Извлечение %s: набор проверен, правил %s (%.1f с)",
            extraction_id,
            total_rules,
            time.monotonic() - stage_started_at,
            extra=structured_extra(
                extraction_id=extraction_id,
                stage=runner.STAGE_VALIDATE,
                duration=round(time.monotonic() - stage_started_at, 3),
                rules_count=total_rules,
            ),
        )

        stage = runner.STAGE_SAVE
        stage_started_at = time.monotonic()
        if not _update_job(
            factory, extraction_id, expected_attempts=attempts, stage=stage
        ):
            _lost_ownership(extraction_id, attempts, stage)
            return ""
        result_path = store.result_path_for(extraction_id)
        extraction_meta = dict(result.get("extraction") or {})
        extraction_meta.update(
            {
                "extraction_id": extraction_id,
                "model": model,
                "rules_count": total_rules,
                "finished_at": _now().isoformat(),
            }
        )
        runner.save_result(
            result_path,
            {"extraction": extraction_meta, "ruleset": ruleset},
        )

        duration = time.monotonic() - started_at
        try:
            completed = _complete_with_registration(
                factory,
                extraction_id,
                attempts=attempts,
                result={"extraction": extraction_meta, "ruleset": ruleset},
                guideline_text=text,
                guideline_title=job.filename,
                guideline_file_path=str(source_path),
                status=statuses.STATUS_COMPLETED,
                stage=None,
                finished_at=_now(),
                ruleset_id=runner.ruleset_id(ruleset),
                rules_count=total_rules,
                result_path=_relative_result_path(store, result_path),
                error_code=None,
                error_message=None,
            )
        except RulesetRegistryError as exc:
            result_path.unlink(missing_ok=True)
            LOGGER.error(
                "Извлечение %s: не удалось сохранить рулсет (%s): %s",
                extraction_id,
                exc.code,
                exc,
                extra=structured_extra(
                    extraction_id=extraction_id,
                    stage=stage,
                    status=statuses.STATUS_FAILED,
                    error_code="ruleset_error",
                ),
            )
            _fail(
                factory,
                extraction_id,
                attempt=attempts,
                error_code="ruleset_error",
                error_message_text=error_message("ruleset_error"),
                stage=stage,
            )
            return ""
        if not completed:
            LOGGER.warning(
                "Извлечение %s: результат попытки %s устарел и не записан",
                extraction_id,
                attempts,
                extra=structured_extra(
                    extraction_id=extraction_id,
                    stage=runner.STAGE_SAVE,
                    status=statuses.STATUS_COMPLETED,
                    attempts=attempts,
                ),
            )
            return ""
        LOGGER.info(
            "Извлечение %s завершено: правил %s за %.1f с, файл %s",
            extraction_id,
            total_rules,
            duration,
            result_path,
            extra=structured_extra(
                extraction_id=extraction_id,
                stage=None,
                status=statuses.STATUS_COMPLETED,
                duration=round(duration, 3),
                rules_count=total_rules,
            ),
        )
        return str(result_path)

    except ExtractionError as exc:
        LOGGER.error(
            "Извлечение %s: %s",
            extraction_id,
            exc.error_code,
            exc_info=exc,
            extra=structured_extra(
                extraction_id=extraction_id,
                stage=stage,
                status=statuses.STATUS_FAILED,
                error_code=exc.error_code,
            ),
        )
        _fail(
            factory,
            extraction_id,
            attempt=attempts,
            error_code=exc.error_code,
            error_message_text=exc.error_message,
            stage=stage,
        )
        return ""

    except Exception as exc:  # noqa: BLE001 — неожиданный сбой должен попасть в БД и лог
        if _is_job_timeout(exc):  # строку закроет mark_extraction_failure
            raise
        LOGGER.exception(
            "Извлечение %s: непредвиденная ошибка на этапе %s",
            extraction_id,
            stage,
            extra=structured_extra(
                extraction_id=extraction_id,
                stage=stage,
                status=statuses.STATUS_FAILED,
                error_code=DEFAULT_ERROR_CODE,
            ),
        )
        _fail(
            factory,
            extraction_id,
            attempt=attempts,
            error_code=DEFAULT_ERROR_CODE,
            error_message_text=error_message(DEFAULT_ERROR_CODE),
            stage=stage,
        )
        raise


def _refresh_job(job: Any) -> None:
    """Перечитывает ``job.meta`` из Redis перед фехтованием колбэка.

    Колбэк выполняется в родительском процессе воркера, который мог не видеть
    метаданные, сохранённые дочерним процессом после ``enqueue``. Ошибки
    обновления не критичны: без токена колбэк просто ничего не запишет.
    """
    refresh = getattr(job, "refresh", None)
    if not callable(refresh):
        return
    try:
        refresh()
    except Exception:  # pragma: no cover - зависит от состояния Redis
        LOGGER.debug(
            "Не удалось перечитать job.meta для фехтования таймаута",
            exc_info=True,
        )


def reap_stale_extractions(
    session: Any,
    *,
    timeout: float | None = None,
) -> list[str]:
    """Закрывает зависшие ``processing``-извлечения как терминальный ``failed/timeout``.

    Реапер смотрит на ``extraction_job``, а не на RQ: если контейнер ``extractor``
    убили (OOM, SIGKILL, ``AbandonedJobError``), колбэк ``on_failure`` не
    вызывается и строка навсегда осталась бы ``processing``. Порог берётся из
    :func:`app.rq_queue.extraction_timeout` (``EXTRACTION_TIMEOUT``, по умолчанию
    3 ч), поэтому легитимное долгое извлечение не закрывается раньше времени.

    UPDATE фехтуется статусом и тем же порогом ``started_at``: если строка уже
    закрыта или её перехватила новая попытка, реапер ничего не меняет. Само
    извлечение повторно в очередь не ставится — пользователь оформляет новый
    ``POST``.

    :returns: id закрытых извлечений (для лога и тестов).
    """
    resolved_timeout = extraction_timeout() if timeout is None else float(timeout)
    stale_before = _now() - timedelta(seconds=resolved_timeout)
    rows = session.execute(
        select(
            ExtractionJob.id,
            func.coalesce(ExtractionJob.attempts, 0),
        ).where(
            ExtractionJob.status == statuses.STATUS_PROCESSING,
            ExtractionJob.started_at.is_not(None),
            ExtractionJob.started_at < stale_before,
        )
    ).all()
    closed: list[str] = []
    for extraction_id, attempts in rows:
        result = session.execute(
            update(ExtractionJob)
            .where(
                ExtractionJob.id == extraction_id,
                ExtractionJob.status == statuses.STATUS_PROCESSING,
                ExtractionJob.started_at.is_not(None),
                ExtractionJob.started_at < stale_before,
            )
            .values(
                status=statuses.STATUS_FAILED,
                finished_at=_now(),
                error_code=ExtractionTimeoutError.code,
                error_message=EXTRACTION_TIMEOUT_MESSAGE,
            )
            .execution_options(synchronize_session=False)
        )
        if not result.rowcount:
            continue
        closed.append(str(extraction_id))
        LOGGER.warning(
            "Реапер: извлечение %s закрыто как timeout — processing дольше %s с "
            "(попытка %s); воркер, вероятно, упал или превысил таймаут",
            extraction_id,
            int(round(resolved_timeout)),
            attempts,
            extra=structured_extra(
                extraction_id=str(extraction_id),
                stage="reaper",
                status=statuses.STATUS_FAILED,
                error_code=ExtractionTimeoutError.code,
                attempts=int(attempts or 0),
            ),
        )
    return closed


def reap_stale_extractions_job() -> dict[str, Any]:
    """RQ-задача обслуживания: закрыть зависшие извлечения и перепланировать себя.

    Цепочка живёт в очереди ``extractions`` (``ensure_extraction_reaper_scheduled``)
    и повторяется каждые ``REAPER_INTERVAL`` секунд. Сами извлечения реапер
    заново не ставит: закрытая строка ждёт нового ``POST``.
    """
    closed: list[str] = []
    try:
        factory = get_session_factory()
        with factory.begin() as session:
            closed = reap_stale_extractions(session)
        LOGGER.info(
            "Реапер извлечений завершён: закрыто — %s",
            len(closed),
            extra=structured_extra(stage="reaper", closed=len(closed)),
        )
    finally:
        _reschedule_extraction_reaper()
    return {"closed": closed, "count": len(closed)}


def _reschedule_extraction_reaper() -> None:
    """Планирует следующий запуск реапера извлечений; ошибки Redis не роняют задание."""
    try:
        from rq import get_current_job

        from app import rq_queue

        current = get_current_job()
        queue_name = current.origin if current is not None else rq_queue.extraction_queue_name()
        rq_queue.ensure_extraction_reaper_scheduled(name=queue_name)
    except Exception:  # noqa: BLE001 — обслуживание не должно ронять воркер
        LOGGER.exception("Не удалось запланировать следующий запуск реапера извлечений")


def mark_extraction_failure(
    job: Any,
    connection: Any,
    exc_type: type[BaseException] | None,
    exc_value: BaseException | None,
    traceback: Any = None,
    attempt: int | None = None,
) -> None:
    """Колбэк RQ ``on_failure(job, connection, type, value, tb)``.

    Вызывается для таймаута (``JobTimeoutException``), жёсткой гибели воркера
    (``AbandonedJobError``: OOM, SIGKILL, рестарт контейнера) и любого другого
    исключения. Если строку ещё не закрыл :func:`run_extraction_job` (она всё
    ещё ``processing`` и ``attempts`` совпадает), ставится ``failed/timeout``:
    с точки зрения пользователя извлечение прервалось, а не завершилось
    ошибкой данных. Нормальные ошибки уже закрыты воркером, и фехтование не
    даёт колбэку перезаписать их.

    Запись фехтуется: терминальный ``failed`` ставится только если строка всё
    ещё ``processing`` и её ``attempts`` совпадают с попыткой упавшего
    задания. Поздний колбэк не может перезаписать ``completed``/``failed``
    чужой попытки. Номер попытки берётся из аргумента или ``job.meta`` (его
    сохраняет :func:`run_extraction_job`); без токена статус не меняется.
    """
    if exc_type is None:
        return

    extraction_id = (
        str(job.args[0]) if getattr(job, "args", None) else str(getattr(job, "id", ""))
    )
    if not extraction_id:
        return
    _refresh_job(job)
    fenced_attempt = attempt if attempt is not None else _attempt_from_job(job)
    if fenced_attempt is None:
        LOGGER.warning(
            "Извлечение %s: нет номера попытки, статус по таймауту не меняется",
            extraction_id,
            extra=structured_extra(
                extraction_id=extraction_id,
                status=statuses.STATUS_FAILED,
                error_code=ExtractionTimeoutError.code,
            ),
        )
        return
    try:
        factory = get_session_factory()
        closed = _update_job(
            factory,
            extraction_id,
            expected_attempts=fenced_attempt,
            expected_status=statuses.STATUS_PROCESSING,
            status=statuses.STATUS_FAILED,
            finished_at=_now(),
            error_code=ExtractionTimeoutError.code,
            error_message=EXTRACTION_TIMEOUT_MESSAGE,
        )
        LOGGER.warning(
            "Извлечение %s: таймаут RQ попытки %s (%s)",
            extraction_id,
            fenced_attempt,
            "строка закрыта" if closed else "попытка уже не актуальна",
            extra=structured_extra(
                extraction_id=extraction_id,
                status=statuses.STATUS_FAILED,
                error_code=ExtractionTimeoutError.code,
                attempts=fenced_attempt,
            ),
        )
    except Exception:  # noqa: BLE001 — колбэк не должен ронять воркер
        LOGGER.exception("Не удалось зафиксировать таймаут извлечения %s", extraction_id)
