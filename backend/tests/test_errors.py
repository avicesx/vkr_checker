"""Каталог ошибок проверки: коды, русские тексты и классификация сбоев."""

from __future__ import annotations

import errno
import json
import logging
import re
import zipfile
from pathlib import Path

import pytest

from app import errors, statuses
from app.errors import ERROR_SPECS, ErrorSpec, classify_exception
from app.logging_config import JsonFormatter
from services.document_parsing import DocumentConversionError, DocumentParsingError

RUSSIAN_TEXT = re.compile(r"[А-Яа-яЁё]")

#: Коды, на которые опираются API, воркер и пайплайн.
REQUIRED_CODES = {
    "parse_error",
    "corrupted_docx",
    "encrypted_docx",
    "corrupted_pdf",
    "conversion_error",
    "timeout",
    "storage_error",
    "queue_unavailable",
}


def test_catalog_has_required_codes_with_russian_messages() -> None:
    """У каждого кода есть код, русское сообщение и следующий шаг."""
    assert REQUIRED_CODES <= set(ERROR_SPECS)
    for code, spec in ERROR_SPECS.items():
        assert isinstance(spec, ErrorSpec)
        assert spec.code == code
        assert RUSSIAN_TEXT.search(spec.message), code
        assert RUSSIAN_TEXT.search(spec.next_step), code
        assert spec.message.strip() == spec.message
        assert spec.next_step.strip() == spec.next_step


def test_catalog_messages_have_no_technical_details() -> None:
    """Сообщения для пользователя не содержат путей, имён исключений и кодов ОС."""
    forbidden = ("Traceback", "BadZipFile", "Exception", "C:\\", "/tmp/", "/home/")
    for code, spec in ERROR_SPECS.items():
        for fragment in forbidden:
            assert fragment not in spec.message, (code, fragment)
        assert not re.search(r"0x[0-9a-f]{4,}", spec.message, re.IGNORECASE), code


def test_error_lookup_falls_back_to_internal_error() -> None:
    """Неизвестный и пустой код отдают внутреннюю ошибку, а не падают."""
    internal = ERROR_SPECS["internal_error"]
    assert errors.error_spec("no_such_code") is internal
    assert errors.error_spec(None) is internal
    assert errors.error_message("no_such_code") == internal.message
    assert errors.error_next_step("no_such_code") == internal.next_step
    assert errors.error_message("corrupted_docx") == (
        "Файл повреждён или это не .docx. Пересохраните документ и загрузите снова."
    )


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("corrupted_docx", False),
        ("encrypted_docx", False),
        ("corrupted_pdf", False),
        ("parse_error", False),
        ("conversion_error", False),
        ("timeout", True),
        ("storage_error", True),
        ("queue_unavailable", True),
        ("extraction_unavailable", True),
        ("no_such_code", True),
    ],
)
def test_error_retryable_matches_catalog(code: str, expected: bool) -> None:
    """Повтор разрешён для временных сбоев, но не для ошибок в документе."""
    assert errors.error_retryable(code) is expected


@pytest.mark.parametrize(
    ("exception", "suffix", "expected_code"),
    [
        (zipfile.BadZipFile("File is not a zip file"), ".docx", "corrupted_docx"),
        (zipfile.BadZipFile("File is not a zip file"), ".pdf", "corrupted_pdf"),
        (zipfile.LargeZipFile("too big"), ".docx", "corrupted_docx"),
        (ValueError("неполный пакет OOXML"), ".docx", "corrupted_docx"),
        (EOFError("обрыв архива"), ".docx", "corrupted_docx"),
        (TimeoutError("истекло время"), ".docx", "timeout"),
        (OSError(errno.ENOSPC, "no space left"), ".docx", "storage_error"),
        (PermissionError("denied"), ".docx", "storage_error"),
        (DocumentConversionError("LibreOffice упал"), ".doc", "conversion_error"),
        (DocumentParsingError("не удалось разобрать"), ".docx", "parse_error"),
        (RuntimeError("неизвестный сбой"), ".docx", "parse_error"),
    ],
)
def test_classify_exception_maps_to_human_code(
    exception: BaseException,
    suffix: str,
    expected_code: str,
) -> None:
    """Исключения пайплайна превращаются в коды каталога, а не в тексты."""
    spec = classify_exception(exception, source_suffix=suffix)
    assert spec.code == expected_code
    assert spec is ERROR_SPECS[expected_code]


