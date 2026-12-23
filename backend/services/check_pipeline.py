"""Единый пайплайн проверки: разбор → правила → отчёт → аннотация → артефакты.

Сервис вызывают воркер очереди и CLI. Он читает строку ``upload_check``, сам
выбирает режим разбора по суффиксу (``.docx``/``.doc``/``.odt`` → ``docx_only``,
``.pdf`` → ``pdf_only``; если рядом лежит загруженный ``thesis_pdf_path``,
DOCX-форматы разбираются в ``docx_pdf`` с точными страницами; методичка в
проверке не участвует), прогоняет движок правил, собирает отчёт и
аннотированный документ, складывает артефакты в
``<storage>/results/<check_id>/`` и одной транзакцией фиксирует ``completed``,
счётчики и строки ``finding``.

Идемпотентность: повторный запуск той же проверки удаляет прежние строки
находок и заменяет каталог результатов целиком, поэтому дублей не остаётся.
Артефакты сначала пишутся во временный каталог ``results/.tmp-<uuid>`` и
переносятся в ``results/<check_id>`` только под блокировкой строки и после
проверки fencing-токена ``expected_attempt``; проигравший исполнитель удаляет
только свой временный каталог и не трогает находки и артефакты победителя.
При ошибке владельца временный каталог и старые результаты удаляются, а
проверка получает ``failed`` с классифицированным ``error_code``.
"""
from __future__ import annotations

import logging
import json
import os
import re
import shutil
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Optional, Sequence
from uuid import uuid4

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from app import statuses
from app.errors import (
    OwnershipLostError,
    classify_exception,
    error_spec,
    is_encrypted_document,
)
from app.artifact_names import (
    document_stem,
    user_report_filename,
    user_report_pdf_filename,
)
from app.models import Finding, UploadedCheck
from parser.core.schema import ParsedDocument
from rule_engine import RuleEngine
from rule_engine.findings import RuleCheckReport
from rule_engine.rules import RuleSet
from services.annotation import annotate_document
from services.document_parsing import DocumentConversionError, parse_document
from services.check_rulesets import ResolvedCheckRuleset, resolve_check_ruleset
from services.guideline_registry import RulesetRegistryError
from services.rulesets import RulesetResolutionError, RulesetSpec
from violation_reports import (
    ViolationReport,
    build_violation_report,
    render_report_pdf,
    render_user_markdown,
)

__all__ = [
    "CheckPipelineError",
    "CheckResult",
    "OwnershipLostError",
    "PIPELINE_STAGES",
    "cleanup_orphaned_temp_dirs",
    "run_check",
    "sanitize_error_message",
]

logger = logging.getLogger(__name__)

#: Имена стадий, которые пайплайн выставляет в ``upload_check.stage``.
PIPELINE_STAGES = ("parse", "rules", "report", "annotation")

_SESSION_FACTORY = Callable[[], Session]

#: Суффикс → режим разбора. Legacy-форматы конвертируются в .docx.
_PARSE_MODE_BY_SUFFIX = {
    ".docx": "docx_only",
    ".doc": "docx_only",
    ".odt": "docx_only",
    ".pdf": "pdf_only",
}

#: Форматы, для которых загруженный PDF-эталон включает режим ``docx_pdf``.
#: Для ``.pdf`` второй файл не имеет смысла и игнорируется.
_DOCX_PAIRABLE_SUFFIXES = frozenset({".docx", ".doc", ".odt"})

#: Текст для ``conversion_error``: пользователю нужен следующий шаг, а не детали LO.
#: Источник — общий каталог ошибок, чтобы API и пайплайн говорили одинаково.
_CONVERSION_ERROR_MESSAGE = error_spec("conversion_error").message

#: Форматы, у которых проверяем пароль до разбора: зашифрованный OOXML — OLE-файл.
_ENCRYPTABLE_SUFFIXES = frozenset({".docx"})

#: Категориальная уверенность движка → число в ``finding.confidence``.
_CONFIDENCE_SCORES = {
    "high": Decimal("1.0"),
    "medium": Decimal("0.5"),
    "low": Decimal("0.25"),
}

#: Таймаут обработки по умолчанию; cleanup живёт вдвое дольше (как в воркере).
_DEFAULT_PROCESSING_TIMEOUT = 600.0

#: Временные каталоги, которые пайплайн и прежние версии воркера оставляли
#: в ``results``. Убираем только их и только по возрасту.
_TEMP_DIR_PREFIX = ".tmp-"
_STAGING_DIR_RE = re.compile(r"^\.[A-Za-z0-9_-]{8,}\.staging-")

#: Пути в текстах исключений. Windows-путь может прийти с удвоенными
#: обратными слэшами (pymupdf), поэтому замена делается и по вариантам пути.
_WINDOWS_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9])[A-Za-z]:[\\/]+"
    r"(?:[^\\/:\r\n<>|\"'*?]+[\\/]+)*[^\\/:\r\n<>|\"'*?]*"
)
#: Ведущий слэш не должен быть частью URL (``https://...``).
_POSIX_PATH_RE = re.compile(
    r"(?<![\w:/])/(?:[^\s/\\:*?\"<>|]+/)+[^\s/\\:*?\"<>|]*"
)
#: Внутренние пути артефактов: ``results/<id>/report.json``, ``files/<id>/...``.
_INTERNAL_PATH_RE = re.compile(
    r"(?<![\w-])(?:results|files)[\\/][0-9A-Za-z-]{8,}(?:[\\/][^\s'\"<>|]*)?"
)

