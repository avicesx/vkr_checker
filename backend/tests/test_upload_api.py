from __future__ import annotations

import asyncio
import io
import json
import os
import stat
import zipfile
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from api.main import (
    MAX_FILE_SIZE_BYTES,
    MAX_FILE_SIZE_MIB,
    _read_limited,
    create_app,
)
from app import jobs
from app.database import create_database_engine, create_session_factory
from app.errors import error_message
from app.models import UploadedCheck

OLE_COMPOUND_FILE_SIGNATURE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
ODT_MEDIA_TYPE = b"application/vnd.oasis.opendocument.text"


def _docx_bytes(marker: str = "") -> bytes:
    """создаёт минимальный пакет OOXML для тестов API загрузки"""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", f"<document>{marker}</document>")
    return buffer.getvalue()


def _doc_bytes(marker: bytes = b"") -> bytes:
    """создаёт синтетический OLE-файл с сигнатурой DOC"""
    return OLE_COMPOUND_FILE_SIGNATURE + marker + b"\x00" * 504


def _odt_bytes(mimetype: bytes = ODT_MEDIA_TYPE) -> bytes:
    """создаёт синтетический ODF-архив с записью mimetype"""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("content.xml", "<office:document-content/>")
        archive.writestr("mimetype", mimetype)
    return buffer.getvalue()


def _pdf_bytes(marker: str = "") -> bytes:
    """создаёт минимальный файл с сигнатурой PDF"""
    return f"%PDF-1.7\n{marker}\n%%EOF\n".encode("utf-8")


def _docx_parts(content: bytes) -> dict[str, bytes]:
    """возвращает содержимое частей OOXML без учета метаданных ZIP-архива"""
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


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
            # Тесты загрузки не зависят от запущенного Redis: постановка в
            # очередь подменяется заглушкой, а запись проверки всё равно
            # сохраняется в PostgreSQL для последующего чтения.
            enqueuer=lambda check_id: None,
        )
    )


def _upload_files(guidelines_name: str = "guide.docx") -> dict[str, tuple]:
    """Возвращает multipart-данные ВКР и методички.

    Старые тесты загрузки используют синтетические (невалидные для парсера)
    файлы, поэтому явно запрашивают режим базовых правил. Автоподбор по
    методичке проверяется отдельными тестами в test_check_rulesets.py.
    """
    guidelines = (
        b"%PDF-1.7\nexample" if guidelines_name.endswith(".pdf") else _docx_bytes()
    )
    return {
        "thesis": ("thesis.docx", _docx_bytes(), "application/octet-stream"),
        "guidelines": (guidelines_name, guidelines, "application/octet-stream"),
        "ruleset_id": (None, "base"),
    }


@pytest.mark.parametrize("guidelines_name", ["guide.docx", "guide.pdf"])
def test_upload_creates_check_and_status_is_retrievable(
    tmp_path: Path,
    guidelines_name: str,
) -> None:
    """создаёт проверку с поддерживаемой методичкой и получает её статус"""
    with _client(tmp_path) as client:
        response = client.post(
            "/api/v1/checks",
            files=_upload_files(guidelines_name),
        )

        assert response.status_code == 201
        created = response.json()
        assert created["status"] == "queued"
        assert created["status_label"] == "в очереди"
        assert created["error_next_step"] is None
        assert created["retryable"] is False
        assert created["id"]
        assert created["queued_at"] is not None
        assert created["result_available"] is False

        status_response = client.get(f"/api/v1/checks/{created['id']}")

        assert status_response.status_code == 200
        assert status_response.json() == created


def test_upload_stores_pdf_guidelines_without_conversion(tmp_path: Path) -> None:
    """сохраняет методичку PDF как есть и не создаёт DOCX-копию"""
    pdf_content = b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF\n"
    files = _upload_files("guide.pdf")
    files["guidelines"] = ("guide.pdf", pdf_content, "application/pdf")

    with _client(tmp_path) as client:
        response = client.post("/api/v1/checks", files=files)

        assert response.status_code == 201
        check_dir = tmp_path / "store" / "files" / response.json()["id"]
        assert (check_dir / "guidelines.pdf").read_bytes() == pdf_content
        assert not (check_dir / "guidelines.docx").exists()


