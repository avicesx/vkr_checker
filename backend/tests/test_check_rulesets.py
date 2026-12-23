"""Интеграционные тесты привязки набора правил к загрузке и проверке (T4).

Проверяют сквозной контракт: API подбирает подтверждённый набор по хешу
текста методички и сохраняет его в ``upload_check.ruleset_id``; воркер
использует именно этот набор, перепроверяет статус в реестре и не откатывается
молча на base. Явный режим базовых правил остаётся доступен.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update

from app.jobs import reset_for_rerun
from app.models import Rule, RuleSet, UploadedCheck
from api.main import create_app
from services.check_pipeline import run_check
from services.guideline_registry import (
    guideline_text_hash,
    register_extracted_ruleset,
)
from services.rulesets import resolve_base_ruleset
from extraction.runner import parse_guidelines

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="Для интеграционных тестов рулсетов задайте TEST_DATABASE_URL PostgreSQL",
)


def _valid_docx(text: str) -> bytes:
    """Настоящий DOCX с одним абзацем: его текст извлекается парсером методичек."""
    from io import BytesIO

    from docx import Document

    document = Document()
    document.add_paragraph(text)
    buffer = BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _extraction_result(ruleset_name: str) -> dict[str, Any]:
    return {
        "extraction": {"model": "fake-extractor", "source_file": "guidelines.docx"},
        "ruleset": {
            "ruleset_id": ruleset_name,
            "ruleset_version": "0.1.0",
            "description": "Требования загруженной методички",
            "rules": [
                {
                    "rule_id": "ext-font",
                    "code": "font",
                    "params": {"family": "Times New Roman", "size_pt": 14},
                    "strictness": "warning",
                    "message": "Требование: основной текст Times New Roman 14 пт",
                    "quote": "1. Шрифт Times New Roman, 14 пт",
                },
                {
                    "rule_id": "ext-margin",
                    "code": "margin",
                    "params": {"left_mm": 30},
                    "message": "Требование: левое поле 30 мм",
                    "quote": "Поля: левое 30 мм",
                },
            ],
        },
    }


def _required_section_result(
    ruleset_name: str, *, label: str, title: str
) -> dict[str, Any]:
    """Извлечённый набор из одного формального правила о структуре работы."""
    return {
        "extraction": {"model": "fake-extractor", "source_file": "guidelines.docx"},
        "ruleset": {
            "ruleset_id": ruleset_name,
            "ruleset_version": "0.1.0",
            "description": f"Требование о разделе {title}",
            "rules": [
                {
                    "rule_id": f"ext-{label}",
                    "code": "required_sections",
                    "params": {
                        "sections": [
                            {"label": label, "titles": [title], "required": True}
                        ]
                    },
                    "strictness": "warning",
                    "message": f"Требование: в работе должен быть раздел {title}",
                    "quote": f"Работа должна содержать раздел {title}",
                }
            ],
        },
    }


def _thesis_with_introduction() -> bytes:
    """DOCX с заголовком «ВВЕДЕНИЕ» и текстом, но без заключения."""
    from io import BytesIO

    from docx import Document

    document = Document()
    document.add_heading("ВВЕДЕНИЕ", level=1)
    document.add_paragraph("Проверяемая работа с введением.")
    buffer = BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _set_status(
    session_factory,
    ruleset_id: int,
    *,
    ruleset_status: str = "approved",
    rules_status: str | None = None,
) -> None:
    with session_factory.begin() as session:
        session.execute(
            update(RuleSet)
            .where(RuleSet.id == ruleset_id)
            .values(status=ruleset_status)
        )
        session.execute(
            update(Rule)
            .where(Rule.ruleset_id == ruleset_id)
            .values(status=rules_status or ruleset_status)
        )


def _register_guideline(
    session_factory,
    tmp_path: Path,
    *,
    ready: bool,
    extraction_result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Регистрирует извлечённый набор для уникального текста методички."""
    text = f"Методичка {uuid4().hex}. Шрифт Times New Roman, 14 пт. Поле 30 мм."
    content = _valid_docx(text)
    path = tmp_path / f"guideline-{uuid4().hex}.docx"
    path.write_bytes(content)
    parsed_text = parse_guidelines(path)
    with session_factory.begin() as session:
        ruleset = register_extracted_ruleset(
            session,
            extraction_result or _extraction_result(f"api-guide-{uuid4().hex[:8]}"),
            guideline_text=parsed_text,
            guideline_title="Методичка для интеграционного теста",
            guideline_source="extraction",
            guideline_file_path=str(path),
        )
        ruleset_id = ruleset.id
    if ready:
        _set_status(session_factory, ruleset_id)
    return {
        "ruleset_id": ruleset_id,
        "selector": f"db-{ruleset_id}",
        "content": content,
        "path": path,
        "text": parsed_text,
        "hash": guideline_text_hash(parsed_text),
    }


