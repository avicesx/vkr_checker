"""PDF-отчёт: содержимое рендера, скачивание через API и артефакт пайплайна."""

from __future__ import annotations

import io
import json
import os
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote
from uuid import uuid4

import pymupdf
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

from api.main import create_app
from app.artifact_names import user_report_pdf_filename
from app.models import UploadedCheck
from services.check_pipeline import run_check
from violation_reports import (
    ReportCategory,
    ReportSeverity,
    Violation,
    ViolationGroup,
    ViolationLocation,
    ViolationReport,
    render_report_pdf,
)
from violation_reports.report import (
    ReportCoverage,
    UncheckedRule,
    ViolationSummary,
)

PDF_MEDIA_TYPE = "application/pdf"


def _report() -> ViolationReport:
    """Отчёт со всеми видами находок, включая группу вне текста и unchecked."""
    error = Violation(
        id="blk_00042",
        rule_id="tbl_font_cells",
        code="font",
        count=2,
        occurrences=3,
        found={"wrong_quotes": 2},
        category=ReportCategory.FORMATTING,
        severity=ReportSeverity.HIGH,
        kind="error",
        location=ViolationLocation(
            block_id="blk_00042",
            page_start=3,
            page_end=7,
            text_excerpt="Фрагмент с неверным шрифтом",
        ),
        locations=[
            ViolationLocation(
                block_id="blk_00043",
                page_start=9,
                text_excerpt="Ещё один фрагмент",
            )
        ],
        description="Шрифт в таблице не Times New Roman",
        recommendation="Исправьте шрифт в таблице",
        source="rule_engine",
        quote="Times New Roman 14 pt — цитата из методички",
        expected_text="Times New Roman, 14 pt",
        found_text="Calibri, 12 pt",
    )
    advice = Violation(
        id="blk_00077",
        category=ReportCategory.FORMATTING,
        severity=ReportSeverity.LOW,
        kind="advice",
        location=ViolationLocation(
            block_id="blk_00077", page_start=5, text_excerpt="Абзац для совета"
        ),
        description="Предложение стоит переформулировать",
        recommendation="Сократите предложение",
        source="parser",
    )
    warning = Violation(
        id="doc_00001",
        rule_id="bibliography_gost",
        code="bibliography",
        category=ReportCategory.BIBLIOGRAPHY,
        severity=ReportSeverity.MEDIUM,
        kind="warning",
        location=ViolationLocation(),
        description="Список литературы оформлен не по ГОСТ",
        recommendation="Оформите список по ГОСТ",
        source="rule_engine",
        expected_text="ГОСТ для списка литературы",
        found_text="Неверное оформление списка",
    )
    unchecked = UncheckedRule(
        rule_id="manual_bibliography",
        code="bibliography",
        reason_kind="format_limit",
        reason="Проверьте вручную оформление ссылок в источниках",
    )
    return ViolationReport(
        document_name="Проверка ВКР Иванова",
        generated_at=datetime(2026, 12, 23, 15, 45, tzinfo=timezone.utc),
        summary=ViolationSummary(
            total_violations=4, critical=0, high=2, medium=1, low=1
        ),
        coverage=ReportCoverage(
            rules_assessed=58,
            passed=50,
            errors=2,
            warnings=1,
            advice=1,
            unchecked=1,
            rule_findings=3,
            parser_findings=1,
            unchecked_rules=[unchecked],
        ),
        groups=[
            ViolationGroup(
                category=ReportCategory.FORMATTING,
                title="Оформление текста",
                kind="error",
                violations=[error, advice],
            ),
            ViolationGroup(
                category=ReportCategory.BIBLIOGRAPHY,
                title="Библиография",
                kind="warning",
                violations=[warning],
            ),
        ],
        parse_mode="docx_only",
    )


def _pdf_text(content: bytes) -> str:
    with pymupdf.open(stream=content, filetype="pdf") as document:
        assert document.page_count >= 1
        return "\n".join(page.get_text() for page in document)


def _flat(text: str) -> str:
    return " ".join(text.split())


