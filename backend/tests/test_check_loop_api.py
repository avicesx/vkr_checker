"""Контрактные тесты пользовательского Markdown-отчёта ``/checks/{id}/report.md``.

Отчёт готовится настоящим рендером :func:`render_user_markdown` из отчёта о
нарушениях, в котором намеренно оставлены технические идентификаторы правила и
блока. API отдаёт уже готовый файл, поэтому тесты проверяют и контракт ответа,
и то, что в тексте не остаётся ``p_``, ``rule_id`` и ``tbl_``. Каждая проверка
живёт в своей тестовой базе и отдельном каталоге хранилища.
"""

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

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

from api.main import create_app
from app.artifact_names import user_report_filename
from app.models import UploadedCheck
from services.check_pipeline import run_check
from violation_reports import (
    ReportCategory,
    ReportSeverity,
    Violation,
    ViolationGroup,
    ViolationLocation,
    ViolationReport,
    render_user_markdown,
)
from violation_reports.report import ReportCoverage, ViolationSummary

MARKDOWN_MEDIA_TYPE = "text/markdown; charset=utf-8"
DEFAULT_THESIS_FILENAME = "thesis.docx"


def _docx_bytes(marker: str = "") -> bytes:
    """создаёт минимальный пакет OOXML для загрузки и размеченного артефакта"""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", f"<document>{marker}</document>")
    return buffer.getvalue()


def _real_docx_bytes(text: str = "Проверяемый текст работы.") -> bytes:
    """создаёт настоящий DOCX: его разбирает парсер и размечает аннотатор"""
    from docx import Document

    buffer = io.BytesIO()
    document = Document()
    document.add_paragraph(text)
    document.save(buffer)
    return buffer.getvalue()