@pytest.fixture()
def application(tmp_path: Path):
    app = create_app(
        tmp_path / "store",
        database_url=TEST_DATABASE_URL,
        admin_token="test-admin-token",
        enqueuer=lambda check_id: None,
        extraction_enqueuer=lambda extraction_id: None,
    )
    return app


@pytest.fixture()
def client(application):
    with TestClient(application) as test_client:
        yield test_client


def _upload(
    client: TestClient,
    guidelines_content: bytes,
    *,
    ruleset_id: str | None = None,
    ruleset_mode: str | None = None,
    thesis_content: bytes | None = None,
):
    data: dict[str, str] = {}
    if ruleset_id is not None:
        data["ruleset_id"] = ruleset_id
    if ruleset_mode is not None:
        data["ruleset_mode"] = ruleset_mode
    return client.post(
        "/api/v1/checks",
        files={
            "thesis": (
                "thesis.docx",
                thesis_content or _valid_docx("Проверяемая работа."),
                "application/octet-stream",
            ),
            "guidelines": (
                "guidelines.docx",
                guidelines_content,
                "application/octet-stream",
            ),
        },
        data=data,
    )


def _new_check(
    session_factory,
    storage_dir: Path,
    *,
    ruleset_id: str | None,
    guidelines_path: Path | None = None,
) -> tuple[str, Path]:
    check_id = str(uuid4())
    now = datetime.now(timezone.utc)
    with session_factory.begin() as session:
        session.add(
            UploadedCheck(
                id=check_id,
                status="queued",
                created_at=now,
                queued_at=now,
                thesis_filename="thesis.docx",
                thesis_path=str(storage_dir / "thesis.docx"),
                guidelines_filename="guidelines.docx",
                guidelines_path=str(guidelines_path or storage_dir / "guidelines.docx"),
                ruleset_id=ruleset_id,
            )
        )
    return check_id, storage_dir / "thesis.docx"


def test_upload_auto_binds_ready_ruleset_by_guideline_hash(
    client, application, tmp_path: Path
) -> None:
    ready = _register_guideline(
        application.state.session_factory, tmp_path, ready=True
    )

    response = _upload(client, ready["content"])

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["ruleset_id"] == ready["selector"]
    with application.state.session_factory() as session:
        row = session.get(UploadedCheck, body["id"])
        assert row is not None
        assert row.ruleset_id == ready["selector"]
        assert row.status == "queued"
        assert row.guidelines_path


def test_upload_with_pending_only_ruleset_fails_explicitly_and_keeps_no_row(
    client, application, tmp_path: Path
) -> None:
    pending = _register_guideline(
        application.state.session_factory, tmp_path, ready=False
    )
    session_factory = application.state.session_factory
    with session_factory() as session:
        before = session.scalar(select(func.count()).select_from(UploadedCheck))

    response = _upload(client, pending["content"])

    assert response.status_code == 422, response.text
    body = response.json()
    assert body["error_code"] == "ruleset_not_ready"
    assert body["detail"]
    assert body["retryable"] is False
    assert "base" not in body["detail"].casefold()
    with session_factory() as session:
        after = session.scalar(select(func.count()).select_from(UploadedCheck))
    assert after == before


def test_upload_with_unregistered_guideline_does_not_fall_back_to_base(
    client, application
) -> None:
    before_response = _upload(client, _valid_docx(f"Неизвестная методичка {uuid4().hex}"))
    assert before_response.status_code == 422
    assert before_response.json()["error_code"] == "ruleset_not_ready"


def test_upload_explicit_base_mode_is_allowed(client, application) -> None:
    response = _upload(client, _valid_docx("Методичка без готового набора."), ruleset_id="base")

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["ruleset_id"] == resolve_base_ruleset().ruleset_id
    with application.state.session_factory() as session:
        row = session.get(UploadedCheck, body["id"])
        assert row is not None
        assert row.ruleset_id == resolve_base_ruleset().ruleset_id


