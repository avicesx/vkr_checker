"""Запуск RQ-воркера проверок: ``python -m app.rq_worker``.

Воркер слушает очередь ``checks`` в Redis (``REDIS_URL``) и выполняет задания
``app.jobs.run_check_job``. Таймаут одной попытки берётся из параметров самого
задания (``job_timeout`` = ``PROCESSING_TIMEOUT``), поэтому здесь ничего не
задаётся.

Остановка штатная: SIGTERM/SIGINT просят воркер доработать текущее задание и
выйти, досылающие обработчики возвращают код выхода 0.

Аргументы:
    ``--url`` / ``REDIS_URL`` — брокер RQ;
    ``--queue`` / ``RQ_QUEUE_NAME`` — имя очереди (по умолчанию ``checks``);
    ``--burst`` — обработать очередь и выйти (используется тестами и cron-запусками);
    ``--max-jobs N`` — выйти после N заданий;
    ``--log-level`` — уровень логов (по умолчанию ``INFO``);
    ``--quiet`` — без периодических сообщений в консоль.
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
from types import FrameType
from typing import Sequence

from redis import Redis
from rq import Queue, Worker

from . import jobs, rq_queue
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


def _install_signal_handlers(worker: Worker) -> None:
    """SIGTERM/SIGINT просят воркер остановиться после текущего задания."""

    def handle(signum: int, frame: FrameType | None) -> None:  # noqa: ARG001
        LOGGER.warning(
            "Получен сигнал %s (%s): завершаю текущую проверку и останавливаюсь",
            signum,
            signal.Signals(signum).name if hasattr(signal, "Signals") else signum,
        )
        worker.request_stop()

    for name in ("SIGTERM", "SIGINT"):
        signum = getattr(signal, name, None)
        if signum is None:
            continue
        try:
            signal.signal(signum, handle)
        except (ValueError, OSError):  # pragma: no cover - не главный поток
            LOGGER.debug("Не удалось установить обработчик %s", name)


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
    _install_signal_handlers(worker)
    LOGGER.info(
        "RQ-воркер запущен: очередь %s, redis %s, данных %s",
        queue.name,
        rq_queue.redacted_redis_url(url),
        jobs.redacted_database_url(),
    )
    rq_level = "WARNING" if args.quiet else args.log_level
    try:
        worker.work(
            burst=bool(args.burst),
            logging_level=rq_level,
            max_jobs=args.max_jobs,
            with_scheduler=False,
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
