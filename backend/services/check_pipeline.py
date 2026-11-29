"""Единый пайплайн проверки: разбор → правила → отчёт → аннотация → артефакты.

Сервис вызывают воркер очереди и CLI. Он читает строку ``upload_check``, сам
выбирает режим разбора по суффиксу (``.docx`` → ``docx_only``, ``.pdf`` →
``pdf_only``; методичка в проверке не участвует), прогоняет движок правил,
собирает отчёт и аннотированный документ, складывает артефакты в
``<storage>/results/<check_id>/`` и одной транзакцией фиксирует ``completed``,
счётчики и строки ``finding``.

Идемпотентность: повторный запуск той же проверки удаляет прежние строки
находок и заменяет каталог результатов целиком, поэтому дублей не остаётся.
Артефакты сначала пишутся во временный каталог рядом с итоговым и
переименовываются только после успешной аннотации; при любой ошибке временный
каталог и старые результаты удаляются, а проверка получает ``failed`` с
классифицированным ``error_code``.
"""
from __future__ import annotations

import logging
import shutil
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Optional, Sequence
from uuid import uuid4

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.models import Finding, UploadedCheck
from parser.core.schema import ParsedDocument
from rule_engine import RuleEngine
from rule_engine.findings import RuleCheckReport
from rule_engine.rules import RuleSet
from services.annotation import annotate_document
from services.document_parsing import parse_document
from services.rulesets import RulesetSpec, resolve_ruleset_for_check
from violation_reports import ViolationReport, build_violation_report

__all__ = [
    "CheckPipelineError",
    "CheckResult",
    "PIPELINE_STAGES",
    "run_check",
]

logger = logging.getLogger(__name__)

#: Имена стадий, которые пайплайн выставляет в ``upload_check.stage``.
PIPELINE_STAGES = ("parse", "rules", "report", "annotation")

_SESSION_FACTORY = Callable[[], Session]

#: Суффикс → режим разбора. Другие форматы в проверку не принимаются.
_PARSE_MODE_BY_SUFFIX = {".docx": "docx_only", ".pdf": "pdf_only"}

#: Категориальная уверенность движка → число в ``finding.confidence``.
_CONFIDENCE_SCORES = {
    "high": Decimal("1.0"),
    "medium": Decimal("0.5"),
    "low": Decimal("0.25"),
}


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
    ruleset_id: Optional[str]


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _remove_results(
    final_dir: Optional[Path],
    staging_dir: Optional[Path] = None,
) -> None:
    """Убирает недописанные артефакты и старые результаты проверки."""
    if staging_dir is not None:
        shutil.rmtree(staging_dir, ignore_errors=True)
    if final_dir is not None:
        shutil.rmtree(final_dir, ignore_errors=True)


def _describe_exception(exc: BaseException, source: Path) -> str:
    """Короткое сообщение об ошибке без абсолютного пути к файлу."""
    text = str(exc).strip() or exc.__class__.__name__
    text = text.replace(str(source), source.name)
    return " ".join(text.split())[:2000] or exc.__class__.__name__


def _load_check(session_factory: _SESSION_FACTORY, check_id: str) -> Optional[_CheckRow]:
    with session_factory() as session:
        check = session.scalar(select(UploadedCheck).where(UploadedCheck.id == check_id))
        if check is None:
            return None
        return _CheckRow(thesis_path=check.thesis_path, ruleset_id=check.ruleset_id)


def _thesis_source(raw_path: str, storage_dir: Path) -> Path:
    """Путь к файлу проверки; относительный путь трактуется от storage_dir."""
    source = Path(raw_path)
    if not source.is_absolute():
        source = storage_dir / source
    return source


def _resolve_ruleset(
    row: _CheckRow,
    ruleset: Optional[RulesetSpec],
) -> RuleSet:
    return resolve_ruleset_for_check(ruleset, row.ruleset_id)


def _set_stage(session_factory: _SESSION_FACTORY, check_id: str, stage: str) -> None:
    with session_factory.begin() as session:
        check = session.get(UploadedCheck, check_id)
        if check is None:
            raise CheckPipelineError(f"проверка {check_id} исчезла из очереди")
        check.stage = stage