def test_upload_explicit_mode_base_without_identifier_is_allowed(
    client, application
) -> None:
    response = _upload(
        client,
        _valid_docx("Методичка для явного режима базовых правил."),
        ruleset_mode="base",
    )
    assert response.status_code == 201, response.text
    assert response.json()["ruleset_id"] == resolve_base_ruleset().ruleset_id


@pytest.mark.parametrize(
    ("ruleset_id", "ruleset_mode", "expected_code"),
    [
        ("no-such-profile", None, "ruleset_unknown"),
        ("db-999999999", None, "ruleset_not_found"),
        ("db-1", "base", "ruleset_invalid_selection"),
        ("base", "profile", "ruleset_invalid_selection"),
        (None, "profile", "ruleset_invalid_selection"),
        (None, "manual", "ruleset_invalid_selection"),
        ("db-1", "auto", "ruleset_invalid_selection"),
        ("whatever", "unsupported", "ruleset_invalid_selection"),
    ],
)
def test_upload_invalid_selection_is_machine_readable(
    client, ruleset_id: str, ruleset_mode: str | None, expected_code: str
) -> None:
    response = _upload(
        client,
        _valid_docx("Методичка для проверки ошибок выбора."),
        ruleset_id=ruleset_id,
        ruleset_mode=ruleset_mode,
    )
    assert response.status_code == 422
    body = response.json()
    assert body["error_code"] == expected_code
    assert body["detail"]
    assert body["error_next_step"]
    assert isinstance(body["retryable"], bool)


def test_upload_explicit_registered_id_binds_without_parsing_guideline(
    client, application, tmp_path: Path
) -> None:
    ready = _register_guideline(
        application.state.session_factory, tmp_path, ready=True
    )
    # Текст незарегистрированной методички при явном db-<id> не разбирается.
    response = _upload(
        client,
        _valid_docx(f"Незарегистрированная методичка {uuid4().hex}"),
        ruleset_id=ready["selector"],
    )
    assert response.status_code == 201, response.text
    assert response.json()["ruleset_id"] == ready["selector"]


def test_worker_uses_stored_registered_ruleset_and_records_report_metadata(
    application, tmp_path: Path
) -> None:
    session_factory = application.state.session_factory
    ready = _register_guideline(session_factory, tmp_path, ready=True)
    storage_dir = tmp_path / "worker-store"
    storage_dir.mkdir()
    check_id, _ = _new_check(
        session_factory,
        storage_dir,
        ruleset_id=ready["selector"],
        guidelines_path=ready["path"],
    )
    (storage_dir / "thesis.docx").write_bytes(_valid_docx("Проверяемая работа."))

    result = run_check(check_id, session_factory, storage_dir)

    assert result.status == "completed", (result.error_code, result.error_message)
    assert result.ruleset_id == ready["selector"]
    report = json.loads(
        (storage_dir / "results" / check_id / "report.json").read_text(encoding="utf-8")
    )
    assert report["ruleset_id"] == ready["selector"]
    assert report["ruleset_version"]
    assert report["ruleset_mode"] == "registered"
    assert report["ruleset_selector"] == ready["selector"]
    assert isinstance(report["guideline_id"], int)
    assert report["guideline_text_hash"] == ready["hash"]
    with session_factory() as session:
        row = session.get(UploadedCheck, check_id)
        assert row is not None
        assert row.status == "completed"
        assert row.ruleset_id == ready["selector"]
        assert row.report_path


