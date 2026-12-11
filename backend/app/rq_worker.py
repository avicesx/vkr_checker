"""Запуск RQ-воркера: ``python -m app.rq_worker``.

Воркер слушает очередь ``checks`` в Redis (``REDIS_URL``) и выполняет задания
``app.jobs.run_check_job``. Таймаут одной попытки берётся из параметров самого
задания (``job_timeout`` = ``PROCESSING_TIMEOUT``), поэтому здесь ничего не
задаётся.

Планировщик RQ включён по умолчанию (``with_scheduler=True``): без него
отложенные повторы ``Retry(60/180)`` и задача реапера никогда не попадали бы в
очередь. В burst-режиме RQ переносит уже наступившие отложенные задания в
очередь перед обработкой. Отключить планировщик можно ``--no-scheduler``
(например, воркеру извлечения правил, у которого нет отложенных заданий).

Остановка: SIGTERM/SIGINT обрабатывает сам RQ — он дорабатывает текущее
задание и выходит. Свои обработчики сигналов здесь не ставятся: ``work()``
всё равно перетирает их своими.

Аргументы:
    ``--url`` / ``REDIS_URL`` — брокер RQ;
    ``--queue`` / ``RQ_QUEUE_NAME`` — имя очереди (по умолчанию ``checks``);
    ``--burst`` — обработать очередь и выйти (используется тестами и cron-запусками);
    ``--max-jobs N`` — выйти после N заданий;
    ``--no-scheduler`` — не поднимать планировщик RQ;
    ``--log-level`` — уровень логов (по умолчанию ``INFO``);
    ``--quiet`` — без периодических сообщений в консоль.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from typing import Sequence

from redis import Redis
from rq import Queue, Worker

from . import extraction_jobs, jobs, rq_queue
from .logging_config import configure_logging

LOGGER = logging.getLogger("app.rq_worker")


def setup_logging(level: str = "INFO") -> None:
    """Логи воркера — в stdout, без дублей при повторном вызове.

    При ``LOG_JSON=1`` включается структурированный JSON-формат (см.
    ``app.logging_config``), иначе используется прежний текстовый.
    """
    if configure_logging(level) is not None:
        return
    root = logging.getLogger()
    root.setLevel(level.upper())
    if not any(getattr(handler, "_rq_worker", False) for handler in root.handlers):
        handler = logging.StreamHandler()
        handler._rq_worker = True  # type: ignore[attr-defined]
        handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        )
        root.addHandler(handler)


def reap_on_start(queue: Queue) -> list[str]:
    """Закрывает зависшие строки своей очереди и создаёт цепочку реапера.

    RQ не вызывает ``on_failure``, если воркер убит (``AbandonedJobError``,
    OOM, SIGKILL) или задание снято с учёта, поэтому старт — ещё одна
    гарантированная точка реагирования. Воркер ``extractions`` закрывает
    брошенные извлечения по ``EXTRACTION_TIMEOUT``, воркер ``checks`` — проверки
    по ``PROCESSING_TIMEOUT``. Ошибки базы не должны мешать воркеру подняться:
    пишем лог и продолжаем (следующая попытка — у периодического реапера).
    """
    if queue.name == rq_queue.extraction_queue_name():
        return _reap_extractions_on_start(queue)

    closed: list[str] = []
    try:
        factory = jobs.get_session_factory()
        with factory.begin() as session:
            closed = jobs.reap_stale_checks(session)
    except Exception:  # noqa: BLE001 — старт воркера важнее уборки
        LOGGER.exception("Реапер при старте не смог закрыть зависшие проверки")
    else:
        if closed:
            LOGGER.warning(
                "Реапер при старте закрыл %s зависших проверок как timeout",
                len(closed),
            )
        else:
            LOGGER.info("Реапер при старте: зависших проверок нет")
    rq_queue.ensure_reaper_scheduled(queue=queue)
    return closed


def _reap_extractions_on_start(queue: Queue) -> list[str]:
    """Закрывает брошенные извлечения и планирует их периодический реапер."""
    closed: list[str] = []
    try:
        factory = jobs.get_session_factory()
        with factory.begin() as session:
            closed = extraction_jobs.reap_stale_extractions(session)
    except Exception:  # noqa: BLE001 — старт воркера важнее уборки
        LOGGER.exception("Реапер при старте не смог закрыть зависшие извлечения")
    else:
        if closed:
            LOGGER.warning(
                "Реапер при старте закрыл %s зависших извлечений как timeout",
                len(closed),
            )
        else:
            LOGGER.info("Реапер при старте: зависших извлечений нет")
    rq_queue.ensure_extraction_reaper_scheduled(queue=queue)
    return closed


def build_parser() -> argparse.ArgumentParser:
    """CLI-поведение воркера; ``--help`` не требует Redis."""
    parser = argparse.ArgumentParser(
        prog="python -m app.rq_worker",
        description="RQ-воркер фоновых задач (очереди checks и extractions в Redis).",
        epilog=(
            "Пример: REDIS_URL=redis://localhost:6379/0 python -m app.rq_worker\n"
            "Обработать очередь и выйти: python -m app.rq_worker --burst"
        ),
    )
    parser.add_argument(
        "--url",
        default=None,
        help="URL Redis (по умолчанию REDIS_URL или redis://localhost:6379/0).",
    )
    parser.add_argument(
        "--queue",
        default=None,
        help="Имя очереди RQ (по умолчанию RQ_QUEUE_NAME или checks).",
    )
    parser.add_argument(
        "--burst",
        action="store_true",
        help="Завершить работу, когда очередь опустеет.",
    )
    parser.add_argument(
        "--max-jobs",
        type=int,
        default=None,
        help="Выйти после N выполненных заданий.",
    )
    parser.add_argument(
        "--no-scheduler",
        action="store_true",
        help=(
            "Не поднимать планировщик RQ. По умолчанию он включён, иначе "
            "отложенные повторы и реапер не попадут в очередь."
        ),
    )
    parser.add_argument(
        "--log-level",
        default=os.environ.get("RQ_WORKER_LOG_LEVEL", "INFO"),
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Уровень логирования (по умолчанию INFO).",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Не печатать периодические сообщения RQ в консоль.",
    )
    return parser


def run(argv: Sequence[str] | None = None) -> int:
    """Создаёт воркер и запускает цикл обработки; возвращает код выхода."""
    args = build_parser().parse_args(argv)
    setup_logging(args.log_level)

    url = args.url or rq_queue.redis_url()
    queue = rq_queue.get_queue(
        connection=rq_queue.create_connection(url),
        name=args.queue,
        url=url,
    )
    try:
        queue.connection.ping()
    except Exception as exc:  # noqa: BLE001 — понятная ошибка вместо трейсбэка
        LOGGER.error(
            "Redis недоступен (%s): %s. Запустите Redis или проверьте REDIS_URL.",
            rq_queue.redacted_redis_url(url),
            exc,
        )
        return 2

    # Проверяем DATABASE_URL заранее: без базы задания упадут на первом шаге.
    try:
        jobs.database_url()
    except RuntimeError as exc:
        LOGGER.error("%s", exc)
        return 2

    worker = Worker([queue], connection=queue.connection)
    if queue.name in {rq_queue.queue_name(), rq_queue.extraction_queue_name()}:
        reap_on_start(queue)
    LOGGER.info(
        "RQ-воркер запущен: очередь %s, redis %s, данных %s, планировщик %s",
        queue.name,
        rq_queue.redacted_redis_url(url),
        jobs.redacted_database_url(),
        "выключен" if args.no_scheduler else "включён",
    )
    rq_level = "WARNING" if args.quiet else args.log_level
    try:
        worker.work(
            burst=bool(args.burst),
            logging_level=rq_level,
            max_jobs=args.max_jobs,
            with_scheduler=not args.no_scheduler,
        )
    finally:
        LOGGER.info("RQ-воркер остановлен")
        jobs.dispose_engines()
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Точка входа ``python -m app.rq_worker``."""
    try:
        return run(argv)
    except KeyboardInterrupt:  # pragma: no cover - интерактивная остановка
        LOGGER.warning("RQ-воркер прерван пользователем")
        return 130


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
