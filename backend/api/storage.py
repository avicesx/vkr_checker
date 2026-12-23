from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import uuid4

from sqlalchemy import select, text, update
from sqlalchemy.engine import Engine
from sqlalchemy.orm import sessionmaker

from app import statuses
from app.artifact_names import (
    document_stem,
    user_report_filename,
    user_report_pdf_filename,
)
from app.errors import error_next_step, error_retryable
from app.migrations import apply_migrations
from app.models import UploadedCheck
from app.rule_types import seed_rule_types

from .models import CheckResponse, CheckStatus

#: Служебные поля отчёта, которые не должны попадать в ответ API.
INTERNAL_REPORT_PATH_KEYS = frozenset(
    {"report_path", "annotated_path", "thesis_path", "guidelines_path"}
)


class CheckNotFoundError(LookupError):
    """Проверка с указанным идентификатором не найдена."""


class CheckNotReadyError(RuntimeError):
    """Результат проверки ещё не готов или его артефакты недоступны."""


def _normalized_status(value: str) -> CheckStatus:
    """Статус строки в схеме API: легаси ``uploaded`` читается как ``queued``."""
    return CheckStatus(statuses.normalize_status(value))


class CheckStore:
    """Сохраняет загруженные файлы и статус проверки в PostgreSQL."""

    def __init__(
        self,
        storage_dir: Path | str,
        engine: Engine,
        session_factory: sessionmaker,
    ) -> None:
        self.storage_dir = Path(storage_dir)
        self.files_dir = self.storage_dir / "files"
        self.engine = engine
        self.session_factory = session_factory

    def initialize(self) -> None:
        self.storage_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.files_dir.mkdir(mode=0o700, exist_ok=True)
        os.chmod(self.storage_dir, 0o700)
        os.chmod(self.files_dir, 0o700)
        apply_migrations(self.engine)
        seed_rule_types(self.engine)

    def check_database_connection(self) -> None:
        """Проверяет доступность базы данных коротким запросом."""
        with self.engine.connect() as connection:
            connection.execute(text("SELECT 1"))

    def create_check(
        self,
        thesis_filename: str,
        thesis_content: bytes,
        guidelines_filename: str,
        guidelines_content: bytes,
        thesis_pdf_filename: str | None = None,
        thesis_pdf_content: bytes | None = None,
        *,
        ruleset_id: str | None = None,
    ) -> CheckResponse:
        check_id = str(uuid4())
        created_at = datetime.now(timezone.utc)
        queued_at = datetime.now(timezone.utc)
        temporary_dir = Path(tempfile.mkdtemp(prefix=".upload-", dir=self.files_dir))
        final_dir = self.files_dir / check_id
        thesis_extension = Path(thesis_filename).suffix.lower() or ".docx"
        thesis_path = final_dir / f"thesis{thesis_extension}"
        guidelines_extension = Path(guidelines_filename).suffix.lower()
        guidelines_path = final_dir / f"guidelines{guidelines_extension}"
        thesis_pdf_path = final_dir / "thesis.pdf"

        try:
            staged_thesis = temporary_dir / thesis_path.name
            staged_guidelines = temporary_dir / guidelines_path.name
            staged_thesis.write_bytes(thesis_content)
            staged_guidelines.write_bytes(guidelines_content)
            os.chmod(staged_thesis, 0o600)
            os.chmod(staged_guidelines, 0o600)
            if thesis_pdf_content is not None:
                staged_thesis_pdf = temporary_dir / thesis_pdf_path.name
                staged_thesis_pdf.write_bytes(thesis_pdf_content)
                os.chmod(staged_thesis_pdf, 0o600)
            os.replace(temporary_dir, final_dir)

            with self.session_factory.begin() as session:
                session.add(
                    UploadedCheck(
                        id=check_id,
                        status=CheckStatus.QUEUED.value,
                        created_at=created_at,
                        queued_at=queued_at,
                        thesis_filename=thesis_filename,
                        thesis_path=str(final_dir / thesis_path.name),
                        thesis_pdf_path=(
                            str(final_dir / thesis_pdf_path.name)
                            if thesis_pdf_content is not None
                            else None
                        ),
                        guidelines_filename=guidelines_filename,
                        guidelines_path=str(final_dir / guidelines_path.name),
                        ruleset_id=ruleset_id,
                    )
                )
        except Exception:
            shutil.rmtree(temporary_dir, ignore_errors=True)
            shutil.rmtree(final_dir, ignore_errors=True)
            raise

        return CheckResponse(
            id=check_id,
            status=CheckStatus.QUEUED,
            status_label=statuses.status_label(statuses.STATUS_QUEUED),
            created_at=created_at,
            queued_at=queued_at,
            attempts=0,
            total_findings=0,
            error_count=0,
            warning_count=0,
            advice_count=0,
            unchecked_count=0,
            result_available=False,
            ruleset_id=ruleset_id,
        )

    def mark_enqueue_failed(
        self,
        check_id: str,
        error_code: str,
        error_message: str,
    ) -> bool:
        """Помечает проверку ``failed``, если её не удалось поставить в очередь.

        Возвращает ``True``, если строка обновлена: клиент получил 503, и в
        базе не остаётся «висящей» проверки в статусе ``queued``/``processing``.
        """
        with self.session_factory.begin() as session:
            result = session.execute(
                update(UploadedCheck)
                .where(UploadedCheck.id == check_id)
                .values(
                    status=CheckStatus.FAILED.value,
                    finished_at=datetime.now(timezone.utc),
                    next_attempt_at=None,
                    error_code=error_code[:64],
                    error_message=error_message,
                )
                .execution_options(synchronize_session=False)
            )
            return result.rowcount > 0

    def get_check(self, check_id: str) -> CheckResponse | None:
        with self.session_factory() as session:
            check = session.scalar(
                select(UploadedCheck).where(UploadedCheck.id == check_id)
            )
            if check is None:
                return None
            return self._to_response(check)

    def read_report(self, check_id: str) -> dict[str, Any]:
        """Возвращает JSON-отчёт готовой проверки без служебных путей."""
        check = self._require_completed_check(check_id)
        report_path = self._resolve_stored_file(check.report_path)
        if report_path is None:
            raise CheckNotReadyError("Отчёт проверки недоступен")
        try:
            report = json.loads(report_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise CheckNotReadyError("Отчёт проверки недоступен") from exc
        if not isinstance(report, dict):
            raise CheckNotReadyError("Отчёт проверки недоступен")
        return self._without_storage_paths(report)

    def get_annotated_file(self, check_id: str) -> tuple[Path, str]:
        """Возвращает путь к размеченному документу и имя для скачивания."""
        check = self._require_completed_check(check_id)
        annotated_path = self._resolve_stored_file(check.annotated_path)
        if annotated_path is None:
            raise CheckNotReadyError("Размеченный документ недоступен")
        return annotated_path, self._download_filename(check.thesis_filename, annotated_path)

    def read_report_markdown(self, check_id: str) -> bytes | None:
        """Возвращает пользовательский Markdown-отчёт готовой проверки.

        ``None`` означает, что файл не сформирован или исчез: вызывающий код
        отличает это от неизвестной проверки (``CheckNotFoundError``) и от
        незавершённой (``CheckNotReadyError``). Читается только файл внутри
        каталога результатов — путь вычисляется, но всё равно проходит через
        ``_resolve_stored_file``.
        """
        check = self._require_completed_check(check_id)
        report_path = self._resolve_stored_file(self._report_markdown_path(check))
        if report_path is None:
            return None
        try:
            return report_path.read_bytes()
        except OSError:
            return None

    def report_markdown_download_name(self, check_id: str) -> str:
        """Возвращает имя ``<stem>_report.md`` для заголовка Content-Disposition."""
        check = self._require_completed_check(check_id)
        return user_report_filename(check.thesis_filename)

    def read_report_pdf(self, check_id: str) -> bytes | None:
        """Возвращает пользовательский PDF-отчёт готовой проверки.

        Семантика та же, что у :meth:`read_report_markdown`: ``None`` означает
        отсутствующий или исчезнувший файл, неизвестная проверка — исключение
        :class:`CheckNotFoundError`, незавершённая — :class:`CheckNotReadyError`.
        Необязательный отчёт читается только из ``results/<check_id>``.
        """
        check = self._require_completed_check(check_id)
        report_path = self._resolve_stored_file(self._report_pdf_path(check))
        if report_path is None:
            return None
        try:
            return report_path.read_bytes()
        except OSError:
            return None

    def report_pdf_download_name(self, check_id: str) -> str:
        """Возвращает имя ``<stem>_report.pdf`` для Content-Disposition."""
        check = self._require_completed_check(check_id)
        return user_report_pdf_filename(check.thesis_filename)

    def _require_completed_check(self, check_id: str) -> UploadedCheck:
        with self.session_factory() as session:
            check = session.scalar(
                select(UploadedCheck).where(UploadedCheck.id == check_id)
            )
            if check is None:
                raise CheckNotFoundError("Проверка не найдена")
            if _normalized_status(check.status) is not CheckStatus.COMPLETED:
                raise CheckNotReadyError("Результат проверки ещё не готов")
            session.expunge(check)
            return check

    def _to_response(self, check: UploadedCheck) -> CheckResponse:
        """Собирает ответ статуса; признак готовности требует оба артефакта."""
        check_status = _normalized_status(check.status)
        result_available = (
            check_status is CheckStatus.COMPLETED
            and self._resolve_stored_file(check.report_path) is not None
            and self._resolve_stored_file(check.annotated_path) is not None
        )
        return CheckResponse(
            id=check.id,
            status=check_status,
            status_label=statuses.status_label(check_status.value),
            created_at=check.created_at,
            stage=check.stage,
            attempts=check.attempts,
            total_findings=check.total_findings,
            error_count=check.error_count,
            warning_count=check.warning_count,
            advice_count=check.advice_count,
            unchecked_count=check.unchecked_count,
            result_available=result_available,
            error_code=check.error_code,
            error_message=check.error_message,
            error_next_step=(
                error_next_step(check.error_code) if check.error_code else None
            ),
            retryable=error_retryable(check.error_code) if check.error_code else False,
            ruleset_id=check.ruleset_id,
            queued_at=check.queued_at,
            started_at=check.started_at,
            finished_at=check.finished_at,
        )

    def _report_markdown_path(self, check: UploadedCheck) -> str:
        """Относительный путь пользовательского отчёта в каталоге результатов."""
        filename = user_report_filename(check.thesis_filename)
        return (PurePosixPath("results") / check.id / filename).as_posix()

    def _report_pdf_path(self, check: UploadedCheck) -> str:
        """Относительный путь пользовательского PDF-отчёта."""
        filename = user_report_pdf_filename(check.thesis_filename)
        return (PurePosixPath("results") / check.id / filename).as_posix()

    def _resolve_stored_file(self, stored_path: str | None) -> Path | None:
        """Проверяет, что путь из БД существует и не выходит за каталог хранилища."""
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

    def _without_storage_paths(self, value: Any) -> Any:
        """Убирает из отчёта служебные поля и абсолютные пути хранилища."""
        if isinstance(value, dict):
            return {
                key: self._without_storage_paths(item)
                for key, item in value.items()
                if key not in INTERNAL_REPORT_PATH_KEYS
            }
        if isinstance(value, list):
            return [self._without_storage_paths(item) for item in value]
        if isinstance(value, str):
            for prefix in self._storage_path_prefixes():
                value = re.sub(
                    rf"{re.escape(prefix)}[^\s\"']*",
                    "",
                    value,
                )
            return value
        return value

    def _storage_path_prefixes(self) -> tuple[str, ...]:
        prefixes = {str(self.storage_dir)}
        try:
            prefixes.add(str(self.storage_dir.resolve()))
        except OSError:
            pass
        return tuple(sorted(prefixes, key=len, reverse=True))

    @staticmethod
    def _download_filename(thesis_filename: str | None, annotated_path: Path) -> str:
        """Строит безопасное имя вида <stem>_annotated.<ext> для Content-Disposition."""
        return f"{document_stem(thesis_filename)}_annotated{annotated_path.suffix.lower()}"
