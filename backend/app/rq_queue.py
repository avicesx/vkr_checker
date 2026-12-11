"""Постановка проверок и извлечения правил в RQ-очередь поверх Redis.

Задания живут в Redis, а состояние проверки — в ``upload_check``, извлечения
правил — в ``extraction_job``. Идентификатор RQ-задания совпадает с id записи:
повторный enqueue не создаёт дубль, пока задание ещё в очереди или
выполняется, а завершённое задание заменяется новым (это нужно для повторного
запуска проверки).

Очередей две: ``checks`` (проверки ВКР) и ``extractions`` (извлечение правил
из методички). Извлечение — долгая операция с обращением к Ollama, поэтому у
неё свой таймаут ``EXTRACTION_TIMEOUT`` (по умолчанию 3 часа) и своё имя
очереди ``RQ_EXTRACTION_QUEUE_NAME``.

Ошибки подключения к Redis заворачиваются в ``QueueUnavailableError``: API
превращает её в HTTP 503 с понятным русским текстом.
"""

from __future__ import annotations

import logging
import os
from datetime import timedelta
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import redis
from redis import Redis
from rq import Callback, Queue, Retry
from rq.exceptions import NoSuchJobError
from rq.job import Job, JobStatus
from rq.registry import ScheduledJobRegistry

from . import statuses
from .errors import QUEUE_UNAVAILABLE_MESSAGE, QueueUnavailableError

LOGGER = logging.getLogger(__name__)

DEFAULT_QUEUE_NAME = "checks"
DEFAULT_EXTRACTION_QUEUE_NAME = "extractions"
DEFAULT_REDIS_URL = "redis://localhost:6379/0"

#: RQ-задача извлечения правил (модуль создаётся воркером извлечения).
EXTRACTION_JOB_FUNCTION = "app.extraction_jobs.run_extraction_job"

#: Колбэк RQ, закрывающий извлечение терминальным ``failed`` по таймауту.
EXTRACTION_FAILURE_CALLBACK = "app.extraction_jobs.mark_extraction_failure"

#: Задача технического обслуживания: закрывает зависшие проверки.
REAPER_JOB_FUNCTION = "app.jobs.reap_stale_checks_job"

#: Задача технического обслуживания: закрывает зависшие извлечения правил.
EXTRACTION_REAPER_JOB_FUNCTION = "app.extraction_jobs.reap_stale_extractions_job"

#: Таймаут одной задачи реапера (сам он ходит только в PostgreSQL).
REAPER_JOB_TIMEOUT = 120

#: Таймаут одной попытки извлечения правил: 3 часа.
DEFAULT_EXTRACTION_TIMEOUT = 10800.0

#: Статусы задания, при которых повторный enqueue считается дублем.
ACTIVE_JOB_STATUSES = frozenset(
    {
        JobStatus.QUEUED,
        JobStatus.STARTED,
        JobStatus.DEFERRED,
        JobStatus.SCHEDULED,
    }
)

_CONNECTION_ERRORS = (redis.exceptions.RedisError, OSError)


def redis_url() -> str:
    """URL Redis из ``REDIS_URL`` (по умолчанию локальный сервер)."""
    return os.environ.get("REDIS_URL", DEFAULT_REDIS_URL)


def queue_name() -> str:
    """Имя очереди RQ из ``RQ_QUEUE_NAME`` (по умолчанию ``checks``)."""
    return os.environ.get("RQ_QUEUE_NAME", DEFAULT_QUEUE_NAME)


def redacted_redis_url(url: str | None = None) -> str:
    """URL Redis без пароля — для логов и сообщений об ошибках."""
    parts = urlsplit(url or redis_url())
    if parts.password is None:
        return urlunsplit(parts)
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    netloc = f"{parts.username or ''}:***@{host}"
    if parts.port:
        netloc = f"{netloc}:{parts.port}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def create_connection(
    url: str | None = None,
    *,
    socket_connect_timeout: float = 5.0,
) -> Redis:
    """Создаёт клиент Redis; соединение открывается при первой команде."""
    return Redis.from_url(
        url or redis_url(),
        socket_connect_timeout=float(socket_connect_timeout),
    )


def get_queue(
    connection: Redis | None = None,
    *,
    name: str | None = None,
    url: str | None = None,
) -> Queue:
    """Очередь ``checks`` (или ``RQ_QUEUE_NAME``)."""
    conn = connection or create_connection(url)
    return Queue(name or queue_name(), connection=conn)