_DEFAULT_ERROR_MESSAGE = "Не удалось выполнить проверку."


class CheckPipelineError(RuntimeError):
    """Проверку нельзя выполнить: строки в очереди нет или сломана БД.

    Ошибки самого документа и движка не приводят к этому исключению — они
    возвращаются как ``CheckResult(status="failed")``.
    """


@dataclass(frozen=True, slots=True)
class CheckResult:
    """Итог одного запуска пайплайна."""

    check_id: str
    status: str
    parse_mode: Optional[str]
    ruleset_id: str
    ruleset_version: str
    total_findings: int = 0
    error_count: int = 0
    warning_count: int = 0
    advice_count: int = 0
    unchecked_count: int = 0
    findings_saved: int = 0
    report_path: Optional[str] = None
    annotated_path: Optional[str] = None
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    duration_seconds: float = 0.0


@dataclass(frozen=True, slots=True)
class _CheckRow:
    thesis_path: str
    thesis_filename: str
    guidelines_filename: str
    ruleset_id: Optional[str]
    thesis_pdf_path: Optional[str] = None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _remove_results(
    staging_dir: Optional[Path] = None,
    final_dir: Optional[Path] = None,
) -> None:
    """Убирает недописанные артефакты и, при явном запросе, старые результаты."""
    if staging_dir is not None:
        shutil.rmtree(staging_dir, ignore_errors=True)
    if final_dir is not None:
        shutil.rmtree(final_dir, ignore_errors=True)


def _orphan_max_age_seconds() -> float:
    """Возраст, после которого временный каталог считается осиротевшим."""
    raw = os.environ.get("PROCESSING_TIMEOUT")
    timeout = _DEFAULT_PROCESSING_TIMEOUT
    if raw:
        try:
            candidate = float(raw)
        except ValueError:
            logger.warning(
                "PROCESSING_TIMEOUT=%r не число; использую %s",
                raw,
                _DEFAULT_PROCESSING_TIMEOUT,
            )
        else:
            if candidate > 0:
                timeout = candidate
            else:
                logger.warning(
                    "PROCESSING_TIMEOUT=%r должен быть положительным", raw
                )
    return 2.0 * timeout


def _is_temp_artifact_dir(name: str) -> bool:
    """True для каталогов, которые пайплайн создаёт до публикации результата."""
    return name.startswith(_TEMP_DIR_PREFIX) or bool(_STAGING_DIR_RE.match(name))


def cleanup_orphaned_temp_dirs(
    results_dir: str | Path,
    *,
    max_age_seconds: Optional[float] = None,
    now: Optional[float] = None,
) -> list[Path]:
    """Удаляет старые временные каталоги внутри ``results``.

    После SIGKILL воркер не успевает убрать ``results/.tmp-*`` или
    ``results/.<id>.staging-*``. Чистим только такие каталоги, только
    непосредственных детей ``results`` и только если они старше
    ``max_age_seconds`` (по умолчанию 2 × ``PROCESSING_TIMEOUT``). Свежие
    каталоги и итоговые каталоги проверок не трогаем; ошибки файловой системы
    пишем в лог и продолжаем уборку.
    """
    if max_age_seconds is None:
        max_age = _orphan_max_age_seconds()
    else:
        max_age = float(max_age_seconds)
    if max_age <= 0:
        logger.warning("Возраст уборки временных каталогов должен быть > 0")
        return []

    root = Path(results_dir)
    try:
        entries = list(root.iterdir())
    except FileNotFoundError:
        return []
    except OSError as exc:
        logger.warning("Не удалось прочитать каталог результатов %s: %s", root, exc)
        return []

    current_time = time.time() if now is None else float(now)
    removed: list[Path] = []
    for entry in entries:
        if not _is_temp_artifact_dir(entry.name):
            continue
        try:
            if entry.is_symlink() or not entry.is_dir():
                continue
            if current_time - entry.stat().st_mtime <= max_age:
                continue
            shutil.rmtree(entry)
        except OSError as exc:
            logger.warning("Не удалось удалить временный каталог %s: %s", entry, exc)
            continue
        removed.append(entry)

    if removed:
        logger.info(
            "Удалены осиротевшие временные каталоги: %s",
            ", ".join(str(path) for path in removed),
        )
    return removed


def _last_path_segment(match: re.Match[str]) -> str:
    """Оставляет от найденного абсолютного пути только имя файла."""
    value = match.group(0).rstrip("\\/")
    if not value:
        return ""
    return re.split(r"[\\/]+", value)[-1]


def _redact_known_path(text: str, path: Optional[Path]) -> str:
    """Заменяет конкретный путь (и его экранированные варианты) на имя файла."""
    if path is None:
        return text
    raw = str(path)
    variants = {raw, raw.replace("\\", "\\\\"), Path(raw).as_posix()}
    for variant in sorted(variants, key=len, reverse=True):
        if variant:
            text = text.replace(variant, path.name)
    return text


def sanitize_error_message(
    text: str,
    *,
    source: Optional[Path] = None,
    storage_dir: Optional[Path] = None,
) -> str:
    """Готовит безопасный для API текст ошибки без абсолютных и внутренних путей.

    Полный текст исключения (с путями) остаётся только в логе: в
    ``upload_check.error_message`` и ответе API попадает человеческое описание.
    """
    value = " ".join(str(text or "").split())
    if not value:
        return _DEFAULT_ERROR_MESSAGE
    value = _redact_known_path(value, source)
    value = _redact_known_path(value, storage_dir)
    value = _WINDOWS_PATH_RE.sub(_last_path_segment, value)
    value = _POSIX_PATH_RE.sub(_last_path_segment, value)
    value = _INTERNAL_PATH_RE.sub(_last_path_segment, value)
    value = " ".join(value.split())
    if not value:
        return _DEFAULT_ERROR_MESSAGE
    if len(value) > 2000:
        value = value[:1997].rstrip() + "..."
    return value


