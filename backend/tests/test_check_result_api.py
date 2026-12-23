"""Контрактные тесты статуса, отчёта и размеченного файла.

Проверки готовятся напрямую через хранилище приложения: загрузка ставит запись
в очередь, а завершённое состояние и артефакты создаются в тесте, чтобы не
запускать воркер. Каждый тест работает с уникальной проверкой в тестовой базе.
"""

from __future__ import annotations

import io
import json
import os
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

from api.main import DOCX_MEDIA_TYPE, create_app
from app.models import UploadedCheck

REPORT_MEDIA_TYPE = "application/json"
ANNOTATED_FILENAME = "thesis_annotated.docx"


def _docx_bytes(marker: str = "") -> bytes:
    """создаёт минимальный пакет OOXML для загрузки и артефакта"""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", f"<document>{marker}</document>")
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
            enqueuer=lambda _check_id: None,
            extraction_enqueuer=lambda _extraction_id: None,
        )
    )


def _upload(client: TestClient) -> dict[str, Any]:
    """загружает минимальную ВКР и возвращает созданную проверку"""
    response = client.post(
        "/api/v1/checks",
        files={
            "thesis": ("thesis.docx", _docx_bytes(), "application/octet-stream"),
            "guidelines": ("guide.docx", _docx_bytes(), "application/octet-stream"),
            "ruleset_id": (None, "base"),
        },
    )
    assert response.status_code == 201
    return response.json()


def _default_report() -> dict[str, Any]:
    """возвращает отчёт с теми же счётчиками, что записываются в статус"""
    return {
        "schema_version": "2.0",
        "document_name": "thesis.docx",
        "generated_at": "2026-11-30T00:00:00Z",
        "summary": {
            "total_violations": 3,
            "critical": 0,
            "high": 1,
            "medium": 1,
            "low": 1,
        },
        "coverage": {
            "rules_assessed": 58,
            "passed": 55,
            "errors": 1,
            "warnings": 1,
            "advice": 1,
            "unchecked": 2,
            "parse_mode": "docx_only",
        },
        "groups": [
            {
                "category": "formatting",
                "title": "Оформление текста",
                "kind": "error",
                "violations": [
                    {
                        "id": "1.1",
                        "category": "formatting",
                        "severity": "high",
                        "location": {"block_id": "paragraph-1"},
                        "description": "Неверный шрифт",
                        "recommendation": "Times New Roman, 14 pt",
                        "source": "rule_engine",
                    }
                ],
            }
        ],
    }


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
    report: dict[str, Any] | None = None,
    annotated_content: bytes | None = None,
) -> tuple[dict[str, Any], bytes]:
    """создаёт артефакты и переводит проверку в completed через хранилище"""
    store = client.app.state.check_store
    result_dir = store.storage_dir / "results" / check_id
    result_dir.mkdir(parents=True, exist_ok=True)
    report_payload = report if report is not None else _default_report()
    report_path = result_dir / "report.json"
    report_path.write_text(
        json.dumps(report_payload, ensure_ascii=False), encoding="utf-8"
    )
    annotated_payload = (
        annotated_content if annotated_content is not None else _docx_bytes("annotated")
    )
    annotated_path = result_dir / "annotated.docx"
    annotated_path.write_bytes(annotated_payload)
    finished_at = datetime.now(timezone.utc)
    _set_check_values(
        client,
        check_id,
        status="completed",
        stage=None,
        attempts=1,
        total_findings=3,
        error_count=1,
        warning_count=1,
        advice_count=1,
        unchecked_count=2,
        report_path=str(report_path),
        annotated_path=str(annotated_path),
        error_code=None,
        error_message=None,
        started_at=finished_at,
        finished_at=finished_at,
    )
    return report_payload, annotated_payload


@pytest.mark.parametrize("check_status", ["queued", "processing", "failed"])
def test_result_endpoints_return_conflict_until_completed(
    tmp_path: Path,
    check_status: str,
) -> None:
    """не отдаёт отчёт и файл, пока проверка не завершена"""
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

        status_response = client.get(f"/api/v1/checks/{created['id']}")
        report_response = client.get(f"/api/v1/checks/{created['id']}/report")
        annotated_response = client.get(f"/api/v1/checks/{created['id']}/annotated")

        assert status_response.status_code == 200
        assert status_response.json()["status"] == check_status
        assert status_response.json()["result_available"] is False
        assert status_response.json()["retryable"] is False

    assert report_response.status_code == 409
    assert report_response.json() == {"detail": "Результат проверки ещё не готов"}
    assert annotated_response.status_code == 409
    assert annotated_response.json() == {"detail": "Результат проверки ещё не готов"}


@pytest.mark.parametrize(
    ("error_code", "expected"),
    [("timeout", True), ("corrupted_docx", False)],
)
def test_failed_check_exposes_retryable_flag(
    tmp_path: Path,
    error_code: str,
    expected: bool,
) -> None:
    """retryable отличает временный сбой от ошибки в самом документе"""
    with _client(tmp_path) as client:
        created = _upload(client)
        _set_check_values(
            client,
            created["id"],
            status="failed",
            error_code=error_code,
            error_message="Проверка завершилась с ошибкой",
        )

        body = client.get(f"/api/v1/checks/{created['id']}").json()

    assert body["status"] == "failed"
    assert body["error_code"] == error_code
    assert body["retryable"] is expected


