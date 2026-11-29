"""Фоновый воркер очереди проверок.

Запускается отдельным процессом (``python -m app.worker``) в том же образе,
что и API. Воркер забирает задачи из ``upload_check``, вызывает пайплайн
``services.check_pipeline.run_check`` и переводит задачу в ``completed`` или
``failed``. Пайплайн импортируется лениво: модуль появляется отдельным этапом,
а тесты подставляют свою функцию через аргумент ``runner``.

Переменные окружения: ``DATABASE_URL`` (обязательна), ``UPLOAD_STORAGE_DIR``
(корень хранилища, по умолчанию ``data/checks``), ``ARTIFACT_DIR`` (каталог
результатов, по умолчанию ``<UPLOAD_STORAGE_DIR>/results``), ``POLL_INTERVAL``
(секунды, по умолчанию 2), ``PROCESSING_TIMEOUT`` (секунды, по умолчанию 600),
``CHECK_TIMEOUT`` (секунды, по умолчанию 300) и ``WORKER_CONCURRENCY``
(число потоков, по умолчанию 1).
"""

from __future__ import annotations

import dataclasses
import logging
import os
import signal
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from . import queue
from .database import create_database_engine, create_session_factory
from .models import UploadedCheck

LOGGER = logging.getLogger(__name__)

DEFAULT_POLL_INTERVAL = 2.0
DEFAULT_PROCESSING_TIMEOUT = 600.0
DEFAULT_CHECK_TIMEOUT = 300.0
DEFAULT_CONCURRENCY = 1
DEFAULT_ARTIFACT_SUBDIR = "results"

#: Поля, которые воркер переносит из результата пайплайна в запись проверки.
COMPLETION_FIELDS = (
    "total_findings",
    "error_count",
    "warning_count",
    "advice_count",
    "unchecked_count",
    "report_path",
    "annotated_path",
    "parse_mode",
    "ruleset_id",
)

Runner = Callable[..., Any]


def default_runner(
    check_id: str,
    session_factory: sessionmaker,
    storage_dir: str | Path,
    expected_attempt: int | None = None,
) -> Any:
    """Вызывает пайплайн проверки, импортируя его только в момент запуска.

    Пайплайн получает ту же фабрику сессий, корень хранилища и fencing-токен,
    что и воркер: он сам пишет стадию, находки и терминальный статус проверки,
    но только пока задача остаётся за этой попыткой.
    """
    from services.check_pipeline import run_check

    return run_check(
        check_id,
        session_factory,
        storage_dir,
        expected_attempt=expected_attempt,
    )


def completion_fields(result: Any) -> dict[str, Any]:
    """Извлекает из результата пайплайна поля, которые пишутся в ``upload_check``.

    Поддерживаются словарь, Pydantic-модель, dataclass и обычный объект.
    Отсутствующие и ``None``-поля не попадают в результат, чтобы не затирать
    значения, уже записанные пайплайном.
    """
    if result is None:
        return {}
    if isinstance(result, Mapping):
        data: Mapping[str, Any] = result
    elif hasattr(result, "model_dump"):
        data = result.model_dump()
    elif dataclasses.is_dataclass(result) and not isinstance(result, type):
        data = dataclasses.asdict(result)
    else:
        data = getattr(result, "__dict__", {})

    values: dict[str, Any] = {}
    for name in COMPLETION_FIELDS:
        value = data.get(name) if isinstance(data, Mapping) else None
        if value is None:
            continue
        if name in {"report_path", "annotated_path"}:
            values[name] = str(value)
        elif name in {"parse_mode", "ruleset_id"}:
            values[name] = str(value)
        else:
            values[name] = int(value)
    return values


def failure_details(exc: BaseException) -> tuple[str, str]:
    """Возвращает код и текст ошибки пайплайна для терминального ``failed``."""
    code = getattr(exc, "error_code", None) or getattr(exc, "code", None)
    message = getattr(exc, "error_message", None) or str(exc) or exc.__class__.__name__
    if not code:
        code = "pipeline_unavailable" if isinstance(exc, ImportError) else "internal_error"
    return str(code), str(message)