def test_two_guidelines_same_thesis_get_different_rulesets_and_findings(
    client, application, tmp_path: Path
) -> None:
    """Одна ВКР с двумя методичками: разные наборы, находки и отчёты."""
    session_factory = application.state.session_factory
    intro = _register_guideline(
        session_factory,
        tmp_path,
        ready=True,
        extraction_result=_required_section_result(
            "guide-introduction", label="введение", title="ВВЕДЕНИЕ"
        ),
    )
    conclusion = _register_guideline(
        session_factory,
        tmp_path,
        ready=True,
        extraction_result=_required_section_result(
            "guide-conclusion", label="заключение", title="ЗАКЛЮЧЕНИЕ"
        ),
    )
    assert intro["selector"] != conclusion["selector"]
    assert intro["hash"] != conclusion["hash"]
    thesis = _thesis_with_introduction()
    store = application.state.check_store
    applied: dict[str, dict[str, Any]] = {}

    for name, ready in (("intro", intro), ("conclusion", conclusion)):
        response = _upload(client, ready["content"], thesis_content=thesis)
        assert response.status_code == 201, response.text
        body = response.json()
        assert body["ruleset_id"] == ready["selector"]
        result = run_check(body["id"], store.session_factory, store.storage_dir)
        assert result.status == "completed", (result.error_code, result.error_message)
        assert result.ruleset_id == ready["selector"]
        result_dir = store.storage_dir / "results" / body["id"]
        raw_report = (result_dir / "report.json").read_text(encoding="utf-8")
        markdown_report = (result_dir / "report.md").read_text(encoding="utf-8")
        applied[name] = {
            "selector": ready["selector"],
            "hash": ready["hash"],
            "report": json.loads(raw_report),
            "raw": raw_report,
            "markdown": markdown_report,
        }

    intro_report = applied["intro"]["report"]
    conclusion_report = applied["conclusion"]["report"]
    assert intro_report["ruleset_id"] != conclusion_report["ruleset_id"]
    assert intro_report["guideline_id"] != conclusion_report["guideline_id"]
    assert intro_report["guideline_text_hash"] == intro["hash"]
    assert conclusion_report["guideline_text_hash"] == conclusion["hash"]
    assert intro_report["coverage"]["rule_findings"] == 0
    assert conclusion_report["coverage"]["rule_findings"] == 1
    assert conclusion_report["summary"]["total_violations"] >= 1
    assert (
        "Требование: в работе должен быть раздел ЗАКЛЮЧЕНИЕ"
        in applied["conclusion"]["markdown"]
    )
    assert applied["conclusion"]["raw"] != applied["intro"]["raw"]


def test_worker_without_selected_ruleset_fails_explicitly_not_base(
    application, tmp_path: Path
) -> None:
    session_factory = application.state.session_factory
    storage_dir = tmp_path / "worker-store"
    storage_dir.mkdir()
    check_id, _ = _new_check(session_factory, storage_dir, ruleset_id=None)
    (storage_dir / "thesis.docx").write_bytes(_valid_docx("Проверяемая работа."))

    result = run_check(check_id, session_factory, storage_dir)

    assert result.status == "failed"
    assert result.error_code == "ruleset_not_selected"
    assert "base" not in (result.ruleset_id or "").casefold()
    assert not (storage_dir / "results" / check_id).exists()
    with session_factory() as session:
        row = session.get(UploadedCheck, check_id)
        assert row is not None
        assert row.status == "failed"
        assert row.error_code == "ruleset_not_selected"
        assert row.stage == "rules"
        assert row.ruleset_id is None
        assert row.report_path is None


def test_worker_rechecks_registry_status_before_running(
    application, tmp_path: Path
) -> None:
    session_factory = application.state.session_factory
    pending = _register_guideline(session_factory, tmp_path, ready=False)
    storage_dir = tmp_path / "worker-store"
    storage_dir.mkdir()
    check_id, _ = _new_check(session_factory, storage_dir, ruleset_id=pending["selector"])
    (storage_dir / "thesis.docx").write_bytes(_valid_docx("Проверяемая работа."))

    result = run_check(check_id, session_factory, storage_dir)

    assert result.status == "failed"
    assert result.error_code == "ruleset_not_ready"
    with session_factory() as session:
        row = session.get(UploadedCheck, check_id)
        assert row is not None
        assert row.status == "failed"
        assert row.report_path is None


def test_reset_for_rerun_keeps_selected_ruleset(application, tmp_path: Path) -> None:
    session_factory = application.state.session_factory
    storage_dir = tmp_path / "worker-store"
    storage_dir.mkdir()
    selected = f"db-{uuid4().int % 1_000_000_000 + 1}"
    check_id, _ = _new_check(session_factory, storage_dir, ruleset_id=selected)

    with session_factory.begin() as session:
        assert reset_for_rerun(session, check_id) is True

    with session_factory() as session:
        row = session.get(UploadedCheck, check_id)
        assert row is not None
        assert row.status == "queued"
        assert row.ruleset_id == selected


def test_explicit_argument_overrides_stored_rule_choice(
    application, tmp_path: Path
) -> None:
    session_factory = application.state.session_factory
    storage_dir = tmp_path / "worker-store"
    storage_dir.mkdir()
    check_id, _ = _new_check(session_factory, storage_dir, ruleset_id="db-999999999")
    (storage_dir / "thesis.docx").write_bytes(_valid_docx("Проверяемая работа."))

    result = run_check(
        check_id,
        session_factory,
        storage_dir,
        ruleset=resolve_base_ruleset(),
    )

    assert result.status == "completed", (result.error_code, result.error_message)
    assert result.ruleset_id == resolve_base_ruleset().ruleset_id