def test_classify_exception_uses_source_suffix_for_pdf() -> None:
    """Ошибки PDF-парсера объясняются как повреждённый PDF."""
    class FakeFitzError(Exception):
        pass

    FakeFitzError.__module__ = "fitz.fitz"
    spec = classify_exception(FakeFitzError("mupdf: cannot open document"))
    assert spec.code == "corrupted_pdf"


def test_is_encrypted_document_detects_ole_container(tmp_path: Path) -> None:
    """Зашифрованный DOCX узнаётся по OLE-подписи и маркеру EncryptedPackage."""
    encrypted = tmp_path / "secret.docx"
    encrypted.write_bytes(
        bytes.fromhex("d0cf11e0a1b11ae1")
        + "EncryptedPackage".encode("utf-16-le")
        + b"\x00" * 64
    )
    plain_docx = tmp_path / "plain.docx"
    with zipfile.ZipFile(plain_docx, "w") as archive:
        archive.writestr("word/document.xml", "<document/>")
    missing = tmp_path / "missing.docx"

    assert errors.is_encrypted_document(encrypted) is True
    assert errors.is_encrypted_document(plain_docx) is False
    assert errors.is_encrypted_document(missing) is False


@pytest.mark.parametrize(
    ("value", "expected_status", "expected_label"),
    [
        ("queued", "queued", "в очереди"),
        ("processing", "processing", "в работе"),
        ("completed", "completed", "готово"),
        ("failed", "failed", "ошибка"),
        ("uploaded", "queued", "в очереди"),
        (None, "", "неизвестный статус"),
        ("archived", "archived", "неизвестный статус"),
    ],
)
def test_status_labels_are_russian(
    value: str | None, expected_status: str, expected_label: str
) -> None:
    """Четыре актуальных статуса имеют русские подписи, uploaded — синоним queued."""
    assert statuses.normalize_status(value) == expected_status
    assert statuses.status_label(value) == expected_label


def test_reaper_timeout_message_is_human_readable() -> None:
    """Текст терминального таймаута объясняет причину и не светит детали."""
    message = statuses.reaper_timeout_message(600, 1)
    assert "Проверка зависла в работе" in message
    assert "600" in message
    assert "timeout" in message


def test_failure_details_returns_catalog_text_not_exception_text() -> None:
    """Непредвиденное исключение не протекает в error_message: только каталог."""
    exc = RuntimeError("SECRET-MARKER-42: /srv/private/pipeline.py")
    code, message = errors.failure_details(exc)

    assert code == "internal_error"
    assert message == errors.error_message("internal_error")
    assert "SECRET-MARKER" not in message


def test_failure_details_keeps_human_message_of_classified_error() -> None:
    """Явный человеческий error_message классифицированной ошибки сохраняется."""

    class DocumentError(RuntimeError):
        error_code = "corrupted_docx"
        error_message = "Файл повреждён. Пересохраните документ."

    code, message = errors.failure_details(DocumentError("BadZipFile: tech detail"))

    assert code == "corrupted_docx"
    assert message == "Файл повреждён. Пересохраните документ."


def test_json_formatter_keeps_structured_fields() -> None:
    """JSON-лог содержит сообщение и структурированные поля check_id/stage."""
    record = logging.LogRecord(
        name="app.jobs",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="Проверка %s завершена",
        args=("abc",),
        exc_info=None,
    )
    record.check_id = "abc"
    record.stage = "done"
    record.duration = 1.25
    record.status = "completed"

    payload = json.loads(JsonFormatter().format(record))

    assert payload["level"] == "INFO"
    assert payload["logger"] == "app.jobs"
    assert payload["message"] == "Проверка abc завершена"
    assert payload["check_id"] == "abc"
    assert payload["stage"] == "done"
    assert payload["duration"] == 1.25
    assert payload["status"] == "completed"
    assert payload["ts"].endswith("+00:00")
