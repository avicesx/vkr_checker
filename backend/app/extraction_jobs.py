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
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import select, update

from api.extraction_store import ExtractionStore
from app import statuses
from app.errors import DEFAULT_ERROR_CODE, error_message
from app.jobs import get_session_factory, storage_root
from app.logging_config import structured_extra
from app.models.extraction_job import ExtractionJob
from extraction import runner
from extraction.errors import (
    EXTRACTION_TIMEOUT_MESSAGE,
    ExtractionError,
    ExtractionTimeoutError,
)
from extraction.ml_adapter import extraction_model, ollama_base_url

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


def _update_job(factory: Any, extraction_id: str, **values: Any) -> bool:
    """Обновляет строку извлечения; ``False`` — строки уже нет."""
    with factory.begin() as session:
        result = session.execute(
            update(ExtractionJob)
            .where(ExtractionJob.id == extraction_id)
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        return result.rowcount > 0


def _relative_result_path(store: ExtractionStore, result_path: Path) -> str:
    """Путь результата относительно корня хранилища (он же отдаётся в API)."""
    try:
        return result_path.resolve().relative_to(store.storage_dir.resolve()).as_posix()
    except (OSError, ValueError):  # pragma: no cover - защита от нестандартных путей
        return str(result_path)


def _fail(
    factory: Any,
    extraction_id: str,
    *,
    error_code: str,
    error_message_text: str,
    stage: str | None,
) -> None:
    """Переводит извлечение в терминальный ``failed`` с понятным текстом."""
    _update_job(
        factory,
        extraction_id,
        status=statuses.STATUS_FAILED,
        stage=stage,
        finished_at=_now(),
        error_code=error_code[:64],
        error_message=error_message_text,
    )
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


def _is_job_timeout(exc: BaseException) -> bool:
    """Исключение RQ о превышении ``job_timeout`` (его обрабатывает колбэк)."""
    try:
        from rq.timeouts import JobTimeoutException
    except Exception:  # pragma: no cover - rq обязателен для воркера
        return False
    return isinstance(exc, JobTimeoutException)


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
    attempts = (job.attempts or 0) + 1
    _update_job(
        factory,
        extraction_id,
        status=statuses.STATUS_PROCESSING,
        stage=runner.STAGE_PARSE,
        started_at=_now(),
        attempts=attempts,
        error_code=None,
        error_message=None,
    )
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
        _update_job(factory, extraction_id, stage=stage)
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
        _update_job(factory, extraction_id, stage=stage)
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
        _update_job(factory, extraction_id, stage=stage)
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
        _update_job(
            factory,
            extraction_id,
            status=statuses.STATUS_COMPLETED,
            stage=None,
            finished_at=_now(),
            ruleset_id=runner.ruleset_id(ruleset),
            rules_count=total_rules,
            result_path=_relative_result_path(store, result_path),
            error_code=None,
            error_message=None,
        )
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
            error_code=DEFAULT_ERROR_CODE,
            error_message_text=error_message(DEFAULT_ERROR_CODE),
            stage=stage,
        )
        raise


def mark_extraction_failure(
    job: Any,
    connection: Any,
    exc_type: type[BaseException] | None,
    exc_value: BaseException | None,
    traceback: Any = None,
) -> None:
    """Колбэк RQ ``on_failure(job, connection, type, value, tb)`` для таймаута.

    RQ прерывает задание по ``job_timeout`` (``EXTRACTION_TIMEOUT``), и только
    этот колбэк знает, что причина — таймаут: воркер не успевает записать
    ошибку сам. Остальные исключения уже закрыл :func:`run_extraction_job`,
    поэтому здесь они пропускаются.
    """
    try:
        from rq.timeouts import JobTimeoutException
    except Exception:  # pragma: no cover - rq обязателен для воркера
        return
    if not exc_type or not issubclass(exc_type, JobTimeoutException):
        return

    extraction_id = (
        str(job.args[0]) if getattr(job, "args", None) else str(getattr(job, "id", ""))
    )
    if not extraction_id:
        return
    try:
        factory = get_session_factory()
        closed = _update_job(
            factory,
            extraction_id,
            status=statuses.STATUS_FAILED,
            finished_at=_now(),
            error_code=ExtractionTimeoutError.code,
            error_message=EXTRACTION_TIMEOUT_MESSAGE,
        )
        LOGGER.warning(
            "Извлечение %s закрыто по таймауту RQ (%s)",
            extraction_id,
            "строка обновлена" if closed else "строки уже нет",
            extra=structured_extra(
                extraction_id=extraction_id,
                status=statuses.STATUS_FAILED,
                error_code=ExtractionTimeoutError.code,
            ),
        )
    except Exception:  # noqa: BLE001 — колбэк не должен ронять воркер
        LOGGER.exception("Не удалось зафиксировать таймаут извлечения %s", extraction_id)