def _secure_results(root: Path) -> None:
    """Ограничивает доступ к опубликованным артефактам: каталоги 0700, файлы 0600.

    Ошибки ``chmod`` не отменяют уже опубликованный результат, но пишутся в лог:
    на некоторых файловых системах (например, Windows) точные POSIX-права
    недоступны.
    """
    try:
        os.chmod(root, 0o700)
    except OSError as exc:
        logger.warning("Не удалось ограничить права каталога %s: %s", root, exc)
    for path in root.rglob("*"):
        mode = 0o700 if path.is_dir() else 0o600
        try:
            os.chmod(path, mode)
        except OSError as exc:
            logger.warning("Не удалось ограничить права %s: %s", path, exc)


def _ownership_error(
    check_id: str,
    expected_attempt: int,
    *,
    status: str,
    attempts: int,
) -> OwnershipLostError:
    """Собирает отказ по владению с понятным для лога текстом."""
    return OwnershipLostError(
        f"владение проверкой {check_id} потеряно: ожидалась попытка "
        f"{expected_attempt}, сейчас attempts={attempts}, status={status}"
    )


def _describe_exception(
    exc: BaseException,
    source: Path,
    storage_dir: Optional[Path] = None,
) -> str:
    """Короткое сообщение об ошибке без абсолютного пути к файлу.

    Полный текст исключения пишется в лог воркера: он может содержать путь
    пользователя и нужен только для диагностики.
    """
    raw = str(exc).strip() or exc.__class__.__name__
    logger.warning("Детали ошибки пайплайна: %s", raw)
    return sanitize_error_message(raw, source=source, storage_dir=storage_dir)


def _load_check(session_factory: _SESSION_FACTORY, check_id: str) -> Optional[_CheckRow]:
    with session_factory() as session:
        check = session.scalar(select(UploadedCheck).where(UploadedCheck.id == check_id))
        if check is None:
            return None
        return _CheckRow(
            thesis_path=check.thesis_path,
            thesis_filename=check.thesis_filename,
            guidelines_filename=check.guidelines_filename,
            ruleset_id=check.ruleset_id,
            thesis_pdf_path=check.thesis_pdf_path,
        )


def _thesis_source(raw_path: str, storage_dir: Path) -> Path:
    """Путь к файлу проверки; относительный путь трактуется от storage_dir."""
    source = Path(raw_path)
    if not source.is_absolute():
        source = storage_dir / source
    return source


def _resolve_ruleset(
    session_factory: _SESSION_FACTORY,
    row: _CheckRow,
    ruleset: Optional[RulesetSpec],
) -> ResolvedCheckRuleset:
    """Выбирает набор с учётом реестра подтверждённых правил, без base по умолчанию."""
    with session_factory() as session:
        return resolve_check_ruleset(
            session, explicit=ruleset, stored=row.ruleset_id
        )


def _set_stage(
    session_factory: _SESSION_FACTORY,
    check_id: str,
    stage: str,
    expected_attempt: Optional[int],
) -> None:
    with session_factory.begin() as session:
        statement = update(UploadedCheck).where(UploadedCheck.id == check_id)
        if expected_attempt is not None:
            statement = statement.where(
                UploadedCheck.status == statuses.STATUS_PROCESSING,
                UploadedCheck.attempts == expected_attempt,
            )
        result = session.execute(statement.values(stage=stage))
        if result.rowcount:
            return
        if expected_attempt is None:
            raise CheckPipelineError(f"проверка {check_id} исчезла из очереди")
        check = session.get(UploadedCheck, check_id)
        if check is None:
            raise CheckPipelineError(f"проверка {check_id} исчезла из очереди")
        raise _ownership_error(
            check_id,
            expected_attempt,
            status=check.status,
            attempts=check.attempts or 0,
        )


def _enter_stage(
    session_factory: _SESSION_FACTORY,
    check_id: str,
    stage: str,
    expected_attempt: Optional[int],
    staging_dir: Optional[Path],
) -> None:
    """Пишет стадию, но только пока исполнитель владеет задачей.

    При потере владения незавершённый временный каталог удаляется: итоговый
    каталог и ``finding`` нового владельца остаются нетронутыми.
    """
    try:
        _set_stage(session_factory, check_id, stage, expected_attempt)
    except OwnershipLostError:
        _remove_results(staging_dir=staging_dir)
        raise
    except CheckPipelineError:
        _remove_results(staging_dir=staging_dir)
        raise
    except Exception as exc:  # pragma: no cover - защита от сбоя БД
        _remove_results(staging_dir=staging_dir)
        raise CheckPipelineError(
            "не удалось обновить стадию проверки: "
            f"{sanitize_error_message(str(exc))}"
        ) from exc