def _artifact_location(
    storage_dir: Path | None, artifact_dir: str | Path | None
) -> Path | None:
    """Проверяет каталог результатов, который ждёт API.

    Пайплайн всегда пишет артефакты в ``<storage_dir>/results``, а API ищет их
    относительно корня хранилища. Поэтому ``ARTIFACT_DIR`` может уточнять путь,
    но не может увести результаты из этого каталога.
    """
    if storage_dir is None:
        return Path(artifact_dir).expanduser() if artifact_dir is not None else None
    expected = (storage_dir / DEFAULT_ARTIFACT_SUBDIR).resolve()
    if artifact_dir is None:
        return expected
    candidate = Path(artifact_dir).expanduser().resolve()
    if candidate != expected:
        raise ValueError(
            "artifact_dir должен совпадать с <UPLOAD_STORAGE_DIR>/results, "
            f"получено {candidate}"
        )
    return candidate


class CheckWorker:
    """Опрашивает очередь проверок и доводит задачи до терминального статуса."""

    def __init__(
        self,
        session_factory: sessionmaker,
        *,
        runner: Runner | None = None,
        storage_dir: str | Path | None = None,
        artifact_dir: str | Path | None = None,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
        processing_timeout: float = DEFAULT_PROCESSING_TIMEOUT,
        check_timeout: float = DEFAULT_CHECK_TIMEOUT,
        concurrency: int = DEFAULT_CONCURRENCY,
    ) -> None:
        if poll_interval <= 0:
            raise ValueError("poll_interval должен быть положительным")
        if processing_timeout <= 0:
            raise ValueError("processing_timeout должен быть положительным")
        if check_timeout <= 0:
            raise ValueError("check_timeout должен быть положительным")
        if concurrency < 1:
            raise ValueError("concurrency не может быть меньше 1")
        self.session_factory = session_factory
        self.storage_dir = (
            Path(storage_dir).expanduser() if storage_dir is not None else None
        )
        self.artifact_dir = _artifact_location(self.storage_dir, artifact_dir)
        if runner is None:
            if self.storage_dir is None:
                raise ValueError(
                    "Для пайплайна по умолчанию задайте storage_dir "
                    "(UPLOAD_STORAGE_DIR)"
                )
            self.runner: Runner = lambda check_id, attempts: default_runner(
                check_id,
                self.session_factory,
                self.storage_dir,
                expected_attempt=attempts,
            )
        else:
            # Внешний runner в тестах остаётся функцией одного аргумента:
            # воркер сам передаёт fencing-токен в стандартный пайплайн.
            self.runner = lambda check_id, _attempts: runner(check_id)
        self.poll_interval = float(poll_interval)
        self.processing_timeout = float(processing_timeout)
        self.check_timeout = float(check_timeout)
        self.concurrency = int(concurrency)
        self._stop = threading.Event()
        self._orphans_cleaned = False

    @property
    def stopping(self) -> bool:
        """True, когда воркер получил запрос на штатное завершение."""
        return self._stop.is_set()

    def request_stop(self) -> None:
        """Просит воркер завершиться после текущей задачи."""
        self._stop.set()

    def run_once(self) -> bool:
        """Один цикл: вернуть зависшие задачи и обработать одну готовую.

        Возвращает ``True``, если задача была обработана, и ``False``, если
        очередь пуста. Удобно для тестов и ручных прогонов.
        """
        self._cleanup_orphans()
        self._recover_stale()
        item = self._claim()
        if item is None:
            return False
        self._process(item)
        return True

    def run_forever(self) -> None:
        """Запускает потоки опроса и завершается по ``request_stop``."""
        self._cleanup_orphans()
        LOGGER.info(
            "worker started poll_interval=%s processing_timeout=%s "
            "check_timeout=%s concurrency=%s artifact_dir=%s",
            self.poll_interval,
            self.processing_timeout,
            self.check_timeout,
            self.concurrency,
            self.artifact_dir,
        )
        threads = [
            threading.Thread(
                target=self._loop,
                name=f"check-worker-{index + 1}",
                daemon=False,
            )
            for index in range(self.concurrency)
        ]
        for thread in threads:
            thread.start()
        try:
            while not self._stop.wait(0.2):
                pass
        finally:
            for thread in threads:
                thread.join()
        LOGGER.info("worker stopped")

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                processed = self.run_once()
            except Exception:  # noqa: BLE001 — поток не должен умирать из-за сбоя цикла
                LOGGER.exception("worker cycle failed")
                processed = False
            if not processed:
                self._stop.wait(self.poll_interval)

    def _cleanup_orphans(self) -> None:
        """Один раз за жизнь воркера убирает временные каталоги после SIGKILL."""
        if self._orphans_cleaned:
            return
        self._orphans_cleaned = True
        if self.artifact_dir is None:
            return
        try:
            from services.check_pipeline import cleanup_orphaned_temp_dirs

            removed = cleanup_orphaned_temp_dirs(
                self.artifact_dir,
                max_age_seconds=2.0 * self.processing_timeout,
            )
        except Exception:  # noqa: BLE001 — уборка не должна мешать работе воркера
            LOGGER.exception(
                "orphan temp cleanup failed artifact_dir=%s", self.artifact_dir
            )
            return
        if removed:
            LOGGER.warning(
                "orphan temp dirs removed count=%s paths=%s",
                len(removed),
                [str(path) for path in removed],
            )

    def _recover_stale(self) -> None:
        with self.session_factory.begin() as session:
            recovery = queue.requeue_stale(session, self.processing_timeout)
        if recovery.requeued or recovery.failed:
            LOGGER.warning(
                "stale checks recovered requeued=%s failed=%s",
                list(recovery.requeued),
                list(recovery.failed),
            )

    def _claim(self) -> queue.ClaimedCheck | None:
        with self.session_factory.begin() as session:
            item = queue.claim_next(session)
        if item is not None:
            LOGGER.info(
                "check claimed check_id=%s attempts=%s stage=queued",
                item.id,
                item.attempts,
            )
        return item

    def _process(self, item: queue.ClaimedCheck) -> None:
        started = time.monotonic()
        LOGGER.info(
            "check started check_id=%s attempt=%s stage=processing",
            item.id,
            item.attempts,
        )
        try:
            result = self.runner(item.id, item.attempts)
        except queue.OwnershipLostError:
            LOGGER.info(
                "check ownership lost check_id=%s attempt=%s stage=processing",
                item.id,
                item.attempts,
            )
            return
        except Exception as exc:  # noqa: BLE001 — любая ошибка закрывает задачу
            code, message = failure_details(exc)
            LOGGER.exception(
                "check failed check_id=%s code=%s duration=%.3fs",
                item.id,
                code,
                self._duration(item.id, started),
            )
            self._persist_failure(item.id, code, message, item.attempts)
            return

        values = completion_fields(result)
        stage, changed = self._persist_completion(item.id, values, item.attempts)
        duration = self._duration(item.id, started)
        if changed:
            LOGGER.info(
                "check completed check_id=%s stage=%s duration=%.3fs",
                item.id,
                stage,
                duration,
            )
        else:
            LOGGER.info(
                "check settled by pipeline check_id=%s stage=%s duration=%.3fs",
                item.id,
                stage,
                duration,
            )

    def _duration(self, check_id: str, started: float) -> float:
        """Возвращает длительность проверки и предупреждает о превышении лимита."""
        duration = time.monotonic() - started
        if duration > self.check_timeout:
            LOGGER.warning(
                "check exceeded CHECK_TIMEOUT check_id=%s duration=%.3fs timeout=%.1fs",
                check_id,
                duration,
                self.check_timeout,
            )
        return duration

    def _persist_failure(
        self, check_id: str, code: str, message: str, expected_attempt: int
    ) -> None:
        try:
            from services.check_pipeline import sanitize_error_message

            message = sanitize_error_message(message)
        except Exception:  # noqa: BLE001 — пайплайн мог не импортироваться
            LOGGER.debug("error message sanitizer unavailable", exc_info=True)
        try:
            with self.session_factory.begin() as session:
                updated = queue.mark_failed(
                    session,
                    check_id,
                    code,
                    message,
                    expected_attempt=expected_attempt,
                )
            if not updated:
                LOGGER.info(
                    "check ownership lost check_id=%s attempt=%s stage=failure",
                    check_id,
                    expected_attempt,
                )
        except Exception:  # noqa: BLE001 — задача останется processing до requeue_stale
            LOGGER.exception("failed to persist failure check_id=%s", check_id)

    def _persist_completion(
        self,
        check_id: str,
        values: Mapping[str, Any],
        expected_attempt: int,
    ) -> tuple[str, bool]:
        try:
            with self.session_factory.begin() as session:
                return self._complete(session, check_id, values, expected_attempt)
        except Exception:  # noqa: BLE001 — задача останется processing до requeue_stale
            LOGGER.exception("failed to persist completion check_id=%s", check_id)
            return "unknown", False

    @staticmethod
    def _complete(
        session: Session,
        check_id: str,
        values: Mapping[str, Any],
        expected_attempt: int,
    ) -> tuple[str, bool]:
        check = session.get(UploadedCheck, check_id)
        if check is None:
            raise LookupError(f"проверка {check_id} не найдена")
        stage = check.stage or "completed"
        if check.status in queue.TERMINAL_STATUSES:
            LOGGER.info(
                "check already settled check_id=%s status=%s", check_id, check.status
            )
            return stage, False
        if check.status != queue.STATUS_PROCESSING or check.attempts != expected_attempt:
            LOGGER.info(
                "check ownership lost check_id=%s attempt=%s status=%s attempts=%s",
                check_id,
                expected_attempt,
                check.status,
                check.attempts,
            )
            return stage, False
        if not queue.mark_completed(
            session,
            check_id,
            expected_attempt=expected_attempt,
            **values,
        ):
            LOGGER.info(
                "check ownership lost check_id=%s attempt=%s stage=completed",
                check_id,
                expected_attempt,
            )
            return stage, False
        return stage, True


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise SystemExit(f"{name} должен быть числом, получено {raw!r}") from exc
    if value <= 0:
        raise SystemExit(f"{name} должен быть положительным, получено {value}")
    return value


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise SystemExit(f"{name} должен быть целым числом, получено {raw!r}") from exc
    if value < 1:
        raise SystemExit(f"{name} не может быть меньше 1, получено {value}")
    return value