def test_upload_accepts_pdf_thesis(tmp_path: Path) -> None:
    """принимает PDF-ВКР, ставит проверку в очередь и сохраняет расширение"""
    pdf_content = b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF\n"
    files = _upload_files()
    files["thesis"] = ("thesis.pdf", pdf_content, "application/pdf")

    with _client(tmp_path) as client:
        response = client.post("/api/v1/checks", files=files)

        assert response.status_code == 201
        created = response.json()
        assert created["status"] == "queued"
        assert created["queued_at"] is not None
        check_dir = tmp_path / "store" / "files" / created["id"]
        assert (check_dir / "thesis.pdf").read_bytes() == pdf_content
        assert not (check_dir / "thesis.docx").exists()


def test_upload_rejects_rtf_thesis_with_hint(tmp_path: Path) -> None:
    """отклоняет RTF-ВКР и подсказывает сохранить документ в DOCX"""
    files = _upload_files()
    files["thesis"] = (
        "thesis.rtf",
        b"{\\rtf1\\ansi\\deff0 test}",
        "application/rtf",
    )

    with _client(tmp_path) as client:
        response = client.post("/api/v1/checks", files=files)

    assert response.status_code == 415
    assert (
        response.json()["detail"]
        == "формат .rtf не поддерживается, сохраните документ в .docx"
    )


@pytest.mark.parametrize(
    ("filename", "content", "stored_name"),
    [
        ("thesis.doc", _doc_bytes(b"doc"), "thesis.doc"),
        ("thesis.odt", _odt_bytes(), "thesis.odt"),
    ],
)
def test_upload_accepts_doc_and_odt_thesis(
    tmp_path: Path,
    filename: str,
    content: bytes,
    stored_name: str,
) -> None:
    """принимает DOC с OLE-сигнатурой и ODT с корректным mimetype"""
    files = _upload_files()
    files["thesis"] = (filename, content, "application/octet-stream")

    with _client(tmp_path) as client:
        response = client.post("/api/v1/checks", files=files)

        assert response.status_code == 201
        check_dir = tmp_path / "store" / "files" / response.json()["id"]
        assert (check_dir / stored_name).read_bytes() == content
        if os.name == "posix":
            assert stat.S_IMODE((check_dir / stored_name).stat().st_mode) == 0o600


@pytest.mark.parametrize(
    ("filename", "content", "expected_detail"),
    [
        ("thesis.doc", b"not an ole file", "не является корректным документом DOC"),
        ("thesis.odt", b"not a zip archive", "не является корректным документом ODT"),
        (
            "thesis.odt",
            _odt_bytes(b"application/vnd.oasis.opendocument.spreadsheet"),
            "не является корректным документом ODT",
        ),
    ],
)
def test_upload_rejects_broken_doc_and_odt_signatures(
    tmp_path: Path,
    filename: str,
    content: bytes,
    expected_detail: str,
) -> None:
    """отклоняет DOC без OLE-сигнатуры и ODT с чужим mimetype"""
    files = _upload_files()
    files["thesis"] = (filename, content, "application/octet-stream")

    with _client(tmp_path) as client:
        response = client.post("/api/v1/checks", files=files)

    assert response.status_code == 415
    assert expected_detail in response.json()["detail"]


def test_upload_rejects_odt_without_mimetype_entry(tmp_path: Path) -> None:
    """отклоняет zip-архив без записи mimetype"""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("content.xml", "<office:document-content/>")
    files = _upload_files()
    files["thesis"] = ("thesis.odt", buffer.getvalue(), "application/octet-stream")

    with _client(tmp_path) as client:
        response = client.post("/api/v1/checks", files=files)

    assert response.status_code == 415
    assert "не является корректным документом ODT" in response.json()["detail"]


@pytest.mark.parametrize(
    ("filename", "content", "stored_name"),
    [
        ("thesis.docx", _docx_bytes(), "thesis.docx"),
        ("thesis.doc", _doc_bytes(b"doc"), "thesis.doc"),
        ("thesis.odt", _odt_bytes(), "thesis.odt"),
    ],
)
def test_upload_stores_optional_thesis_pdf(
    tmp_path: Path,
    filename: str,
    content: bytes,
    stored_name: str,
) -> None:
    """сохраняет необязательную PDF-версию рядом с DOCX/DOC/ODT и пишет путь в БД"""
    pdf_content = _pdf_bytes("page layout")
    files = _upload_files()
    files["thesis"] = (filename, content, "application/octet-stream")
    files["thesis_pdf"] = ("thesis.pdf", pdf_content, "application/pdf")

    with _client(tmp_path) as client:
        response = client.post("/api/v1/checks", files=files)

        assert response.status_code == 201
        created = response.json()
        check_dir = tmp_path / "store" / "files" / created["id"]
        assert (check_dir / stored_name).read_bytes() == content
        assert (check_dir / "thesis.pdf").read_bytes() == pdf_content
        if os.name == "posix":
            assert stat.S_IMODE((check_dir / "thesis.pdf").stat().st_mode) == 0o600

        store = client.app.state.check_store
        with store.session_factory() as session:
            check = session.get(UploadedCheck, created["id"])
            assert check is not None
            assert check.thesis_pdf_path == str(check_dir / "thesis.pdf")