def test_processing_check_exposes_current_stage(tmp_path: Path) -> None:
    """у processing в статусе видна стадия, на которой работает воркер"""
    with _client(tmp_path) as client:
        created = _upload(client)
        _set_check_values(
            client,
            created["id"],
            status="processing",
            stage="rules",
            attempts=1,
        )

        response = client.get(f"/api/v1/checks/{created['id']}")

        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "processing"
        assert body["stage"] == "rules"
        assert body["result_available"] is False


def test_completed_check_returns_status_report_and_annotated_file(
    tmp_path: Path,
) -> None:
    """после завершения отдаёт счётчики, JSON-отчёт и размеченный DOCX"""
    with _client(tmp_path) as client:
        created = _upload(client)
        report_payload, annotated_payload = _complete_check(client, created["id"])
        store = client.app.state.check_store

        status_response = client.get(f"/api/v1/checks/{created['id']}")
        report_response = client.get(f"/api/v1/checks/{created['id']}/report")
        annotated_response = client.get(f"/api/v1/checks/{created['id']}/annotated")

        assert status_response.status_code == 200
        status_body = status_response.json()
        assert status_body["id"] == created["id"]
        assert status_body["created_at"] == created["created_at"]
        assert status_body["status"] == "completed"
        assert status_body["stage"] is None
        assert status_body["attempts"] == 1
        assert status_body["total_findings"] == 3
        assert status_body["error_count"] == 1
        assert status_body["warning_count"] == 1
        assert status_body["advice_count"] == 1
        assert status_body["unchecked_count"] == 2
        assert status_body["result_available"] is True
        assert status_body["error_code"] is None
        assert status_body["error_message"] is None
        assert status_body["queued_at"] is not None
        assert status_body["started_at"] is not None
        assert status_body["finished_at"] is not None
        for internal_key in (
            "report_path",
            "annotated_path",
            "thesis_path",
            "guidelines_path",
        ):
            assert internal_key not in status_body

        assert report_response.status_code == 200
        assert report_response.headers["content-type"].startswith(REPORT_MEDIA_TYPE)
        assert report_response.json() == report_payload

        assert annotated_response.status_code == 200
        assert annotated_response.content == annotated_payload
        assert annotated_response.headers["content-type"] == DOCX_MEDIA_TYPE
        assert (
            annotated_response.headers["content-disposition"]
            == f'attachment; filename="{ANNOTATED_FILENAME}"'
        )
        assert str(store.storage_dir) not in report_response.text
        assert "report_path" not in report_response.text
        assert "annotated_path" not in report_response.text


def test_report_does_not_expose_absolute_storage_paths(tmp_path: Path) -> None:
    """вычищает служебные поля и абсолютные пути хранилища из отчёта"""
    with _client(tmp_path) as client:
        created = _upload(client)
        store = client.app.state.check_store
        absolute_path = str(
            store.storage_dir / "files" / created["id"] / "thesis.docx"
        )
        report_payload = _default_report()
        report_payload["thesis_path"] = absolute_path
        report_payload["note"] = f"исходный файл: {absolute_path}"
        _complete_check(client, created["id"], report=report_payload)

        response = client.get(f"/api/v1/checks/{created['id']}/report")
        body_text = response.text
        body = response.json()

    assert response.status_code == 200
    assert "thesis_path" not in body
    assert body["note"] == "исходный файл: "
    assert str(store.storage_dir) not in body_text
    assert absolute_path not in body_text


def test_completed_check_with_missing_artifacts_is_not_available(
    tmp_path: Path,
) -> None:
    """не объявляет результат готовым, если файлы не созданы"""
    with _client(tmp_path) as client:
        created = _upload(client)
        _set_check_values(client, created["id"], status="completed")

        status_body = client.get(f"/api/v1/checks/{created['id']}").json()
        report_response = client.get(f"/api/v1/checks/{created['id']}/report")
        annotated_response = client.get(f"/api/v1/checks/{created['id']}/annotated")

    assert status_body["status"] == "completed"
    assert status_body["result_available"] is False
    assert report_response.status_code == 409
    assert annotated_response.status_code == 409


def test_result_endpoints_return_not_found_for_unknown_check(
    tmp_path: Path,
) -> None:
    """возвращает 404 на отчёт и файл для неизвестного идентификатора"""
    unknown_id = uuid4()

    with _client(tmp_path) as client:
        report_response = client.get(f"/api/v1/checks/{unknown_id}/report")
        annotated_response = client.get(f"/api/v1/checks/{unknown_id}/annotated")

    assert report_response.status_code == 404
    assert report_response.json() == {"detail": "Проверка не найдена"}
    assert annotated_response.status_code == 404
    assert annotated_response.json() == {"detail": "Проверка не найдена"}


def test_result_endpoints_do_not_serve_files_outside_storage(
    tmp_path: Path,
) -> None:
    """не отдаёт файлы, путь к которым из БД ведёт за пределы хранилища"""
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_report = outside_dir / "report.json"
    outside_report.write_text(json.dumps(_default_report()), encoding="utf-8")
    outside_annotated = outside_dir / "annotated.docx"
    outside_annotated.write_bytes(_docx_bytes("outside"))

    with _client(tmp_path) as client:
        created = _upload(client)
        _set_check_values(
            client,
            created["id"],
            status="completed",
            report_path=str(outside_report),
            annotated_path=str(outside_annotated),
        )

        status_body = client.get(f"/api/v1/checks/{created['id']}").json()
        report_response = client.get(f"/api/v1/checks/{created['id']}/report")
        annotated_response = client.get(f"/api/v1/checks/{created['id']}/annotated")

    assert status_body["result_available"] is False
    assert report_response.status_code == 409
    assert annotated_response.status_code == 409
    assert annotated_response.content != _docx_bytes("outside")