def _retry_policy() -> Retry:
    """Два повтора через 60 и 180 секунд — как требует политика проверок."""
    return Retry(
        max=statuses.MAX_ATTEMPTS - 1,
        interval=list(statuses.RETRY_INTERVALS),
    )


def enqueue_check(
    check_id: str,
    *,
    queue: Queue | None = None,
    connection: Redis | None = None,
    url: str | None = None,
    job_timeout: float | None = None,
    retry: Retry | None = None,
) -> Job:
    """Ставит проверку в очередь и возвращает RQ-задание.

    ``job_id=check_id`` делает постановку идемпотентной: активное задание
    возвращается как есть, завершённое удаляется и создаётся заново.
    ``job_timeout`` ограничивает одну попытку и совпадает с
    ``PROCESSING_TIMEOUT``; ``retry`` по умолчанию — 2 повтора через 60 и 180 с.

    :raises QueueUnavailableError: Redis не отвечает.
    """
    target = queue or get_queue(connection=connection, url=url)
    timeout = int(job_timeout) if job_timeout is not None else int(_processing_timeout())
    policy = retry or _retry_policy()

    try:
        existing = _fetch_job(target.connection, check_id)
        if existing is not None:
            status = existing.get_status()
            if status in ACTIVE_JOB_STATUSES:
                LOGGER.info(
                    "Проверка %s уже в очереди (job_id=%s, статус %s)",
                    check_id,
                    existing.id,
                    status,
                )
                return existing
            LOGGER.info(
                "Проверка %s: заменяю завершённое задание %s (%s)",
                check_id,
                existing.id,
                status,
            )
            existing.delete(remove_from_queue=True)
        job = target.enqueue(
            "app.jobs.run_check_job",
            check_id,
            job_id=check_id,
            job_timeout=timeout,
            retry=policy,
            on_failure=Callback("app.jobs.mark_job_failure"),
            description=f"Проверка ВКР {check_id}",
        )
    except _CONNECTION_ERRORS as exc:
        LOGGER.warning(
            "Redis недоступен при постановке проверки %s (%s): %s",
            check_id,
            redacted_redis_url(url),
            exc,
        )
        raise QueueUnavailableError(QUEUE_UNAVAILABLE_MESSAGE) from exc

    LOGGER.info(
        "Проверка %s поставлена в очередь %s (job_id=%s, timeout=%s c, повторы=%s)",
        check_id,
        target.name,
        job.id,
        timeout,
        policy.max,
    )
    return job


def reaper_interval() -> float:
    """Интервал реапера из ``REAPER_INTERVAL`` (по умолчанию 60 с)."""
    raw = os.environ.get("REAPER_INTERVAL")
    if not raw:
        return statuses.DEFAULT_REAPER_INTERVAL
    try:
        value = float(raw)
    except ValueError:
        LOGGER.warning(
            "Некорректный REAPER_INTERVAL=%r, использую %s",
            raw,
            statuses.DEFAULT_REAPER_INTERVAL,
        )
        return statuses.DEFAULT_REAPER_INTERVAL
    if value <= 0:
        LOGGER.warning(
            "REAPER_INTERVAL=%r должен быть > 0, использую %s",
            raw,
            statuses.DEFAULT_REAPER_INTERVAL,
        )
        return statuses.DEFAULT_REAPER_INTERVAL
    return value