def _fail(
    session_factory: _SESSION_FACTORY,
    check_id: str,
    *,
    expected_attempt: Optional[int],
    code: str,
    message: str,
    stage: Optional[str],
    parse_mode: Optional[str],
    ruleset_id: Optional[str],
    final_dir: Optional[Path],
    staging_dir: Optional[Path],
    started_monotonic: float,
    ruleset_version: str = "",
) -> CheckResult:
    """Фиксирует failed, но только пока исполнитель владеет задачей.

    Временный каталог удаляется всегда. Итоговый каталог и строки ``finding``
    удаляются только после fencing-проверки под блокировкой строки, поэтому
    проигравший не может испортить результат победителя.
    """
    message = sanitize_error_message(message)
    _remove_results(staging_dir=staging_dir)
    with session_factory.begin() as session:
        check = session.scalar(
            select(UploadedCheck).where(UploadedCheck.id == check_id).with_for_update()
        )
        if check is None:
            raise CheckPipelineError(f"проверка {check_id} исчезла из очереди")
        if expected_attempt is not None and (
            check.status != statuses.STATUS_PROCESSING
            or (check.attempts or 0) != expected_attempt
        ):
            raise _ownership_error(
                check_id,
                expected_attempt,
                status=check.status,
                attempts=check.attempts or 0,
            )
        _remove_results(final_dir=final_dir)
        session.execute(delete(Finding).where(Finding.check_id == check_id))
        check.status = "failed"
        check.finished_at = _utcnow()
        check.stage = stage
        check.error_code = code
        check.error_message = message
        check.total_findings = 0
        check.error_count = 0
        check.warning_count = 0
        check.advice_count = 0
        check.unchecked_count = 0
        check.report_path = None
        check.annotated_path = None
        if parse_mode is not None:
            check.parse_mode = parse_mode
        if ruleset_id is not None:
            check.ruleset_id = ruleset_id
    duration = time.monotonic() - started_monotonic
    logger.warning(
        "Проверка %s завершилась ошибкой %s (%s, %.1f c): %s",
        check_id,
        code,
        statuses.status_label(statuses.STATUS_FAILED),
        duration,
        message,
        extra={
            "check_id": check_id,
            "stage": stage,
            "duration": round(duration, 3),
            "error_code": code,
            "status": statuses.STATUS_FAILED,
        },
    )
    return CheckResult(
        check_id=check_id,
        status="failed",
        parse_mode=parse_mode,
        ruleset_id=ruleset_id or "",
        ruleset_version=ruleset_version,
        error_code=code,
        error_message=message,
        duration_seconds=duration,
    )


def _section_labels(document: ParsedDocument) -> dict[str, str]:
    """block_id → ближайший заголовок дерева документа (для ``finding.section``)."""
    labels: dict[str, str] = {}

    def walk(nodes: Sequence[Any], parent_title: Optional[str]) -> None:
        for node in nodes:
            title = " ".join(str(getattr(node, "title", "") or "").split())
            effective = title or parent_title
            if effective:
                for block_id in getattr(node, "direct_block_ids", []) or []:
                    labels[str(block_id)] = effective
            walk(getattr(node, "children", []) or [], effective)

    walk(getattr(document, "document_tree", []) or [], None)
    return labels


def _confidence_score(value: Optional[str]) -> Optional[Decimal]:
    if value is None:
        return None
    return _CONFIDENCE_SCORES.get(str(value))


def _finding_rows(
    check_id: str,
    violations: Sequence[Any],
    document: ParsedDocument,
) -> list[Finding]:
    """Строки ``finding`` из находок движка; замечания парсера остаются в JSON."""
    labels = _section_labels(document)
    rows: list[Finding] = []
    for position, violation in enumerate(violations):
        location = violation.location
        block_id = location.block_id
        rows.append(
            Finding(
                check_id=check_id,
                rule_key=violation.rule_id,
                code=violation.code,
                kind=violation.kind,
                severity=violation.severity,
                evidence=violation.evidence,
                confidence=_confidence_score(violation.confidence),
                message=violation.message,
                expected_text=violation.expected_text or None,
                found_text=violation.found_text or None,
                block_id=block_id,
                container_type=location.container_type,
                page_start=location.page_start_est,
                page_end=location.page_end_est,
                section=labels.get(str(block_id)) if block_id else None,
                char_start=location.char_start,
                char_end=location.char_end,
                snippet=location.snippet or None,
                position=position,
            )
        )
    return rows


def _run_log(
    *,
    check_id: str,
    source: Path,
    parse_mode: str,
    ruleset: RuleSet,
    started_at: datetime,
    finished_at: datetime,
    durations: dict[str, float],
    total: int,
    error_count: int,
    warning_count: int,
    advice_count: int,
    unchecked_count: int,
    annotation: Any,
    report_markdown_name: Optional[str] = None,
    report_pdf_name: Optional[str] = None,
) -> str:
    artifacts = ["report.json", "report.md", f"annotated{source.suffix.lower()}"]
    if report_markdown_name:
        artifacts.append(report_markdown_name)
    if report_pdf_name:
        artifacts.append(report_pdf_name)
    lines = [
        f"check_id: {check_id}",
        f"source: {source.name}",
        f"parse_mode: {parse_mode}",
        f"ruleset: {ruleset.ruleset_id} {ruleset.ruleset_version}",
        f"started_at: {started_at.isoformat()}",
        f"finished_at: {finished_at.isoformat()}",
        f"duration_seconds: {sum(durations.values()):.3f}",
        "stages: " + ", ".join(f"{stage}={seconds:.3f}s" for stage, seconds in durations.items()),
        (
            f"findings: total={total} error={error_count} warning={warning_count} "
            f"advice={advice_count} unchecked={unchecked_count}"
        ),
        (
            f"annotation: total={annotation.findings_total} "
            f"placed={annotation.findings_anchored} "
            f"unplaced={annotation.findings_unplaced} losses={annotation.losses}"
        ),
        "artifacts: " + ", ".join(artifacts),
    ]
    return "\n".join(lines) + "\n"