def test_upload_rejects_thesis_pdf_alongside_pdf_thesis(tmp_path: Path) -> None:
    """не разрешает передавать thesis_pdf вместе с PDF-версией ВКР"""
    files = _upload_files()
    files["thesis"] = ("thesis.pdf", _pdf_bytes(), "application/pdf")
    files["thesis_pdf"] = ("thesis.pdf", _pdf_bytes("copy"), "application/pdf")

    with _client(tmp_path) as client:
        response = client.post("/api/v1/checks", files=files)

    assert response.status_code == 400
    assert "thesis_pdf" in response.json()["detail"]


@pytest.mark.parametrize(
    ("filename", "content", "expected_detail"),
    [
        (
            "thesis.txt",
            b"%PDF-1.7\n",
            "Поле thesis_pdf должно содержать файл .pdf",
        ),
        (
            "thesis.pdf",
            b"not a pdf",
            "Поле thesis_pdf не является корректным документом PDF",
        ),
    ],
)
def test_upload_rejects_invalid_thesis_pdf(
    tmp_path: Path,
    filename: str,
    content: bytes,
    expected_detail: str,
) -> None:
    """отклоняет thesis_pdf с чужим расширением или без сигнатуры PDF"""
    files = _upload_files()
    files["thesis_pdf"] = (filename, content, "application/octet-stream")

    with _client(tmp_path) as client:
        response = client.post("/api/v1/checks", files=files)

    assert response.status_code == 415
    assert expected_detail in response.json()["detail"]


@pytest.mark.parametrize(
    ("filename", "content", "content_type"),
    [
        ("thesis.txt", b"plain text", "text/plain"),
        ("thesis.exe", b"MZ\\x90\\x00", "application/octet-stream"),
    ],
)
def test_upload_rejects_unsupported_thesis_extension(
    tmp_path: Path,
    filename: str,
    content: bytes,
    content_type: str,
) -> None:
    """отклоняет ВКР с расширением, отличным от DOCX и PDF"""
    files = _upload_files()
    files["thesis"] = (filename, content, content_type)

    with _client(tmp_path) as client:
        response = client.post("/api/v1/checks", files=files)

    assert response.status_code == 415
    assert "Поле thesis должно содержать файл .docx или .pdf" in response.json()["detail"]


def test_upload_rejects_broken_pdf_thesis(tmp_path: Path) -> None:
    """отклоняет PDF-ВКР без сигнатуры PDF ещё на этапе загрузки"""
    files = _upload_files()
    files["thesis"] = ("thesis.pdf", b"not a pdf", "application/pdf")

    with _client(tmp_path) as client:
        response = client.post("/api/v1/checks", files=files)

    assert response.status_code == 415
    assert "Поле thesis не является корректным документом PDF" in response.json()["detail"]


def test_upload_rejects_unsupported_guidelines_extension(tmp_path: Path) -> None:
    """отклоняет методичку с расширением, отличным от DOCX и PDF"""
    files = _upload_files()
    files["guidelines"] = ("guide.txt", b"plain text", "text/plain")

    with _client(tmp_path) as client:
        response = client.post("/api/v1/checks", files=files)

    assert response.status_code == 415
    assert "Поле guidelines должно содержать файл .docx" in response.json()["detail"]


def test_upload_rejects_invalid_docx_content(tmp_path: Path) -> None:
    """отклоняет файл DOCX, содержимое которого не является пакетом OOXML"""
    files = _upload_files()
    files["thesis"] = ("thesis.docx", b"not a docx", "application/octet-stream")

    with _client(tmp_path) as client:
        response = client.post("/api/v1/checks", files=files)

    assert response.status_code == 415
    assert "не является корректным документом DOCX" in response.json()["detail"]


def test_upload_rejects_invalid_pdf_content(tmp_path: Path) -> None:
    """отклоняет файл PDF с неверной сигнатурой"""
    files = _upload_files("guide.pdf")
    files["guidelines"] = ("guide.pdf", b"not a pdf", "application/pdf")

    with _client(tmp_path) as client:
        response = client.post("/api/v1/checks", files=files)

    assert response.status_code == 415
    assert "не является корректным документом PDF" in response.json()["detail"]