def schedule_reaper(
    *,
    queue: Queue | None = None,
    connection: Redis | None = None,
    url: str | None = None,
    name: str | None = None,
    delay: float | None = None,
    job_id: str | None = None,
    func: str = REAPER_JOB_FUNCTION,
    description: str = "Реапер зависших проверок",
    job_id_prefix: str = "checks-reaper-",
) -> Job | None:
    """Планирует очередной запуск реапера зависших строк (`func`).

    Задача кладётся в отложенную очередь RQ (``enqueue_in``); чтобы она
    реально исполнилась, воркер должен работать с ``with_scheduler=True``.
    ``job_id`` для штатного запуска уникален, иначе повторный старт воркера
    перезаписывал бы отложенное задание; для bootstrap-запуска можно передать
    фиксированный id — тогда активное задание переиспользуется.

    Redis недоступен — это не ошибка воркера: возвращаем ``None`` и пишем
    предупреждение (сам воркер всё равно не сможет работать без Redis).
    """
    target = queue or get_queue(connection=connection, url=url, name=name)
    seconds = reaper_interval() if delay is None else max(0.0, float(delay))
    target_id = job_id or f"{job_id_prefix}{uuid4().hex[:12]}"
    try:
        if job_id:
            existing = _fetch_job(target.connection, target_id)
            if existing is not None and existing.get_status() in ACTIVE_JOB_STATUSES:
                LOGGER.debug(
                    "Реапер уже запланирован (job_id=%s, статус=%s)",
                    target_id,
                    existing.get_status(),
                )
                return existing
        job = target.enqueue_in(
            timedelta(seconds=seconds),
            func,
            job_id=target_id,
            job_timeout=REAPER_JOB_TIMEOUT,
            description=description,
        )
    except _CONNECTION_ERRORS as exc:
        LOGGER.warning(
            "Не удалось запланировать реапер (%s): %s",
            redacted_redis_url(url),
            exc,
        )
        return None

    LOGGER.info(
        "Реапер запланирован через %s с (job_id=%s, очередь=%s)",
        int(round(seconds)),
        job.id,
        target.name,
    )
    return job


def ensure_reaper_scheduled(
    *,
    queue: Queue | None = None,
    connection: Redis | None = None,
    url: str | None = None,
    name: str | None = None,
    delay: float | None = None,
    func: str = REAPER_JOB_FUNCTION,
    description: str = "Реапер зависших проверок",
    job_id_prefix: str = "checks-reaper-",
) -> Job | None:
    """Гарантирует ровно одну отложенную задачу реапера `func` в очереди.

    Планировщик RQ переносит отложенные задания в очередь, а сама задача
    реапера вызывает эту функцию после работы. Если цепочка уже существует
    (например, воркер перезапустили), второе задание не создаётся.

    :param description: описание задания, видимое в очереди и логах.
    :param job_id_prefix: префикс ``job_id`` новой задачи цепочки.
    """
    target = queue or get_queue(connection=connection, url=url, name=name)
    try:
        registry = ScheduledJobRegistry(queue=target)
        for job_id in registry.get_job_ids():
            try:
                existing = Job.fetch(job_id, connection=target.connection)
            except NoSuchJobError:
                continue
            if existing.func_name == func:
                LOGGER.debug("Цепочка реапера уже существует (job_id=%s)", job_id)
                return existing
    except _CONNECTION_ERRORS as exc:
        LOGGER.warning(
            "Не удалось проверить отложенный реапер (%s): %s",
            redacted_redis_url(url),
            exc,
        )
        return None
    return schedule_reaper(
        queue=target,
        connection=target.connection,
        url=url,
        delay=delay,
        func=func,
        description=description,
        job_id_prefix=job_id_prefix,
    )


def schedule_extraction_reaper(
    *,
    queue: Queue | None = None,
    connection: Redis | None = None,
    url: str | None = None,
    name: str | None = None,
    delay: float | None = None,
    job_id: str | None = None,
) -> Job | None:
    """Планирует запуск реапера зависших извлечений правил."""
    return schedule_reaper(
        queue=queue,
        connection=connection,
        url=url,
        name=name,
        delay=delay,
        job_id=job_id,
        func=EXTRACTION_REAPER_JOB_FUNCTION,
        description="Реапер зависших извлечений",
        job_id_prefix="extractions-reaper-",
    )


def ensure_extraction_reaper_scheduled(
    *,
    queue: Queue | None = None,
    connection: Redis | None = None,
    url: str | None = None,
    name: str | None = None,
    delay: float | None = None,
) -> Job | None:
    """Гарантирует ровно одну отложенную задачу реапера извлечений."""
    return ensure_reaper_scheduled(
        queue=queue,
        connection=connection,
        url=url,
        name=name,
        delay=delay,
        func=EXTRACTION_REAPER_JOB_FUNCTION,
        description="Реапер зависших извлечений",
        job_id_prefix="extractions-reaper-",
    )


def extraction_queue_name() -> str:
    """Имя очереди извлечения правил (``RQ_EXTRACTION_QUEUE_NAME``)."""
    return os.environ.get("RQ_EXTRACTION_QUEUE_NAME", DEFAULT_EXTRACTION_QUEUE_NAME)