def build_worker() -> tuple[CheckWorker, Engine]:
    """Собирает воркер и engine по переменным окружения."""
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        raise SystemExit("Для запуска воркера задайте переменную DATABASE_URL")
    engine = create_database_engine(database_url)
    session_factory = create_session_factory(engine)
    storage_dir = os.environ.get("UPLOAD_STORAGE_DIR") or "data/checks"
    worker = CheckWorker(
        session_factory,
        storage_dir=storage_dir,
        artifact_dir=os.environ.get("ARTIFACT_DIR") or None,
        poll_interval=_env_float("POLL_INTERVAL", DEFAULT_POLL_INTERVAL),
        processing_timeout=_env_float(
            "PROCESSING_TIMEOUT", DEFAULT_PROCESSING_TIMEOUT
        ),
        check_timeout=_env_float("CHECK_TIMEOUT", DEFAULT_CHECK_TIMEOUT),
        concurrency=_env_int("WORKER_CONCURRENCY", DEFAULT_CONCURRENCY),
    )
    return worker, engine


def main(argv: list[str] | None = None) -> int:
    """Точка входа ``python -m app.worker``."""
    del argv
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    worker, engine = build_worker()

    def _request_shutdown(signum: int, _frame: object) -> None:
        LOGGER.info("shutdown requested signal=%s", signum)
        worker.request_stop()

    for signal_name in ("SIGTERM", "SIGINT"):
        signum = getattr(signal, signal_name, None)
        if signum is None:
            continue
        try:
            signal.signal(signum, _request_shutdown)
        except (OSError, ValueError):
            LOGGER.debug("signal handler is not available signal=%s", signal_name)

    try:
        worker.run_forever()
    finally:
        engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