def test_render_pdf_contains_cyrillic_metadata_findings_and_counts() -> None:
    """Валидный PDF содержит кириллицу, метаданные, все разделы и счётчики."""
    report = _report()

    content = render_report_pdf(
        report,
        document_filename="Проверка ВКР Иванова.docx",
        guidelines_filename="Методичка УрГПУ.docx",
        profile="УрГПУ",
        ruleset_id="urgpu-vkr-profile",
        ruleset_version="2.7.0",
    )

    assert content.startswith(b"%PDF-")
    text = _pdf_text(content)
    flat = _flat(text)
    for fragment in (
        "Отчёт о результатах проверки",
        "Проверка ВКР Иванова.docx",
        "2026-12-23T15:45:00+00:00",
        "Методичка УрГПУ.docx",
        "УрГПУ",
        "urgpu-vkr-profile",
        "2.7.0",
        "Формулировка требования. Шрифт в таблице не Times New Roman",
        "Ожидаемо. Times New Roman, 14 pt",
        "Найдено. Calibri, 12 pt (кавычки: 2)",
        "Times New Roman 14 pt — цитата из методички",
        "Нарушений: 2; дефектных фрагментов: 3",
        "стр. 3–7, «Фрагмент с неверным шрифтом»",
        "стр. 9, «Ещё один фрагмент»",
        "Исправьте шрифт в таблице",
        "Нарушения",
        "Предупреждения",
        "Советы",
        "Замечания без указания места",
        "Список литературы оформлен не по ГОСТ",
        "Ожидаемо. ГОСТ для списка литературы",
        "Найдено. Неверное оформление списка",
        "Предложение стоит переформулировать",
        "Непроверенные пункты",
        "Проверьте вручную оформление ссылок в источниках",
        "Причина: ограничение формата",
    ):
        assert fragment in flat, fragment

    # Таблица сводки: подписи и значения идут в одном порядке.
    assert "Ошибки Предупреждения Советы Не проверено 2 1 1 1" in flat
    assert "Всего нарушений: 4." in flat
    assert "Замечаний движка правил: 3; замечаний парсера: 1." in flat

    # Внутренние идентификаторы блоков и правил не попадают к автору работы.
    for technical_id in ("blk_00042", "blk_00043", "blk_00077", "tbl_font_cells",
                         "bibliography_gost", "manual_bibliography"):
        assert technical_id not in text


def test_render_pdf_keeps_unlocated_only_findings_out_of_located_sections() -> None:
    """Находка без адреса не выдаётся за расположенную в тексте."""
    report = _report()
    report.groups = [
        group
        for group in report.groups
        if group.category is ReportCategory.BIBLIOGRAPHY
    ]

    text = _flat(_pdf_text(render_report_pdf(report)))

    before_unlocated, after_unlocated = text.split("Замечания без указания места", 1)
    assert "Список литературы оформлен не по ГОСТ" not in before_unlocated
    assert "Список литературы оформлен не по ГОСТ" in after_unlocated


def _docx_bytes(marker: str = "Проверяемый текст работы.") -> bytes:
    """Настоящий DOCX, пригодный для парсера, разметки и загрузки через API."""
    from docx import Document

    buffer = io.BytesIO()
    document = Document()
    for _ in range(4):
        document.add_paragraph(marker)
    document.save(buffer)
    return buffer.getvalue()