def extraction_timeout() -> float:
    """Таймаут задания извлечения из ``EXTRACTION_TIMEOUT`` (по умолчанию 3 ч)."""
    raw = os.environ.get("EXTRACTION_TIMEOUT")
    if not raw or not raw.strip():
        return DEFAULT_EXTRACTION_TIMEOUT
    try:
        value = float(raw)
    except ValueError:
        LOGGER.warning(
            "Некорректный EXTRACTION_TIMEOUT=%r, использую %s",
            raw,
            DEFAULT_EXTRACTION_TIMEOUT,
        )
        return DEFAULT_EXTRACTION_TIMEOUT
    if value <= 0:
        LOGGER.warning(
            "EXTRACTION_TIMEOUT=%r должен быть > 0, использую %s",
            raw,
            DEFAULT_EXTRACTION_TIMEOUT,
        )
        return DEFAULT_EXTRACTION_TIMEOUT
    return value


def get_extraction_queue(
    connection: Redis | None = None,
    *,
    name: str | None = None,
    url: str | None = None,
) -> Queue:
    """Очередь извлечения правил ``extractions``."""
    conn = connection or create_connection(url)
    return Queue(name or extraction_queue_name(), connection=conn)


def enqueue_extraction(
    extraction_id: str,
    *,
    queue: Queue | None = None,
    connection: Redis | None = None,
    url: str | None = None,
    job_timeout: float | None = None,
) -> Job:
    """Ставит извлечение правил в очередь и возвращает RQ-задание.

    ``job_id=extraction_id`` делает постановку идемпотентной, как у проверок.
    ``job_timeout`` по умолчанию — :func:`extraction_timeout` (3 часа);
    автоматических повторов нет: извлечение дорогое, а повтор оформляется
    новым POST. По таймауту RQ вызывает ``mark_extraction_failure`` из
    ``app.extraction_jobs``, который закрывает строку терминальным ``failed``.

    :raises QueueUnavailableError: Redis не отвечает.
    """
    target = queue or get_extraction_queue(connection=connection, url=url)
    timeout = (
        int(job_timeout) if job_timeout is not None else int(extraction_timeout())
    )

    try:
        existing = _fetch_job(target.connection, extraction_id)
        if existing is not None:
            status = existing.get_status()
            if status in ACTIVE_JOB_STATUSES:
                LOGGER.info(
                    "Извлечение %s уже в очереди (job_id=%s, статус %s)",
                    extraction_id,
                    existing.id,
                    status,
                )
                return existing
            LOGGER.info(
                "Извлечение %s: заменяю завершённое задание %s (%s)",
                extraction_id,
                existing.id,
                status,
            )
            existing.delete(remove_from_queue=True)
        job = target.enqueue(
            EXTRACTION_JOB_FUNCTION,
            extraction_id,
            job_id=extraction_id,
            job_timeout=timeout,
            on_failure=Callback(EXTRACTION_FAILURE_CALLBACK),
            description=f"Извлечение правил {extraction_id}",
        )
    except _CONNECTION_ERRORS as exc:
        LOGGER.warning(
            "Redis недоступен при постановке извлечения %s (%s): %s",
            extraction_id,
            redacted_redis_url(url),
            exc,
        )
        raise QueueUnavailableError(QUEUE_UNAVAILABLE_MESSAGE) from exc

    LOGGER.info(
        "Извлечение %s поставлено в очередь %s (job_id=%s, timeout=%s c)",
        extraction_id,
        target.name,
        job.id,
        timeout,
    )
    return job


def _fetch_job(connection: Redis, check_id: str) -> Job | None:
    """Возвращает задание с ``job_id=check_id`` или ``None``."""
    try:
        return Job.fetch(check_id, connection=connection)
    except NoSuchJobError:
        return None


def _processing_timeout() -> float:
    """Таймаут одной попытки из ``PROCESSING_TIMEOUT`` (по умолчанию 600 с)."""
    raw = os.environ.get("PROCESSING_TIMEOUT")
    if not raw:
        return statuses.DEFAULT_PROCESSING_TIMEOUT
    try:
        value = float(raw)
    except ValueError:
        LOGGER.warning("Некорректный PROCESSING_TIMEOUT=%r, использую 600", raw)
        return statuses.DEFAULT_PROCESSING_TIMEOUT
    return value if value > 0 else statuses.DEFAULT_PROCESSING_TIMEOUT