def _enter_stage(session_factory: _SESSION_FACTORY, check_id: str, stage: str) -> None:
    try:
        _set_stage(session_factory, check_id, stage)
    except CheckPipelineError:
        raise
    except Exception as exc:  # pragma: no cover - защита от сбоя БД
        raise CheckPipelineError(f"не удалось обновить стадию проверки: {exc}") from exc


def _mark_failed(
    session_factory: _SESSION_FACTORY,
    check_id: str,
    *,
    code: str,
    message: str,
    stage: Optional[str],
    parse_mode: Optional[str],
    ruleset_id: Optional[str],
) -> None:
    """Фиксирует failed и вычищает прежние находки/артефакты одной транзакцией."""
    with session_factory.begin() as session:
        check = session.scalar(
            select(UploadedCheck).where(UploadedCheck.id == check_id).with_for_update()
        )
        if check is None:
            return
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


def _fail(
    session_factory: _SESSION_FACTORY,
    check_id: str,
    *,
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
    _remove_results(final_dir, staging_dir)
    _mark_failed(
        session_factory,
        check_id,
        code=code,
        message=message,
        stage=stage,
        parse_mode=parse_mode,
        ruleset_id=ruleset_id,
    )
    duration = time.monotonic() - started_monotonic
    logger.warning("Проверка %s завершилась ошибкой %s: %s", check_id, code, message)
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
) -> str:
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
        "artifacts: report.json, report.md, annotated" + source.suffix.lower(),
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
) -> CheckResult:
    """Выполняет проверку ``check_id`` и фиксирует результат в БД.

    :param check_id: идентификатор строки ``upload_check``.
    :param session_factory: фабрика сессий SQLAlchemy (``sessionmaker``).
    :param storage_dir: корень хранилища; результаты попадут в
        ``<storage_dir>/results/<check_id>/``.
    :param ruleset: явный набор правил; важнее ``upload_check.ruleset_id``.
        Без обоих используется базовый набор.
    :return: ``CheckResult`` со статусом, счётчиками и путями к артефактам.
    :raises CheckPipelineError: проверки нет в очереди или сломана БД.
    """
    started_at = _utcnow()
    started_monotonic = time.monotonic()
    storage = Path(storage_dir).expanduser().resolve()

    row = _load_check(session_factory, check_id)
    if row is None:
        raise CheckPipelineError(f"проверка {check_id} не найдена в upload_check")
    source = _thesis_source(row.thesis_path, storage)

    suffix = source.suffix.lower()
    derived_mode = _PARSE_MODE_BY_SUFFIX.get(suffix)
    final_dir = storage / "results" / check_id
    active_parse_mode = derived_mode

    if derived_mode is None:
        message = (
            f"Неподдерживаемый формат файла {source.name!r}; "
            "проверяются только документы .docx и .pdf."
        )
        return _fail(
            session_factory,
            check_id,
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
    if not source.is_file():
        return _fail(
            session_factory,
            check_id,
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
            code="parse_error",
            message=f"Файл проверки пуст: {source.name}.",
            stage="parse",
            parse_mode=active_parse_mode,
            ruleset_id=row.ruleset_id,
            final_dir=final_dir,
            staging_dir=None,
            started_monotonic=started_monotonic,
        )

    try:
        active_ruleset = _resolve_ruleset(row, ruleset)
    except Exception as exc:
        return _fail(
            session_factory,
            check_id,
            code="ruleset_error",
            message=f"Не удалось загрузить набор правил: {_describe_exception(exc, source)}",
            stage="rules",
            parse_mode=active_parse_mode,
            ruleset_id=row.ruleset_id,
            final_dir=final_dir,
            staging_dir=None,
            started_monotonic=started_monotonic,
        )

    results_root = final_dir.parent
    try:
        results_root.mkdir(parents=True, exist_ok=True)
        staging_dir = results_root / f".{check_id}.staging-{uuid4().hex[:8]}"
        staging_dir.mkdir(parents=True, exist_ok=False)
    except OSError as exc:
        return _fail(
            session_factory,
            check_id,
            code="storage_error",
            message=f"Не удалось подготовить каталог результатов: {exc}",
            stage=None,
            parse_mode=active_parse_mode,
            ruleset_id=active_ruleset.ruleset_id,
            final_dir=final_dir,
            staging_dir=None,
            started_monotonic=started_monotonic,
            ruleset_version=active_ruleset.ruleset_version,
        )

    durations: dict[str, float] = {}

    _enter_stage(session_factory, check_id, "parse")
    stage_started = time.monotonic()
    try:
        document = parse_document(source, mode=active_parse_mode)
    except Exception as exc:
        return _fail(
            session_factory,
            check_id,
            code="parse_error",
            message=f"Не удалось разобрать документ: {_describe_exception(exc, source)}",
            stage="parse",
            parse_mode=active_parse_mode,
            ruleset_id=active_ruleset.ruleset_id,
            final_dir=final_dir,
            staging_dir=staging_dir,
            started_monotonic=started_monotonic,
            ruleset_version=active_ruleset.ruleset_version,
        )
    durations["parse"] = time.monotonic() - stage_started

    _enter_stage(session_factory, check_id, "rules")
    stage_started = time.monotonic()
    try:
        rule_report: RuleCheckReport = RuleEngine(active_ruleset).check(document)
    except Exception as exc:
        return _fail(
            session_factory,
            check_id,
            code="ruleset_error",
            message=f"Ошибка движка правил: {_describe_exception(exc, source)}",
            stage="rules",
            parse_mode=active_parse_mode,
            ruleset_id=active_ruleset.ruleset_id,
            final_dir=final_dir,
            staging_dir=staging_dir,
            started_monotonic=started_monotonic,
            ruleset_version=active_ruleset.ruleset_version,
        )
    durations["rules"] = time.monotonic() - stage_started

    _enter_stage(session_factory, check_id, "report")
    stage_started = time.monotonic()
    try:
        report: ViolationReport = build_violation_report(document, rule_report)
    except Exception as exc:
        return _fail(
            session_factory,
            check_id,
            code="report_error",
            message=f"Не удалось собрать отчёт: {_describe_exception(exc, source)}",
            stage="report",
            parse_mode=active_parse_mode,
            ruleset_id=active_ruleset.ruleset_id,
            final_dir=final_dir,
            staging_dir=staging_dir,
            started_monotonic=started_monotonic,
            ruleset_version=active_ruleset.ruleset_version,
        )
    durations["report"] = time.monotonic() - stage_started

    _enter_stage(session_factory, check_id, "annotation")
    stage_started = time.monotonic()
    annotated_name = f"annotated{suffix}"
    try:
        annotation = annotate_document(
            str(source),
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
            code="annotation_error",
            message=f"Не удалось аннотировать документ: {_describe_exception(exc, source)}",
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
    try:
        (staging_dir / "report.json").write_text(
            report.model_dump_json(indent=2), encoding="utf-8"
        )
        (staging_dir / "report.md").write_text(report.to_markdown(), encoding="utf-8")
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
            ),
            encoding="utf-8",
        )
    except OSError as exc:
        return _fail(
            session_factory,
            check_id,
            code="storage_error",
            message=f"Не удалось записать артефакты: {exc}",
            stage="annotation",
            parse_mode=active_parse_mode,
            ruleset_id=active_ruleset.ruleset_id,
            final_dir=final_dir,
            staging_dir=staging_dir,
            started_monotonic=started_monotonic,
            ruleset_version=active_ruleset.ruleset_version,
        )

    try:
        if final_dir.exists():
            shutil.rmtree(final_dir)
        staging_dir.replace(final_dir)
    except OSError as exc:
        return _fail(
            session_factory,
            check_id,
            code="storage_error",
            message=f"Не удалось заменить каталог результатов: {exc}",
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

    try:
        with session_factory.begin() as session:
            check = session.scalar(
                select(UploadedCheck)
                .where(UploadedCheck.id == check_id)
                .with_for_update()
            )
            if check is None:
                raise CheckPipelineError(f"проверка {check_id} исчезла из очереди")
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
    except Exception:
        _remove_results(final_dir)
        raise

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