def _artifact_path(path: Path, storage_dir: Path) -> str:
    try:
        return path.relative_to(storage_dir).as_posix()
    except ValueError:  # pragma: no cover - storage_dir всегда родитель
        return path.as_posix()


def run_check(
    check_id: str,
    session_factory: _SESSION_FACTORY,
    storage_dir: str | Path,
    *,
    ruleset: Optional[RulesetSpec] = None,
    expected_attempt: Optional[int] = None,
) -> CheckResult:
    """Выполняет проверку ``check_id`` и фиксирует результат в БД.

    :param check_id: идентификатор строки ``upload_check``.
    :param session_factory: фабрика сессий SQLAlchemy (``sessionmaker``).
    :param storage_dir: корень хранилища; результаты попадут в
        ``<storage_dir>/results/<check_id>/``.
    :param ruleset: явный набор правил; важнее ``upload_check.ruleset_id``.
        Базовый набор выбирается только явно (``base``/``default`` или
        ``RulesetSpec`` базового профиля); без выбора проверка завершается
        ``failed/ruleset_not_selected``.
    :param expected_attempt: fencing-токен из ``app.jobs.start_attempt``. Если задан,
        стадии и терминальный статус пишутся только пока строка остаётся
        ``processing`` с этим номером попытки; иначе поднимается
        ``OwnershipLostError``, а чужие находки и артефакты не трогаются.
        ``None`` оставлен для ручных запусков вне очереди.
    :return: ``CheckResult`` со статусом, счётчиками и путями к артефактам.
    :raises CheckPipelineError: проверки нет в очереди или сломана БД.
    :raises OwnershipLostError: задачу уже перехватил другой исполнитель.
    """
    started_at = _utcnow()
    started_monotonic = time.monotonic()
    storage = Path(storage_dir).expanduser().resolve()
    results_root = storage / "results"
    final_dir = results_root / check_id
    cleanup_orphaned_temp_dirs(results_root)

    row = _load_check(session_factory, check_id)
    if row is None:
        raise CheckPipelineError(f"проверка {check_id} не найдена в upload_check")
    source = _thesis_source(row.thesis_path, storage)

    suffix = source.suffix.lower()
    derived_mode = _PARSE_MODE_BY_SUFFIX.get(suffix)
    active_parse_mode = derived_mode
    reference_pdf: Optional[Path] = None

    if derived_mode is None:
        message = (
            f"Неподдерживаемый формат файла {source.name!r}; "
            "проверяются только документы .docx, .doc, .odt и .pdf."
        )
        return _fail(
            session_factory,
            check_id,
            expected_attempt=expected_attempt,
            code="unsupported_format",
            message=message,
            stage=None,
            parse_mode=active_parse_mode,
            ruleset_id=None,
            final_dir=final_dir,
            staging_dir=None,
            started_monotonic=started_monotonic,
        )

    active_parse_mode = derived_mode
    # Загруженный PDF-эталон уточняет физические страницы только для DOCX-ветки:
    # для одиночного .pdf второй файл бессмысленен и не читается.
    if row.thesis_pdf_path and suffix in _DOCX_PAIRABLE_SUFFIXES:
        reference_pdf = _thesis_source(row.thesis_pdf_path, storage)
        active_parse_mode = "docx_pdf"
    if not source.is_file():
        return _fail(
            session_factory,
            check_id,
            expected_attempt=expected_attempt,
            code="parse_error",
            message=f"Файл проверки не найден: {source.name}.",
            stage="parse",
            parse_mode=active_parse_mode,
            ruleset_id=row.ruleset_id,
            final_dir=final_dir,
            staging_dir=None,
            started_monotonic=started_monotonic,
        )
    try:
        size = source.stat().st_size
    except OSError as exc:
        size = 0
        logger.warning("Не удалось прочитать размер %s: %s", source, exc)
    if size == 0:
        return _fail(
            session_factory,
            check_id,
            expected_attempt=expected_attempt,
            code="parse_error",
            message=f"Файл проверки пуст: {source.name}.",
            stage="parse",
            parse_mode=active_parse_mode,
            ruleset_id=row.ruleset_id,
            final_dir=final_dir,
            staging_dir=None,
            started_monotonic=started_monotonic,
        )

    if suffix in _ENCRYPTABLE_SUFFIXES and is_encrypted_document(source):
        # Зашифрованный .docx — OLE-контейнер с EncryptedPackage: парсер увидит
        # «битый ZIP», поэтому проверяем пароль заранее и даём отдельный код.
        logger.warning(
            "Проверка %s: документ %s зашифрован паролем", check_id, source.name
        )
        return _fail(
            session_factory,
            check_id,
            expected_attempt=expected_attempt,
            code="encrypted_docx",
            message=error_spec("encrypted_docx").message,
            stage="parse",
            parse_mode=active_parse_mode,
            ruleset_id=row.ruleset_id,
            final_dir=final_dir,
            staging_dir=None,
            started_monotonic=started_monotonic,
        )

    if reference_pdf is not None and not reference_pdf.is_file():
        return _fail(
            session_factory,
            check_id,
            expected_attempt=expected_attempt,
            code="parse_error",
            message=(
                "Не найден PDF-эталон для точных страниц: "
                f"{reference_pdf.name}."
            ),
            stage="parse",
            parse_mode=active_parse_mode,
            ruleset_id=row.ruleset_id,
            final_dir=final_dir,
            staging_dir=None,
            started_monotonic=started_monotonic,
        )

    try:
        selection = _resolve_ruleset(session_factory, row, ruleset)
        active_ruleset = selection.engine
    except RulesetResolutionError as exc:
        # ``ruleset_unknown`` сохраняет прежний контракт ручного выбора
        # несуществующего профиля; остальные коды (в первую очередь
        # ruleset_not_selected) отдают клиенту точную причину.
        legacy_unknown = exc.code == "ruleset_unknown"
        code = "ruleset_error" if legacy_unknown else exc.code
        return _fail(
            session_factory,
            check_id,
            expected_attempt=expected_attempt,
            code=code,
            message=(
                "Не удалось загрузить набор правил: "
                f"{_describe_exception(exc, source, storage)}"
                if legacy_unknown
                else error_spec(code).message
            ),
            stage="rules",
            parse_mode=active_parse_mode,
            ruleset_id=row.ruleset_id,
            final_dir=final_dir,
            staging_dir=None,
            started_monotonic=started_monotonic,
        )
    except RulesetRegistryError as exc:
        code = exc.code or "ruleset_error"
        return _fail(
            session_factory,
            check_id,
            expected_attempt=expected_attempt,
            code=code,
            message=error_spec(code).message,
            stage="rules",
            parse_mode=active_parse_mode,
            ruleset_id=row.ruleset_id,
            final_dir=final_dir,
            staging_dir=None,
            started_monotonic=started_monotonic,
        )
    except Exception as exc:
        return _fail(
            session_factory,
            check_id,
            expected_attempt=expected_attempt,
            code="ruleset_error",
            message=(
                "Не удалось загрузить набор правил: "
                f"{_describe_exception(exc, source, storage)}"
            ),
            stage="rules",
            parse_mode=active_parse_mode,
            ruleset_id=row.ruleset_id,
            final_dir=final_dir,
            staging_dir=None,
            started_monotonic=started_monotonic,
        )

    try:
        results_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            os.chmod(results_root, 0o700)
        except OSError as exc:
            logger.warning("Не удалось ограничить права %s: %s", results_root, exc)
        staging_dir = results_root / f".tmp-{uuid4().hex}"
        staging_dir.mkdir(parents=True, exist_ok=False)
    except OSError as exc:
        return _fail(
            session_factory,
            check_id,
            expected_attempt=expected_attempt,
            code="storage_error",
            message=(
                "Не удалось подготовить каталог результатов: "
                f"{sanitize_error_message(str(exc), source=source, storage_dir=storage)}"
            ),
            stage=None,
            parse_mode=active_parse_mode,
            ruleset_id=active_ruleset.ruleset_id,
            final_dir=final_dir,
            staging_dir=None,
            started_monotonic=started_monotonic,
            ruleset_version=active_ruleset.ruleset_version,
        )

    durations: dict[str, float] = {}

    _enter_stage(
        session_factory, check_id, "parse", expected_attempt, staging_dir
    )
    stage_started = time.monotonic()
    try:
        document = parse_document(
            source,
            pdf_path=reference_pdf if active_parse_mode == "docx_pdf" else None,
            mode=active_parse_mode,
        )
    except DocumentConversionError as exc:
        # Сбой LibreOffice — это не «битый файл», а повод пересохранить документ:
        # отдельный код и текст подсказывают пользователю следующий шаг.
        logger.warning("Не удалось сконвертировать %s: %s", source, exc)
        return _fail(
            session_factory,
            check_id,
            expected_attempt=expected_attempt,
            code="conversion_error",
            message=_CONVERSION_ERROR_MESSAGE,
            stage="parse",
            parse_mode=active_parse_mode,
            ruleset_id=active_ruleset.ruleset_id,
            final_dir=final_dir,
            staging_dir=staging_dir,
            started_monotonic=started_monotonic,
            ruleset_version=active_ruleset.ruleset_version,
        )
    except Exception as exc:
        # Технические подробности остаются в логе, пользователь получает
        # человеческий текст из каталога ошибок.
        spec = classify_exception(exc, source_suffix=suffix)
        detail = _describe_exception(exc, source, storage)
        logger.warning(
            "Проверка %s: разбор %s не удался (%s): %s",
            check_id,
            source.name,
            spec.code,
            detail,
            extra={"check_id": check_id, "stage": "parse", "error_code": spec.code},
        )
        return _fail(
            session_factory,
            check_id,
            expected_attempt=expected_attempt,
            code=spec.code,
            message=spec.message,
            stage="parse",
            parse_mode=active_parse_mode,
            ruleset_id=active_ruleset.ruleset_id,
            final_dir=final_dir,
            staging_dir=staging_dir,
            started_monotonic=started_monotonic,
            ruleset_version=active_ruleset.ruleset_version,
        )
    durations["parse"] = time.monotonic() - stage_started

    _enter_stage(
        session_factory, check_id, "rules", expected_attempt, staging_dir
    )
    stage_started = time.monotonic()
    try:
        rule_report: RuleCheckReport = RuleEngine(active_ruleset).check(document)
    except Exception as exc:
        return _fail(
            session_factory,
            check_id,
            expected_attempt=expected_attempt,
            code="ruleset_error",
            message=f"Ошибка движка правил: {_describe_exception(exc, source, storage)}",
            stage="rules",
            parse_mode=active_parse_mode,
            ruleset_id=active_ruleset.ruleset_id,
            final_dir=final_dir,
            staging_dir=staging_dir,
            started_monotonic=started_monotonic,
            ruleset_version=active_ruleset.ruleset_version,
        )
    durations["rules"] = time.monotonic() - stage_started

    _enter_stage(
        session_factory, check_id, "report", expected_attempt, staging_dir
    )
    stage_started = time.monotonic()
    try:
        report: ViolationReport = build_violation_report(document, rule_report)
    except Exception as exc:
        return _fail(
            session_factory,
            check_id,
            expected_attempt=expected_attempt,
            code="report_error",
            message=f"Не удалось собрать отчёт: {_describe_exception(exc, source, storage)}",
            stage="report",
            parse_mode=active_parse_mode,
            ruleset_id=active_ruleset.ruleset_id,
            final_dir=final_dir,
            staging_dir=staging_dir,
            started_monotonic=started_monotonic,
            ruleset_version=active_ruleset.ruleset_version,
        )
    durations["report"] = time.monotonic() - stage_started

    # Парсер называет документ по файлу в хранилище (thesis.docx или thesis.pdf),
    # а в отчёте должно стоять исходное имя загруженной работы. Переопределяем
    # его до записи артефактов: имя попадёт в JSON, оба Markdown и заголовок.
    report = report.model_copy(
        update={"document_name": document_stem(row.thesis_filename)}
    )

    _enter_stage(
        session_factory, check_id, "annotation", expected_attempt, staging_dir
    )
    stage_started = time.monotonic()
    annotated_name = f"annotated{suffix}"
    annotation_source = source
    if suffix in {".doc", ".odt", ".rtf"}:
        # Аннотатор умеет писать только .docx/.pdf: для legacy-формата берём
        # результат конвертации, иначе writer не откроет исходник как zip.
        converted = source.with_suffix(".docx")
        if converted.is_file():
            annotation_source = converted
            annotated_name = "annotated.docx"
    try:
        annotation = annotate_document(
            str(annotation_source),
            str(staging_dir / annotated_name),
            parsed=document,
            violations=tuple(rule_report.violations),
            ruleset=active_ruleset,
            parse_mode=active_parse_mode,
        )
    except Exception as exc:
        return _fail(
            session_factory,
            check_id,
            expected_attempt=expected_attempt,
            code="annotation_error",
            message=f"Не удалось аннотировать документ: {_describe_exception(exc, source, storage)}",
            stage="annotation",
            parse_mode=active_parse_mode,
            ruleset_id=active_ruleset.ruleset_id,
            final_dir=final_dir,
            staging_dir=staging_dir,
            started_monotonic=started_monotonic,
            ruleset_version=active_ruleset.ruleset_version,
        )
    durations["annotation"] = time.monotonic() - stage_started

    total = len(rule_report.violations)
    error_count = sum(1 for item in rule_report.violations if item.kind == "error")
    warning_count = sum(1 for item in rule_report.violations if item.kind == "warning")
    advice_count = sum(1 for item in rule_report.violations if item.kind == "advice")
    unchecked_count = report.coverage.unchecked
    if annotation.losses:
        logger.warning(
            "Проверка %s: аннотация потеряла %s находок", check_id, annotation.losses
        )

    finished_at = _utcnow()
    user_report_name = user_report_filename(row.thesis_filename)
    report_markdown_name: Optional[str] = None
    user_report_pdf_name = user_report_pdf_filename(row.thesis_filename)
    report_pdf_name: Optional[str] = None
    try:
        report_payload = json.loads(report.model_dump_json(indent=2))
        report_payload.update(
            {
                "ruleset_id": active_ruleset.ruleset_id,
                "ruleset_version": active_ruleset.ruleset_version,
                "ruleset_mode": selection.mode,
                "ruleset_selector": selection.selector,
                "guideline_id": selection.guideline_id,
                "guideline_text_hash": selection.guideline_text_hash,
            }
        )
        (staging_dir / "report.json").write_text(
            json.dumps(report_payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        (staging_dir / "report.md").write_text(report.to_markdown(), encoding="utf-8")
        try:
            (staging_dir / user_report_name).write_text(
                render_user_markdown(report), encoding="utf-8"
            )
        except Exception:
            # Пользовательский отчёт — дополнение к JSON: его сбой не должен
            # делать проверку неуспешной, иначе пользователь потеряет и находки.
            # Недописанный файл убираем, чтобы не отдать его через API.
            try:
                (staging_dir / user_report_name).unlink(missing_ok=True)
            except OSError:
                pass
            logger.warning(
                "Проверка %s: не удалось сформировать пользовательский "
                "Markdown-отчёт, остаётся JSON",
                check_id,
                exc_info=True,
            )
        else:
            report_markdown_name = user_report_name
        try:
            (staging_dir / user_report_pdf_name).write_bytes(
                render_report_pdf(
                    report,
                    document_filename=row.thesis_filename,
                    guidelines_filename=row.guidelines_filename,
                    profile=active_ruleset.ruleset_id,
                    ruleset_id=active_ruleset.ruleset_id,
                    ruleset_version=active_ruleset.ruleset_version,
                )
            )
        except Exception:
            # PDF, как и пользовательский Markdown, дополняет обязательный
            # JSON: сбой рендера или шрифта не должен терять находки проверки.
            try:
                (staging_dir / user_report_pdf_name).unlink(missing_ok=True)
            except OSError:
                pass
            logger.warning(
                "Проверка %s: не удалось сформировать пользовательский "
                "PDF-отчёт, остаётся JSON",
                check_id,
                exc_info=True,
            )
        else:
            report_pdf_name = user_report_pdf_name
        (staging_dir / "run.log").write_text(
            _run_log(
                check_id=check_id,
                source=source,
                parse_mode=active_parse_mode,
                ruleset=active_ruleset,
                started_at=started_at,
                finished_at=finished_at,
                durations=durations,
                total=total,
                error_count=error_count,
                warning_count=warning_count,
                advice_count=advice_count,
                unchecked_count=unchecked_count,
                annotation=annotation,
                report_markdown_name=report_markdown_name,
                report_pdf_name=report_pdf_name,
            ),
            encoding="utf-8",
        )
    except OSError as exc:
        return _fail(
            session_factory,
            check_id,
            expected_attempt=expected_attempt,
            code="storage_error",
            message=(
                "Не удалось записать артефакты: "
                f"{sanitize_error_message(str(exc), source=source, storage_dir=storage)}"
            ),
            stage="annotation",
            parse_mode=active_parse_mode,
            ruleset_id=active_ruleset.ruleset_id,
            final_dir=final_dir,
            staging_dir=staging_dir,
            started_monotonic=started_monotonic,
            ruleset_version=active_ruleset.ruleset_version,
        )

    report_path = _artifact_path(final_dir / "report.json", storage)
    annotated_path = _artifact_path(final_dir / annotated_name, storage)
    finding_rows = _finding_rows(check_id, rule_report.violations, document)
    duration = time.monotonic() - started_monotonic

    publication_error: Optional[OSError] = None
    publication_message: Optional[str] = None
    try:
        with session_factory.begin() as session:
            check = session.scalar(
                select(UploadedCheck)
                .where(UploadedCheck.id == check_id)
                .with_for_update()
            )
            if check is None:
                raise CheckPipelineError(f"проверка {check_id} исчезла из очереди")
            if expected_attempt is not None and (
                check.status != statuses.STATUS_PROCESSING
                or (check.attempts or 0) != expected_attempt
            ):
                raise _ownership_error(
                    check_id,
                    expected_attempt,
                    status=check.status,
                    attempts=check.attempts or 0,
                )

            # Публикация артефактов и терминальный статус выполняются под
            # блокировкой строки: повторная попытка и повторный запуск не могут
            # вклиниться между проверкой владения и переносом каталога.
            try:
                if final_dir.exists():
                    shutil.rmtree(final_dir)
                staging_dir.replace(final_dir)
                _secure_results(final_dir)
            except OSError as exc:
                publication_error = exc
                publication_message = (
                    "Не удалось заменить каталог результатов: "
                    f"{sanitize_error_message(str(exc), source=source, storage_dir=storage)}"
                )
                _remove_results(final_dir=final_dir, staging_dir=staging_dir)
                session.execute(delete(Finding).where(Finding.check_id == check_id))
                check.status = "failed"
                check.finished_at = finished_at
                check.stage = "annotation"
                check.error_code = "storage_error"
                check.error_message = publication_message
                check.total_findings = 0
                check.error_count = 0
                check.warning_count = 0
                check.advice_count = 0
                check.unchecked_count = 0
                check.report_path = None
                check.annotated_path = None
                check.parse_mode = active_parse_mode
                check.ruleset_id = active_ruleset.ruleset_id
            else:
                session.execute(delete(Finding).where(Finding.check_id == check_id))
                if finding_rows:
                    session.add_all(finding_rows)
                check.status = "completed"
                check.finished_at = finished_at
                check.stage = None
                check.error_code = None
                check.error_message = None
                check.parse_mode = active_parse_mode
                check.ruleset_id = active_ruleset.ruleset_id
                check.report_path = report_path
                check.annotated_path = annotated_path
                check.total_findings = total
                check.error_count = error_count
                check.warning_count = warning_count
                check.advice_count = advice_count
                check.unchecked_count = unchecked_count
    except OwnershipLostError:
        _remove_results(staging_dir=staging_dir)
        raise
    except Exception:
        _remove_results(final_dir=final_dir, staging_dir=staging_dir)
        raise

    if publication_error is not None:
        logger.warning(
            "Проверка %s завершилась ошибкой storage_error: %s",
            check_id,
            publication_error,
        )
        return CheckResult(
            check_id=check_id,
            status="failed",
            parse_mode=active_parse_mode,
            ruleset_id=active_ruleset.ruleset_id,
            ruleset_version=active_ruleset.ruleset_version,
            error_code="storage_error",
            error_message=(
                publication_message
                or "Не удалось заменить каталог результатов."
            ),
            duration_seconds=duration,
        )

    logger.info(
        "Проверка %s завершена: %s находок (%s/%s/%s), аннотация %s/%s, потерь %s",
        check_id,
        total,
        error_count,
        warning_count,
        advice_count,
        annotation.findings_anchored,
        annotation.findings_total,
        annotation.losses,
        extra={
            "check_id": check_id,
            "stage": "annotation",
            "duration": round(duration, 3),
            "status": statuses.STATUS_COMPLETED,
            "total_findings": total,
        },
    )
    return CheckResult(
        check_id=check_id,
        status="completed",
        parse_mode=active_parse_mode,
        ruleset_id=active_ruleset.ruleset_id,
        ruleset_version=active_ruleset.ruleset_version,
        total_findings=total,
        error_count=error_count,
        warning_count=warning_count,
        advice_count=advice_count,
        unchecked_count=unchecked_count,
        findings_saved=len(finding_rows),
        report_path=report_path,
        annotated_path=annotated_path,
        duration_seconds=duration,
    )