def _database_url() -> str:
    database_url = os.environ.get("TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("Для API-тестов задайте TEST_DATABASE_URL PostgreSQL")
    return database_url


def _client(tmp_path: Path) -> TestClient:
    return TestClient(
        create_app(
            tmp_path / "store",
            database_url=_database_url(),
            admin_token="test-admin-token",
            enqueuer=lambda check_id: None,
        )
    )


def _upload(
    client: TestClient,
    *,
    thesis_filename: str = "thesis.docx",
    guidelines_filename: str = "guide.docx",
) -> dict[str, Any]:
    response = client.post(
        "/api/v1/checks",
        files={
            "thesis": (
                thesis_filename,
                _docx_bytes(),
                "application/octet-stream",
            ),
            "guidelines": (
                guidelines_filename,
                _docx_bytes("Методические указания."),
                "application/octet-stream",
            ),
            "ruleset_id": (None, "base"),
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def _set_check_values(client: TestClient, check_id: str, **values: Any) -> None:
    store = client.app.state.check_store
    with store.session_factory.begin() as session:
        session.execute(
            update(UploadedCheck)
            .where(UploadedCheck.id == check_id)
            .values(**values)
        )


def _complete_check(
    client: TestClient,
    check_id: str,
    *,
    thesis_filename: str = "thesis.docx",
    pdf: bytes | None,
) -> Path | None:
    store = client.app.state.check_store
    result_dir = store.storage_dir / "results" / check_id
    result_dir.mkdir(parents=True, exist_ok=True)
    report_path = result_dir / "report.json"
    report_path.write_text(
        json.dumps(
            {
                "schema_version": "2.2",
                "document_name": thesis_filename,
                "generated_at": "2026-12-23T15:45:00Z",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    annotated_path = result_dir / "annotated.docx"
    annotated_path.write_bytes(_docx_bytes("annotated"))
    pdf_path: Path | None = None
    if pdf is not None:
        pdf_path = result_dir / user_report_pdf_filename(thesis_filename)
        pdf_path.write_bytes(pdf)
    now = datetime.now(timezone.utc)
    _set_check_values(
        client,
        check_id,
        status="completed",
        stage=None,
        attempts=1,
        total_findings=4,
        error_count=2,
        warning_count=1,
        advice_count=1,
        unchecked_count=1,
        report_path=str(report_path),
        annotated_path=str(annotated_path),
        error_code=None,
        error_message=None,
        started_at=now,
        finished_at=now,
    )
    return pdf_path


def test_completed_check_downloads_pdf_with_headers(tmp_path: Path) -> None:
    content = render_report_pdf(_report())
    with _client(tmp_path) as client:
        created = _upload(client)
        pdf_path = _complete_check(client, created["id"], pdf=content)
        assert pdf_path is not None and pdf_path.is_file()

        response = client.get(f"/api/v1/checks/{created['id']}/report.pdf")

    assert response.status_code == 200
    assert response.headers["content-type"] == PDF_MEDIA_TYPE
    assert response.headers["content-disposition"] == (
        'attachment; filename="thesis_report.pdf"'
    )
    assert response.headers["cache-control"] == "no-store"
    assert response.content == content
    assert response.content.startswith(b"%PDF-")


def test_pdf_endpoint_encodes_cyrillic_download_name(tmp_path: Path) -> None:
    thesis_filename = "Проверка ВКР Иванова.docx"
    expected_filename = user_report_pdf_filename(thesis_filename)
    content = render_report_pdf(_report(), document_filename=thesis_filename)
    with _client(tmp_path) as client:
        created = _upload(client, thesis_filename=thesis_filename)
        _complete_check(
            client, created["id"], thesis_filename=thesis_filename, pdf=content
        )

        response = client.get(f"/api/v1/checks/{created['id']}/report.pdf")

    assert response.status_code == 200
    assert expected_filename == "Проверка ВКР Иванова_report.pdf"
    assert response.headers["content-disposition"] == (
        f"attachment; filename*=utf-8''{quote(expected_filename)}"
    )
    assert response.headers["content-type"] == PDF_MEDIA_TYPE


@pytest.mark.parametrize("check_status", ["queued", "processing", "failed"])
def test_pdf_endpoint_returns_conflict_before_completion(
    tmp_path: Path, check_status: str
) -> None:
    with _client(tmp_path) as client:
        created = _upload(client)
        if check_status != "queued":
            _set_check_values(
                client,
                created["id"],
                status=check_status,
                error_code="parse_error" if check_status == "failed" else None,
                error_message="Не удалось разобрать документ"
                if check_status == "failed"
                else None,
            )

        response = client.get(f"/api/v1/checks/{created['id']}/report.pdf")

    assert response.status_code == 409
    assert response.json() == {"detail": "Результат проверки ещё не готов"}


def test_pdf_endpoint_returns_conflict_when_completed_without_report(
    tmp_path: Path,
) -> None:
    with _client(tmp_path) as client:
        created = _upload(client)
        _complete_check(client, created["id"], pdf=None)

        response = client.get(f"/api/v1/checks/{created['id']}/report.pdf")

    assert response.status_code == 409
    assert response.json() == {"detail": "Результат проверки ещё не готов"}


def test_pdf_endpoint_returns_not_found_for_unknown_check(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        response = client.get(f"/api/v1/checks/{uuid4()}/report.pdf")

    assert response.status_code == 404
    assert response.json() == {"detail": "Проверка не найдена"}


def test_pipeline_writes_pdf_and_download_matches_json_counts(tmp_path: Path) -> None:
    """Пайплайн кладёт PDF рядом с JSON, а API отдаёт его с тем же именем."""
    thesis_filename = "Проверка ВКР Иванова.docx"
    guidelines_filename = "Методичка кафедры.docx"
    with _client(tmp_path) as client:
        created = _upload(
            client,
            thesis_filename=thesis_filename,
            guidelines_filename=guidelines_filename,
        )
        check_id = created["id"]
        store = client.app.state.check_store
        # Базовый набор выбран явно: тест проверяет PDF-этап, а не привязку
        # методички к зарегистрированному набору правил.
        result = run_check(
            check_id,
            store.session_factory,
            store.storage_dir,
            ruleset="base",
        )
        assert result.status == "completed", result.error_message

        result_dir = store.storage_dir / "results" / check_id
        pdf_path = result_dir / user_report_pdf_filename(thesis_filename)
        assert pdf_path.is_file()
        assert pdf_path.read_bytes().startswith(b"%PDF-")
        assert pdf_path.name in (result_dir / "run.log").read_text(encoding="utf-8")
        raw = json.loads((result_dir / "report.json").read_text(encoding="utf-8"))
        coverage = raw["coverage"]

        response = client.get(f"/api/v1/checks/{check_id}/report.pdf")

    assert response.status_code == 200
    assert response.headers["content-type"] == PDF_MEDIA_TYPE
    assert response.content == pdf_path.read_bytes()
    text = _flat(_pdf_text(response.content))
    assert thesis_filename in text
    assert guidelines_filename in text
    # В JSON ViolationReport нет id набора, но версия и профиль есть в PDF.
    assert f"Версия набора правил {result.ruleset_version}" in text
    assert result.ruleset_id in text
    assert (
        "Ошибки Предупреждения Советы Не проверено "
        f"{coverage['errors']} {coverage['warnings']} "
        f"{coverage['advice']} {coverage['unchecked']}"
    ) in text
    assert f"Всего нарушений: {raw['summary']['total_violations']}." in text
    assert (
        f"Замечаний движка правил: {coverage['rule_findings']}; "
        f"замечаний парсера: {coverage['parser_findings']}."
    ) in text


def test_pipeline_pdf_failure_is_non_fatal_and_hides_partial_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Сбой PDF оставляет completed-проверку с JSON, но без полуфайла."""
    import services.check_pipeline as check_pipeline

    def _broken_pdf(*args: Any, **kwargs: Any) -> bytes:
        raise RuntimeError("шрифт недоступен")

    monkeypatch.setattr(check_pipeline, "render_report_pdf", _broken_pdf)
    warnings: list[str] = []

    def _capture_warning(message: str, *args: Any, **kwargs: Any) -> None:
        warnings.append(message % args)

    monkeypatch.setattr(check_pipeline.logger, "warning", _capture_warning)
    with _client(tmp_path) as client:
        created = _upload(client)
        store = client.app.state.check_store
        result = run_check(
            created["id"],
            store.session_factory,
            store.storage_dir,
            ruleset="base",
        )

        result_dir = store.storage_dir / "results" / created["id"]
        assert result.status == "completed"
        assert not (result_dir / user_report_pdf_filename("thesis.docx")).exists()
        assert (result_dir / "report.json").is_file()
        assert user_report_pdf_filename("thesis.docx") not in (
            result_dir / "run.log"
        ).read_text(encoding="utf-8")
        response = client.get(f"/api/v1/checks/{created['id']}/report.pdf")

    assert any("PDF-отчёт" in message for message in warnings)
    assert response.status_code == 409
    assert response.json() == {"detail": "Результат проверки ещё не готов"}