def _database_url() -> str:
    """возвращает URL тестовой PostgreSQL или пропускает тест без базы"""
    database_url = os.environ.get("TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("Для API-тестов задайте TEST_DATABASE_URL PostgreSQL")
    return database_url


def _client(tmp_path: Path) -> TestClient:
    """создаёт тестовый клиент с PostgreSQL и отдельным каталогом файлов"""
    return TestClient(
        create_app(
            tmp_path / "store",
            database_url=_database_url(),
            admin_token="test-admin-token",
            # Контрактные тесты API не требуют Redis: постановка в очередь
            # подменяется заглушкой, проверяется ответ и строка в PostgreSQL.
            enqueuer=lambda check_id: None,
        )
    )


def _upload(
    client: TestClient,
    thesis_filename: str = DEFAULT_THESIS_FILENAME,
    content: bytes | None = None,
) -> dict[str, Any]:
    """загружает минимальную ВКР и возвращает созданную проверку"""
    response = client.post(
        "/api/v1/checks",
        files={
            "thesis": (
                thesis_filename,
                content if content is not None else _docx_bytes(),
                "application/octet-stream",
            ),
            "guidelines": ("guide.docx", _docx_bytes(), "application/octet-stream"),
            "ruleset_id": (None, "base"),
        },
    )
    assert response.status_code == 201
    return response.json()


def _set_check_values(client: TestClient, check_id: str, **values: Any) -> None:
    """обновляет запись проверки напрямую через сессию хранилища"""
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
    thesis_filename: str = DEFAULT_THESIS_FILENAME,
    markdown: str | None,
) -> Path | None:
    """создаёт артефакты и переводит проверку в completed через хранилище.

    ``markdown`` — готовый пользовательский отчёт; ``None`` имитирует его
    отсутствие (сбой рендера), чтобы проверить ответ 409.
    """
    store = client.app.state.check_store
    result_dir = store.storage_dir / "results" / check_id
    result_dir.mkdir(parents=True, exist_ok=True)
    report_path = result_dir / "report.json"
    report_path.write_text(
        json.dumps(
            {
                "schema_version": "2.1",
                "document_name": thesis_filename,
                "generated_at": "2026-12-01T00:00:00Z",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    annotated_path = result_dir / "annotated.docx"
    annotated_path.write_bytes(_docx_bytes("annotated"))

    markdown_path: Path | None = None
    if markdown is not None:
        markdown_path = result_dir / user_report_filename(thesis_filename)
        markdown_path.write_text(markdown, encoding="utf-8", newline="\n")

    finished_at = datetime.now(timezone.utc)
    _set_check_values(
        client,
        check_id,
        status="completed",
        stage=None,
        attempts=1,
        total_findings=1,
        error_count=1,
        warning_count=0,
        advice_count=0,
        unchecked_count=0,
        report_path=str(report_path),
        annotated_path=str(annotated_path),
        error_code=None,
        error_message=None,
        started_at=finished_at,
        finished_at=finished_at,
    )
    return markdown_path


def _user_markdown(document_name: str = DEFAULT_THESIS_FILENAME) -> str:
    """готовит настоящий пользовательский Markdown из отчёта с техническими id.

    Находка намеренно несёт ``rule_id`` и ``block_id`` вида ``p_…``/``tbl_…``:
    в тексте для пользователя они обязаны исчезнуть.
    """
    block_id = f"p_{42:05d}"
    violation = Violation(
        id=block_id,
        rule_id="tbl_font_cells",
        code="font",
        category=ReportCategory.FORMATTING,
        severity=ReportSeverity.HIGH,
        kind="error",
        location=ViolationLocation(
            block_id=block_id,
            page_start=3,
            text_excerpt="Фрагмент текста с неверным шрифтом",
        ),
        description="Шрифт в таблице не Times New Roman",
        recommendation="Times New Roman, 14 pt",
        source="rule_engine",
        expected_text="Times New Roman, 14 pt",
        found_text="Calibri, 12 pt",
    )
    report = ViolationReport(
        document_name=document_name,
        generated_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        summary=ViolationSummary(
            total_violations=1, critical=0, high=1, medium=0, low=0
        ),
        coverage=ReportCoverage(
            rules_assessed=58,
            passed=57,
            errors=1,
            rule_findings=1,
            parse_mode="docx_only",
        ),
        groups=[
            ViolationGroup(
                category=ReportCategory.FORMATTING,
                title="Оформление текста",
                kind="error",
                violations=[violation],
            )
        ],
        parse_mode="docx_only",
    )
    return render_user_markdown(report)


def test_completed_check_returns_user_markdown(tmp_path: Path) -> None:
    """после завершения отдаёт Markdown с charset, именем файла и без техн. id"""
    with _client(tmp_path) as client:
        created = _upload(client)
        markdown = _user_markdown()
        markdown_path = _complete_check(client, created["id"], markdown=markdown)
        store = client.app.state.check_store

        response = client.get(f"/api/v1/checks/{created['id']}/report.md")

        assert markdown_path is not None and markdown_path.is_file()
        assert response.status_code == 200
        assert response.headers["content-type"] == MARKDOWN_MEDIA_TYPE
        assert (
            response.headers["content-disposition"]
            == 'attachment; filename="thesis_report.md"'
        )
        assert response.headers["cache-control"] == "no-store"
        assert response.text == markdown
        assert response.text.startswith("# Проверка документа «")
        assert "Найдено 1 замечание" in response.text
        for technical_id in ("p_", "rule_id", "tbl_"):
            assert technical_id not in response.text
        # Наружу не уходят ни абсолютный путь, ни служебные имена артефактов.
        assert str(store.storage_dir) not in response.text
        assert str(store.storage_dir) not in response.headers["content-disposition"]
        assert "annotated" not in response.headers["content-disposition"]


@pytest.mark.parametrize("check_status", ["queued", "processing", "failed"])
def test_markdown_endpoint_returns_conflict_before_completion(
    tmp_path: Path,
    check_status: str,
) -> None:
    """не отдаёт Markdown, пока проверка не завершена успешно"""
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

        response = client.get(f"/api/v1/checks/{created['id']}/report.md")

    assert response.status_code == 409
    assert response.json() == {"detail": "Результат проверки ещё не готов"}


def test_completed_check_without_markdown_returns_conflict(tmp_path: Path) -> None:
    """если рендер не удался и файла нет, готовность отчёта не подтверждается"""
    with _client(tmp_path) as client:
        created = _upload(client)
        _complete_check(client, created["id"], markdown=None)

        response = client.get(f"/api/v1/checks/{created['id']}/report.md")

    assert response.status_code == 409
    assert response.json() == {"detail": "Результат проверки ещё не готов"}


def test_markdown_endpoint_returns_not_found_for_unknown_check(
    tmp_path: Path,
) -> None:
    """неизвестный идентификатор — 404, а не 409 и не 500"""
    with _client(tmp_path) as client:
        response = client.get(f"/api/v1/checks/{uuid4()}/report.md")

    assert response.status_code == 404
    assert response.json() == {"detail": "Проверка не найдена"}


def test_markdown_filename_is_rfc5987_encoded_for_cyrillic(tmp_path: Path) -> None:
    """кириллическое имя работы передаётся в filename* по RFC 5987"""
    thesis_filename = "Проверка ВКР.docx"
    expected_filename = user_report_filename(thesis_filename)
    assert expected_filename == "Проверка ВКР_report.md"
    with _client(tmp_path) as client:
        created = _upload(client, thesis_filename=thesis_filename)
        _complete_check(
            client,
            created["id"],
            thesis_filename=thesis_filename,
            markdown=_user_markdown(thesis_filename),
        )

        response = client.get(f"/api/v1/checks/{created['id']}/report.md")

    assert response.status_code == 200
    assert response.headers["content-disposition"] == (
        f"attachment; filename*=utf-8''{quote(expected_filename)}"
    )
    assert quote(expected_filename) in response.headers["content-disposition"]
    assert "filename*=utf-8''" in response.headers["content-disposition"]


def test_pipeline_header_uses_uploaded_filename_not_storage_name(
    tmp_path: Path,
) -> None:
    """run_check печатает исходное имя работы, а файл отдаётся с тем же stem."""
    thesis_filename = "Проверка ВКР Иванова.docx"
    with _client(tmp_path) as client:
        created = _upload(
            client,
            thesis_filename=thesis_filename,
            content=_real_docx_bytes(),
        )
        store = client.app.state.check_store
        result = run_check(
            created["id"], store.session_factory, store.storage_dir
        )
        assert result.status == "completed", result.error_message

        response = client.get(f"/api/v1/checks/{created['id']}/report.md")

    assert response.status_code == 200
    assert response.headers["content-type"] == MARKDOWN_MEDIA_TYPE
    first_line = response.text.splitlines()[0]
    assert first_line == "# Проверка документа «Проверка ВКР Иванова»"
    assert "thesis" not in first_line

    expected_filename = user_report_filename(thesis_filename)
    assert expected_filename == "Проверка ВКР Иванова_report.md"
    assert response.headers["content-disposition"] == (
        f"attachment; filename*=utf-8''{quote(expected_filename)}"
    )
    # Имя в заголовке и имя файла для скачивания — одна и та же основа.
    assert "Проверка ВКР Иванова" in first_line
    assert expected_filename.startswith("Проверка ВКР Иванова")
    # Путь хранилища и служебное имя файла наружу не попадают.
    assert str(store.storage_dir) not in response.text
    assert "thesis.docx" not in response.text