class _SizedContent:
    """Содержимое upload без выделения гигабайтов: длину сообщает только len()."""

    def __init__(self, size: int) -> None:
        self.size = size

    def __len__(self) -> int:
        return self.size


class _SizedUpload:
    """Минимальный UploadFile-дублёр для проверки границы лимита в памяти."""

    def __init__(self, size: int) -> None:
        self.size = size
        self.requested: int | None = None

    async def read(self, size: int = -1) -> _SizedContent:
        self.requested = size
        return _SizedContent(self.size)


def test_upload_limit_is_one_hundred_mebibytes() -> None:
    assert MAX_FILE_SIZE_MIB == 100
    assert MAX_FILE_SIZE_BYTES == 100 * 1024 * 1024


def test_read_limited_accepts_exactly_100_mib_without_allocating_it() -> None:
    upload = _SizedUpload(MAX_FILE_SIZE_BYTES)

    content = asyncio.run(_read_limited(upload, "thesis"))  # type: ignore[arg-type]

    assert len(content) == 100 * 1024 * 1024
    assert upload.requested == MAX_FILE_SIZE_BYTES + 1


def test_read_limited_rejects_one_byte_over_100_mib() -> None:
    from fastapi import HTTPException

    upload = _SizedUpload(MAX_FILE_SIZE_BYTES + 1)

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(_read_limited(upload, "thesis"))  # type: ignore[arg-type]

    assert exc_info.value.status_code == 413
    assert exc_info.value.detail == (
        "Размер файла thesis превышает ограничение 100 МиБ"
    )


def test_upload_rejects_file_over_size_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """отклоняет ВКР, превышающую установленный предел размера"""
    # Проверяем HTTP-ответ 413 на маленьком пределе, не передавая 100 МиБ
    # через multipart и не держа их в памяти теста.
    monkeypatch.setattr("api.main.MAX_FILE_SIZE_BYTES", 4096)
    files = _upload_files()
    files["thesis"] = (
        "thesis.docx",
        b"x" * 4097,
        "application/octet-stream",
    )

    with _client(tmp_path) as client:
        response = client.post("/api/v1/checks", files=files)

    assert response.status_code == 413
    assert "100 МиБ" in response.json()["detail"]


def test_upload_rejects_over_size_guidelines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """отклоняет методичку, превышающую установленный предел размера"""
    monkeypatch.setattr("api.main.MAX_FILE_SIZE_BYTES", 4096)
    files = _upload_files("guide.pdf")
    files["guidelines"] = (
        "guide.pdf",
        b"x" * 4097,
        "application/pdf",
    )

    with _client(tmp_path) as client:
        response = client.post("/api/v1/checks", files=files)

    assert response.status_code == 413
    assert "guidelines" in response.json()["detail"]
    assert "100 МиБ" in response.json()["detail"]


@pytest.mark.parametrize(
    ("field", "filename", "content_type"),
    [
        ("thesis", "thesis.docx", "application/octet-stream"),
        ("guidelines", "guide.pdf", "application/pdf"),
    ],
)
def test_upload_rejects_empty_files(
    tmp_path: Path,
    field: str,
    filename: str,
    content_type: str,
) -> None:
    """отклоняет пустой файл ВКР или методички"""
    files = _upload_files("guide.pdf")
    files[field] = (filename, b"", content_type)

    with _client(tmp_path) as client:
        response = client.post("/api/v1/checks", files=files)

    assert response.status_code == 400
    assert response.json() == {"detail": f"Файл {field} не должен быть пустым"}


@pytest.mark.parametrize("missing_field", ["thesis", "guidelines"])
def test_upload_requires_both_multipart_parts(
    tmp_path: Path,
    missing_field: str,
) -> None:
    """возвращает ошибку валидации, если не передана одна из частей multipart"""
    files = _upload_files("guide.pdf")
    files.pop(missing_field)

    with _client(tmp_path) as client:
        response = client.post("/api/v1/checks", files=files)

    assert response.status_code == 422
    errors = response.json()["detail"]
    assert any(
        error.get("type") == "missing" and error.get("loc") == ["body", missing_field]
        for error in errors
    )


def test_status_endpoint_returns_not_found_for_unknown_id(tmp_path: Path) -> None:
    """возвращает 404, если проверка с указанным ID не найдена"""
    with _client(tmp_path) as client:
        response = client.get(f"/api/v1/checks/{uuid4()}")

    assert response.status_code == 404
    assert response.json() == {"detail": "Проверка не найдена"}


