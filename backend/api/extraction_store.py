"""Хранилище фоновых извлечений правил: файлы и строка ``extraction_job``.

Методичка кладётся в ``<UPLOAD_STORAGE_DIR>/extractions/<id>/guidelines.<ext>``,
готовый набор правил воркер сохраняет рядом как ``result.json``. API только
создаёт запись и читает состояние: сама обработка живёт в RQ-очереди
``extractions`` (модуль воркера — ``app.extraction_jobs``).

Путь к результату хранится в ``result_path``, но при чтении всё равно
проверяется через :meth:`ExtractionStore._stored_file`: API не должен отдавать
файлы за пределами каталога хранилища.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.orm import sessionmaker

from app import statuses
from app.errors import extraction_error_next_step, error_retryable
from app.models import ExtractionJob

from .models import CheckStatus, ExtractionResponse

#: Подкаталог хранилища для извлечений правил.
EXTRACTIONS_DIRNAME = "extractions"

#: Имя файла результата внутри каталога извлечения.
RESULT_FILENAME = "result.json"

#: Расширения методички, которые принимает API извлечения.
ALLOWED_EXTENSIONS = (".docx", ".pdf")


class ExtractionNotFoundError(LookupError):
    """Извлечения с указанным идентификатором нет."""


class ExtractionNotReadyError(RuntimeError):
    """Результат извлечения ещё не готов или его файл недоступен."""


class ExtractionStore:
    """Сохраняет методичку и состояние извлечения правил в PostgreSQL."""

    def __init__(self, storage_dir: Path | str, session_factory: sessionmaker) -> None:
        self.storage_dir = Path(storage_dir)
        self.extractions_dir = self.storage_dir / EXTRACTIONS_DIRNAME
        self.session_factory = session_factory

    def initialize(self) -> None:
        """Создаёт каталог извлечений с правами только для владельца."""
        self.extractions_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            os.chmod(self.extractions_dir, 0o700)
        except OSError:  # pragma: no cover - Windows/некоторые ФС не умеют chmod
            pass

    def create_extraction(
        self,
        filename: str,
        content: bytes,
        model: str | None = None,
    ) -> ExtractionResponse:
        """Сохраняет методичку и создаёт запись ``queued``.

        Файл пишется во временный каталог и переносится на место атомарно,
        чтобы при сбое не осталось полузаписанного документа. Строка в базе
        появляется только после успешной записи файла.
        """
        self.initialize()
        extraction_id = str(uuid4())
        created_at = datetime.now(timezone.utc)
        extension = Path(filename).suffix.lower()
        if extension not in ALLOWED_EXTENSIONS:
            extension = ".docx"
        final_dir = self.extractions_dir / extraction_id
        temporary_dir = Path(
            tempfile.mkdtemp(prefix=".upload-", dir=self.extractions_dir)
        )
        source_path = final_dir / f"guidelines{extension}"

        try:
            staged = temporary_dir / source_path.name
            staged.write_bytes(content)
            try:
                os.chmod(staged, 0o600)
            except OSError:  # pragma: no cover - Windows/некоторые ФС не умеют chmod
                pass
            os.replace(temporary_dir, final_dir)

            with self.session_factory.begin() as session:
                session.add(
                    ExtractionJob(
                        id=extraction_id,
                        status=statuses.STATUS_QUEUED,
                        filename=filename,
                        source_path=str(source_path),
                        model=model,
                        created_at=created_at,
                        queued_at=created_at,
                        attempts=0,
                        rules_count=0,
                    )
                )
        except Exception:
            shutil.rmtree(temporary_dir, ignore_errors=True)
            shutil.rmtree(final_dir, ignore_errors=True)
            raise

        return ExtractionResponse(
            id=extraction_id,
            status=CheckStatus.QUEUED,
            status_label=statuses.status_label(statuses.STATUS_QUEUED),
            created_at=created_at,
            queued_at=created_at,
            attempts=0,
            model=model,
            rules_count=0,
            result_available=False,
        )

    def mark_enqueue_failed(
        self,
        extraction_id: str,
        error_code: str,
        error_message: str,
    ) -> bool:
        """Помечает извлечение ``failed``, если Redis не принял задачу.

        Возвращает ``True``, если строка обновлена: клиент получил 503, и в
        базе не остаётся «висящего» извлечения в статусе ``queued``.
        """
        with self.session_factory.begin() as session:
            result = session.execute(
                update(ExtractionJob)
                .where(ExtractionJob.id == extraction_id)
                .values(
                    status=statuses.STATUS_FAILED,
                    finished_at=datetime.now(timezone.utc),
                    error_code=error_code[:64],
                    error_message=error_message,
                )
                .execution_options(synchronize_session=False)
            )
            return result.rowcount > 0

    def get_extraction(self, extraction_id: str) -> ExtractionResponse | None:
        """Возвращает состояние извлечения или ``None``, если записи нет."""
        with self.session_factory() as session:
            job = session.scalar(
                select(ExtractionJob).where(ExtractionJob.id == extraction_id)
            )
            if job is None:
                return None
            return self._to_response(job)

    def read_result(self, extraction_id: str) -> tuple[Path, str]:
        """Возвращает путь к ``result.json`` и имя файла для скачивания.

        :raises ExtractionNotFoundError: записи с таким id нет.
        :raises ExtractionNotReadyError: извлечение ещё не завершено или
            файл результата отсутствует.
        """
        with self.session_factory() as session:
            job = session.scalar(
                select(ExtractionJob).where(ExtractionJob.id == extraction_id)
            )
            if job is None:
                raise ExtractionNotFoundError("Извлечение не найдено")
            if statuses.normalize_status(job.status) != statuses.STATUS_COMPLETED:
                raise ExtractionNotReadyError("Результат извлечения ещё не готов")
            result_path = self._stored_file(job.result_path or self._default_result_path(job.id))
            if result_path is None:
                raise ExtractionNotReadyError("Результат извлечения ещё не готов")
            return result_path, f"{job.id}_rules.json"

    def _to_response(self, job: ExtractionJob) -> ExtractionResponse:
        """Собирает ответ API; ``result_available`` требует готовый файл."""
        extraction_status = statuses.normalize_status(job.status)
        result_available = (
            extraction_status == statuses.STATUS_COMPLETED
            and self._stored_file(
                job.result_path or self._default_result_path(job.id)
            )
            is not None
        )
        return ExtractionResponse(
            id=job.id,
            status=CheckStatus(extraction_status),
            status_label=statuses.status_label(extraction_status),
            created_at=job.created_at,
            stage=job.stage,
            attempts=job.attempts,
            model=job.model,
            rules_count=job.rules_count,
            result_available=result_available,
            error_code=job.error_code,
            error_message=job.error_message,
            error_next_step=(
                extraction_error_next_step(job.error_code) if job.error_code else None
            ),
            retryable=error_retryable(job.error_code) if job.error_code else False,
            queued_at=job.queued_at,
            started_at=job.started_at,
            finished_at=job.finished_at,
        )

    def result_path_for(self, extraction_id: str) -> Path:
        """Путь, куда воркер сохраняет ``result.json`` (для тестов и воркера)."""
        return self.extractions_dir / extraction_id / RESULT_FILENAME

    @staticmethod
    def _default_result_path(extraction_id: str) -> str:
        return f"{EXTRACTIONS_DIRNAME}/{extraction_id}/{RESULT_FILENAME}"

    def _stored_file(self, stored_path: str | None) -> Path | None:
        """Проверяет, что путь существует и не выходит за каталог хранилища."""
        if not stored_path:
            return None
        candidate = Path(stored_path)
        if not candidate.is_absolute():
            candidate = self.storage_dir / candidate
        try:
            resolved = candidate.resolve()
            storage_root = self.storage_dir.resolve()
        except OSError:
            return None
        if not resolved.is_relative_to(storage_root) or not resolved.is_file():
            return None
        return resolved