def test_files_and_status_survive_store_recreation(tmp_path: Path) -> None:
    """сохраняет файлы и статус после перезапуска клиента и приложения"""
    storage_dir = tmp_path / "persistent"
    database_url = _database_url()
    with TestClient(
        create_app(
            storage_dir,
            database_url=database_url,
            admin_token="test-admin-token",
            enqueuer=lambda check_id: None,
        )
    ) as client:
        created = client.post(
            "/api/v1/checks",
            files=_upload_files(),
        ).json()

    with TestClient(
        create_app(
            storage_dir,
            database_url=database_url,
            admin_token="test-admin-token",
            enqueuer=lambda check_id: None,
        )
    ) as client:
        response = client.get(f"/api/v1/checks/{created['id']}")

    assert response.status_code == 200
    check_dir = storage_dir / "files" / created["id"]
    assert (check_dir / "thesis.docx").is_file()
    assert (check_dir / "guidelines.docx").is_file()
    assert _docx_parts((check_dir / "thesis.docx").read_bytes()) == _docx_parts(
        _docx_bytes()
    )
    assert _docx_parts((check_dir / "guidelines.docx").read_bytes()) == _docx_parts(
        _docx_bytes()
    )
    if os.name == "posix":
        for filename in ("thesis.docx", "guidelines.docx"):
            assert stat.S_IMODE((check_dir / filename).stat().st_mode) == 0o600
        assert stat.S_IMODE(check_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE((storage_dir / "files").stat().st_mode) == 0o700
        assert stat.S_IMODE(storage_dir.stat().st_mode) == 0o700


def test_repeated_uploads_get_distinct_ids_and_keep_previous_files(
    tmp_path: Path,
) -> None:
    """создаёт отдельную проверку на каждую загрузку и не перезаписывает прежние файлы"""
    files_dir = tmp_path / "store" / "files"
    first_files = {
        "thesis": ("thesis.docx", _docx_bytes("first"), "application/octet-stream"),
        "guidelines": ("guide.pdf", b"%PDF-1.7\nfirst", "application/pdf"),
        "ruleset_id": (None, "base"),
    }
    second_files = {
        "thesis": ("thesis.docx", _docx_bytes("second"), "application/octet-stream"),
        "guidelines": ("guide.docx", _docx_bytes("second"), "application/octet-stream"),
        "ruleset_id": (None, "base"),
    }

    with _client(tmp_path) as client:
        first = client.post("/api/v1/checks", files=first_files)
        second = client.post("/api/v1/checks", files=second_files)
        assert first.status_code == 201
        assert second.status_code == 201
        first_id = first.json()["id"]
        second_id = second.json()["id"]

        assert first_id != second_id
        assert client.get(f"/api/v1/checks/{first_id}").status_code == 200
        assert client.get(f"/api/v1/checks/{second_id}").status_code == 200

    first_dir = files_dir / first_id
    second_dir = files_dir / second_id
    staging_dirs = [
        path for path in files_dir.iterdir() if path.name.startswith(".upload-")
    ]
    assert first_dir != second_dir
    assert not staging_dirs
    assert sorted(path.name for path in first_dir.iterdir()) == [
        "guidelines.pdf",
        "thesis.docx",
    ]
    assert sorted(path.name for path in second_dir.iterdir()) == [
        "guidelines.docx",
        "thesis.docx",
    ]
    assert _docx_parts((first_dir / "thesis.docx").read_bytes()) == _docx_parts(
        _docx_bytes("first")
    )
    assert _docx_parts((second_dir / "thesis.docx").read_bytes()) == _docx_parts(
        _docx_bytes("second")
    )
    assert (first_dir / "guidelines.pdf").read_bytes() == b"%PDF-1.7\nfirst"


def test_corrupted_docx_fails_with_human_message(tmp_path: Path) -> None:
    """Повреждённый после загрузки DOCX получает corrupted_docx и русский текст."""
    with _client(tmp_path) as client:
        created = client.post("/api/v1/checks", files=_upload_files()).json()
        check_id = created["id"]
        store = client.app.state.check_store
        with store.session_factory.begin() as session:
            check = session.get(UploadedCheck, check_id)
            assert check is not None and check.thesis_path
            # Явно выбранный базовый набор: тест проверяет классификацию
            # повреждённого DOCX, а не выбор набора правил по методичке.
            check.ruleset_id = "base"
            stored = Path(check.thesis_path)
        # Файл прошёл валидацию при загрузке, но оказался испорчен на диске.
        stored.write_bytes(b"this is definitely not a docx package")

        jobs.run_check_job(
            check_id,
            session_factory=store.session_factory,
            storage_dir=store.storage_dir,
        )

        status_response = client.get(f"/api/v1/checks/{check_id}")

    assert status_response.status_code == 200
    status = status_response.json()
    assert status["status"] == "failed"
    assert status["status_label"] == "ошибка"
    assert status["error_code"] == "corrupted_docx"
    assert status["error_message"] == (
        "Файл повреждён или это не .docx. Пересохраните документ и загрузите снова."
    )
    assert status["error_next_step"]
    assert status["retryable"] is False
    assert "this is definitely not a docx package" not in status["error_message"]
    assert str(stored) not in status["error_message"]


def test_openapi_contract_is_checked_in_and_matches_application() -> None:
    """проверяет соответствие OpenAPI-контракта схеме приложения"""
    contract_path = Path(__file__).resolve().parents[1] / "openapi.json"
    contract = json.loads(contract_path.read_text(encoding="utf-8"))
    application_contract = create_app().openapi()

    if contract != application_contract:
        command = (
            "python -c \"import json; from pathlib import Path; "
            "from api.main import app; "
            "Path('openapi.json').write_text(json.dumps(app.openapi(), "
            "ensure_ascii=False, indent=2) + '\\n', encoding='utf-8')\""
        )
        pytest.fail(
            "backend/openapi.json рассинхронизирован со схемой приложения. "
            "Перегенерируйте контракт из каталога backend:\n" + command
        )


def test_upload_storage_dir_environment_is_respected(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """использует путь хранилища, заданный Docker Compose"""
    storage_dir = tmp_path / "uploads"
    monkeypatch.delenv("CHECK_STORAGE_DIR", raising=False)
    monkeypatch.setenv("UPLOAD_STORAGE_DIR", str(storage_dir))

    application = create_app(
        database_url="postgresql+psycopg://user:password@localhost/test"
    )

    assert application.state.check_store.storage_dir == storage_dir
    application.state.check_store.engine.dispose()


def test_health_endpoint_checks_the_database(tmp_path: Path) -> None:
    """проверяет ответ служебного эндпоинта при доступной базе данных"""
    database_url = _database_url()

    with TestClient(create_app(tmp_path / "health", database_url)) as client:
        response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_api_can_save_and_read_checks_in_postgresql(tmp_path: Path) -> None:
    """проверяет сохранение и чтение проверки в PostgreSQL"""
    database_url = _database_url()

    with TestClient(
        create_app(
            tmp_path / "postgres",
            database_url,
            enqueuer=lambda check_id: None,
        )
    ) as client:
        created = client.post(
            "/api/v1/checks",
            files=_upload_files(),
        )
        assert created.status_code == 201
        check_id = created.json()["id"]

        status_response = client.get(f"/api/v1/checks/{check_id}")

    assert status_response.status_code == 200
    assert status_response.json()["status"] == "queued"


def test_internal_error_message_hides_technical_details(tmp_path: Path) -> None:
    """В API уходит человеческий текст каталога, а не str(exc) исключения."""
    marker = "SECRET-INTERNAL-MARKER-7742"
    storage_dir = tmp_path / "internal-store"
    database_url = _database_url()

    def boom(check_id, factory, storage, *, expected_attempt):
        raise RuntimeError(f"{marker}: /srv/private/pipeline.py")

    with TestClient(
        create_app(
            storage_dir,
            database_url=database_url,
            admin_token="test-admin-token",
            enqueuer=lambda check_id: None,
        )
    ) as client:
        created = client.post("/api/v1/checks", files=_upload_files()).json()
        engine = create_database_engine(database_url)
        factory = create_session_factory(engine)
        original = jobs._run_pipeline
        jobs._run_pipeline = boom
        try:
            # internal_error ретраибелен: исключение по-прежнему уходит в RQ.
            with pytest.raises(RuntimeError, match=marker):
                jobs.run_check_job(
                    created["id"],
                    session_factory=factory,
                    storage_dir=storage_dir,
                )
        finally:
            jobs._run_pipeline = original
            engine.dispose()

        response = client.get(f"/api/v1/checks/{created['id']}")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "failed"
    assert body["error_code"] == "internal_error"
    assert body["error_message"] == error_message("internal_error")
    assert marker not in response.text
