from __future__ import annotations

import io
import logging
import os
import tempfile
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, AsyncIterator
from urllib.parse import quote
from uuid import UUID

from fastapi import FastAPI, File, Form, HTTPException, UploadFile, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from app.database import create_database_engine, create_session_factory
from app.errors import (
    EXTRACTION_QUEUE_UNAVAILABLE_MESSAGE,
    QUEUE_UNAVAILABLE_CODE,
    QUEUE_UNAVAILABLE_MESSAGE,
    error_message,
    error_next_step,
    error_retryable,
)
from app.logging_config import configure_logging

from .admin import router as admin_router
from .extraction_store import (
    ExtractionNotFoundError,
    ExtractionNotReadyError,
    ExtractionStore,
)
from .models import CheckResponse, ErrorResponse, ExtractionResponse
from .storage import CheckNotFoundError, CheckNotReadyError, CheckStore
from services.check_rulesets import (
    AUTO_SELECTORS,
    parse_upload_selector,
    resolve_upload_ruleset,
)
from services.guideline_registry import RulesetRegistryError
from services.rulesets import RulesetResolutionError

MAX_FILE_SIZE_MIB = 100
MAX_FILE_SIZE_BYTES = MAX_FILE_SIZE_MIB * 1024 * 1024
DOCX_REQUIRED_PARTS = {"[Content_Types].xml", "word/document.xml"}
DOCX_MEDIA_TYPE = (
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
)
PDF_MEDIA_TYPE = "application/pdf"
OLE_COMPOUND_FILE_SIGNATURE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
ODT_MEDIA_TYPE = "application/vnd.oasis.opendocument.text"

logger = logging.getLogger(__name__)


def _default_enqueuer(check_id: str) -> None:
    """Ставит проверку в RQ-очередь (ленивый импорт: API работает и без Redis)."""
    from app.rq_queue import enqueue_check

    enqueue_check(check_id)


def _default_extraction_enqueuer(extraction_id: str) -> None:
    """Ставит извлечение правил в RQ-очередь (ленивый импорт — см. выше)."""
    from app.rq_queue import enqueue_extraction

    enqueue_extraction(extraction_id)


def _media_type_for(path: Path) -> str:
    """Определяет MIME-тип размеченного документа по его расширению."""
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        return PDF_MEDIA_TYPE
    if suffix == ".docx":
        return DOCX_MEDIA_TYPE
    return "application/octet-stream"


def _attachment_header(filename: str) -> str:
    """Строит Content-Disposition: ASCII — как есть, иначе RFC 5987 (UTF-8).

    Кириллические имена передаются в ``filename*``: браузер декодирует их, а
    ASCII-имя в ``filename`` не подставляется, чтобы заголовок оставался
    корректным для любых клиентов.
    """
    encoded = quote(filename)
    if encoded != filename:
        return f"attachment; filename*=utf-8''{encoded}"
    return f'attachment; filename="{filename}"'


def _validate_docx(filename: str | None, content: bytes, field: str) -> str:
    """проверяет расширение и структуру OOXML-файла"""
    if not filename or Path(filename).suffix.lower() != ".docx":
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=f"Поле {field} должно содержать файл .docx",
        )
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            if not DOCX_REQUIRED_PARTS.issubset(archive.namelist()):
                raise ValueError("В архиве отсутствуют обязательные части OOXML")
    except (OSError, zipfile.BadZipFile, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=f"Поле {field} не является корректным документом DOCX",
        ) from exc
    return filename


def _validate_doc(filename: str | None, content: bytes, field: str) -> str:
    """проверяет расширение DOC и OLE-сигнатуру составного файла"""
    if not filename or Path(filename).suffix.lower() != ".doc":
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=f"Поле {field} должно содержать файл .doc",
        )
    if not content.startswith(OLE_COMPOUND_FILE_SIGNATURE):
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=f"Поле {field} не является корректным документом DOC",
        )
    return filename


def _validate_odt(filename: str | None, content: bytes, field: str) -> str:
    """проверяет расширение ODT и mimetype внутри ODF-архива"""
    if not filename or Path(filename).suffix.lower() != ".odt":
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=f"Поле {field} должно содержать файл .odt",
        )
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            mimetype = archive.read("mimetype")
    except (OSError, zipfile.BadZipFile, KeyError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=f"Поле {field} не является корректным документом ODT",
        ) from exc
    if mimetype.strip() != ODT_MEDIA_TYPE.encode("ascii"):
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=f"Поле {field} не является корректным документом ODT",
        )
    return filename


def _validate_pdf(
    filename: str | None, content: bytes, field: str = "guidelines"
) -> str:
    """проверяет расширение PDF и сигнатуру файла"""
    if not filename or Path(filename).suffix.lower() != ".pdf":
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=f"Поле {field} должно содержать файл .pdf",
        )
    if not content.startswith(b"%PDF-"):
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=f"Поле {field} не является корректным документом PDF",
        )
    return filename


def _validate_thesis(filename: str | None, content: bytes) -> str:
    """выбирает проверку ВКР по расширению: DOCX, DOC, ODT или PDF"""
    suffix = Path(filename or "").suffix.lower()
    if suffix == ".docx":
        return _validate_docx(filename, content, "thesis")
    if suffix == ".doc":
        return _validate_doc(filename, content, "thesis")
    if suffix == ".odt":
        return _validate_odt(filename, content, "thesis")
    if suffix == ".pdf":
        return _validate_pdf(filename, content, "thesis")
    if suffix == ".rtf":
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="формат .rtf не поддерживается, сохраните документ в .docx",
        )
    raise HTTPException(
        status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
        detail="Поле thesis должно содержать файл .docx или .pdf",
    )


async def _read_limited(upload: UploadFile, field: str) -> bytes:
    """читает файл, не превышая установленный предел размера"""
    content = await upload.read(MAX_FILE_SIZE_BYTES + 1)
    if len(content) > MAX_FILE_SIZE_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=f"Размер файла {field} превышает ограничение {MAX_FILE_SIZE_MIB} МиБ",
        )
    if not content:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Файл {field} не должен быть пустым",
        )
    return content


def _ruleset_error_response(code: str, technical: str | None = None) -> JSONResponse:
    """Машиночитаемый отказ выбора набора правил (HTTP 422)."""
    return JSONResponse(
        status_code=422,
        content={
            "detail": error_message(code),
            "error_code": code,
            "error_next_step": error_next_step(code),
            "retryable": error_retryable(code),
        },
    )


def _resolve_upload_selection(
    session_factory: Any,
    ruleset_id: str | None,
    ruleset_mode: str | None,
    guidelines_filename: str,
    guidelines_content: bytes,
) -> Any:
    """Подбирает набор правил для загрузки; temp-файл нужен только auto-режиму."""
    selector = parse_upload_selector(ruleset_id, ruleset_mode)
    # На Windows парсер DOCX/PDF может ещё держать файл открытым до сборки
    # мусора: очистка временного каталога не должна превращать явную ошибку
    # выбора набора правил в 500.
    with tempfile.TemporaryDirectory(
        prefix="vkr-guideline-", ignore_cleanup_errors=True
    ) as tmp:
        guideline_path: Path | None = None
        if selector.casefold() in AUTO_SELECTORS:
            suffix = Path(guidelines_filename).suffix.lower()
            guideline_path = Path(tmp) / f"guidelines{suffix}"
            guideline_path.write_bytes(guidelines_content)
        with session_factory() as session:
            return resolve_upload_ruleset(
                session,
                ruleset_id,
                ruleset_mode=ruleset_mode,
                guideline_path=guideline_path,
            )


def create_app(
    storage_dir: Path | str | None = None,
    database_url: str | None = None,
    admin_token: str | None = None,
    allowed_origins: list[str] | None = None,
    enqueuer: Any | None = None,
    extraction_enqueuer: Any | None = None,
) -> FastAPI:
    """Создаёт API-приложение с конфигурацией PostgreSQL и административного API.

    :param enqueuer: функция постановки проверки в очередь; по умолчанию —
        ``app.rq_queue.enqueue_check``. Тесты передают свой enqueuer, чтобы не
        требовать Redis для контрактных проверок API.
    :param extraction_enqueuer: функция постановки извлечения правил в очередь
        ``extractions``; по умолчанию — ``app.rq_queue.enqueue_extraction``.
        Тесты так же подменяют её, чтобы не требовать Redis.
    """
    configured_storage = (
        storage_dir
        or os.environ.get("CHECK_STORAGE_DIR")
        or os.environ.get("UPLOAD_STORAGE_DIR", "data/checks")
    )
    configured_database_url = database_url or os.environ.get("DATABASE_URL")
    engine = (
        create_database_engine(configured_database_url)
        if configured_database_url
        else None
    )
    session_factory = create_session_factory(engine) if engine else None
    store = (
        CheckStore(configured_storage, engine, session_factory)
        if engine is not None and session_factory is not None
        else None
    )
    extraction_store = (
        ExtractionStore(configured_storage, session_factory)
        if session_factory is not None
        else None
    )
    configured_admin_token = admin_token or os.environ.get("ADMIN_TOKEN")
    origins = allowed_origins or [
        origin.strip()
        for origin in os.environ.get("CORS_ALLOWED_ORIGINS", "").split(",")
        if origin.strip()
    ]
    if "*" in origins:
        raise ValueError("CORS_ALLOWED_ORIGINS должен содержать явные origin-адреса")

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if store is None or engine is None:
            raise RuntimeError("Для запуска API задайте переменную DATABASE_URL")
        configure_logging()
        store.initialize()
        if extraction_store is not None:
            extraction_store.initialize()
        try:
            yield
        finally:
            engine.dispose()

    application = FastAPI(
        title="API нормоконтроля ВКР",
        description=(
            "Загрузка ВКР (DOCX, DOC, ODT или PDF), её необязательной PDF-версии "
            "и методички для создания проверки. "
            "Записи хранятся в PostgreSQL, файлы — в подключённом каталоге."
        ),
        version="1.0.0",
        lifespan=lifespan,
    )
    application.state.check_store = store
    application.state.extraction_store = extraction_store
    application.state.session_factory = session_factory
    application.state.admin_token = configured_admin_token
    application.state.enqueuer = enqueuer or _default_enqueuer
    application.state.extraction_enqueuer = (
        extraction_enqueuer or _default_extraction_enqueuer
    )

    if origins:
        application.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_credentials=False,
            allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type"],
            expose_headers=["Content-Disposition"],
        )

    application.include_router(admin_router, prefix="/api/v1/admin")

    @application.get(
        "/health",
        tags=["Служебное"],
        summary="Проверить доступность API и базы данных",
    )
    async def health_check() -> dict[str, str]:
        """Проверяет доступность API и соединения с базой данных"""
        await run_in_threadpool(store.check_database_connection)
        return {"status": "ok"}

    @application.post(
        "/api/v1/checks",
        response_model=CheckResponse,
        status_code=status.HTTP_201_CREATED,
        tags=["Проверки"],
        summary="Загрузить ВКР и методичку и поставить проверку в очередь",
        responses={
            400: {"model": ErrorResponse, "description": "Пустой файл или несовместимый набор файлов"},
            413: {
                "model": ErrorResponse,
                "description": f"Размер файла превышает {MAX_FILE_SIZE_MIB} МиБ",
            },
            415: {"model": ErrorResponse, "description": "Неподдерживаемый или некорректный файл"},
            422: {
                "model": ErrorResponse,
                "description": (
                    "Нет подтверждённого набора правил для методички или "
                    "некорректный селектор; молчаливого перехода на base нет"
                ),
            },
            503: {"model": ErrorResponse, "description": "Хранилище или очередь Redis недоступны"},
        },
    )
    async def create_check(
        thesis: Annotated[
            UploadFile,
            File(
                description=(
                    "ВКР в формате DOCX, DOC, ODT или PDF; "
                    f"не более {MAX_FILE_SIZE_MIB} МиБ"
                )
            ),
        ],
        guidelines: Annotated[
            UploadFile,
            File(
                description=(
                    "Методичка в формате DOCX или PDF; "
                    f"не более {MAX_FILE_SIZE_MIB} МиБ"
                )
            ),
        ],
        thesis_pdf: Annotated[
            UploadFile | None,
            File(
                description=(
                    "PDF-версия ВКР для режима docx_pdf; необязательна и "
                    "передаётся только вместе с DOCX, DOC или ODT"
                )
            ),
        ] = None,
        ruleset_id: Annotated[
            str | None,
            Form(
                description=(
                    "Явный выбор набора правил: base — только явно базовые "
                    "правила, db-<id> — подтверждённый набор из реестра, имя "
                    "профиля или auto. Пустое значение подбирает набор по "
                    "методичке и не откатывается на base."
                )
            ),
        ] = None,
        ruleset_mode: Annotated[
            str | None,
            Form(
                description=(
                    "Режим выбора: base (явные базовые правила), auto "
                    "(подбор по методичке), profile. Можно не указывать."
                )
            ),
        ] = None,
    ) -> CheckResponse | JSONResponse:
        """сохраняет файлы и ставит новую проверку в очередь со статусом queued"""
        thesis_content = await _read_limited(thesis, "thesis")
        thesis_filename = _validate_thesis(thesis.filename, thesis_content)
        if Path(thesis_filename).suffix.lower() == ".pdf" and thesis_pdf is not None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "Поле thesis_pdf нельзя передавать вместе с PDF-версией ВКР"
                ),
            )
        thesis_pdf_content: bytes | None = None
        thesis_pdf_filename: str | None = None
        if thesis_pdf is not None:
            thesis_pdf_content = await _read_limited(thesis_pdf, "thesis_pdf")
            thesis_pdf_filename = _validate_pdf(
                thesis_pdf.filename, thesis_pdf_content, "thesis_pdf"
            )
        guidelines_content = await _read_limited(guidelines, "guidelines")
        if guidelines.filename and Path(guidelines.filename).suffix.lower() == ".pdf":
            guidelines_filename = _validate_pdf(guidelines.filename, guidelines_content)
        else:
            guidelines_filename = _validate_docx(
                guidelines.filename, guidelines_content, "guidelines"
            )

        if store is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Хранилище базы данных не настроено",
            )
        session_factory = getattr(application.state, "session_factory", None)
        if session_factory is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Хранилище базы данных не настроено",
            )
        try:
            selected = await run_in_threadpool(
                _resolve_upload_selection,
                session_factory,
                ruleset_id,
                ruleset_mode,
                guidelines_filename,
                guidelines_content,
            )
        except (RulesetRegistryError, RulesetResolutionError) as exc:
            return _ruleset_error_response(exc.code, str(exc))
        check = await run_in_threadpool(
            store.create_check,
            thesis_filename,
            thesis_content,
            guidelines_filename,
            guidelines_content,
            thesis_pdf_filename,
            thesis_pdf_content,
            ruleset_id=selected.selector,
        )
        # Строка уже в queued: если Redis недоступен, помечаем её failed,
        # чтобы проверка не осталась навсегда «в очереди», и отвечаем 503.
        try:
            await run_in_threadpool(application.state.enqueuer, str(check.id))
        except Exception as exc:  # noqa: BLE001 — любой сбой постановки = 503
            logger.warning(
                "Не удалось поставить проверку %s в очередь: %s", check.id, exc
            )
            code = getattr(exc, "code", None) or QUEUE_UNAVAILABLE_CODE
            await run_in_threadpool(
                store.mark_enqueue_failed,
                str(check.id),
                str(code or QUEUE_UNAVAILABLE_CODE),
                QUEUE_UNAVAILABLE_MESSAGE,
            )
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=QUEUE_UNAVAILABLE_MESSAGE,
            ) from exc
        return check

    @application.post(
        "/api/v1/extractions",
        response_model=ExtractionResponse,
        status_code=status.HTTP_201_CREATED,
        tags=["Извлечение правил"],
        summary="Загрузить методичку и поставить извлечение правил в очередь",
        responses={
            400: {"model": ErrorResponse, "description": "Файл пуст"},
            413: {
                "model": ErrorResponse,
                "description": f"Размер файла превышает {MAX_FILE_SIZE_MIB} МиБ",
            },
            415: {"model": ErrorResponse, "description": "Неподдерживаемый или некорректный файл"},
            503: {"model": ErrorResponse, "description": "Хранилище или очередь Redis недоступны"},
        },
    )
    async def create_extraction(
        guidelines: Annotated[
            UploadFile,
            File(
                description=(
                    "Методичка в формате DOCX или PDF; "
                    f"не более {MAX_FILE_SIZE_MIB} МиБ"
                )
            ),
        ],
        model: Annotated[
            str | None,
            Form(
                description=(
                    "Необязательное имя модели Ollama для извлечения правил; "
                    "если не задано, воркер берёт OLLAMA_MODEL"
                )
            ),
        ] = None,
    ) -> ExtractionResponse:
        """сохраняет методичку и ставит извлечение правил в очередь со статусом queued"""
        content = await _read_limited(guidelines, "guidelines")
        if guidelines.filename and Path(guidelines.filename).suffix.lower() == ".pdf":
            filename = _validate_pdf(guidelines.filename, content)
        else:
            filename = _validate_docx(guidelines.filename, content, "guidelines")

        if extraction_store is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Хранилище базы данных не настроено",
            )
        extraction = await run_in_threadpool(
            extraction_store.create_extraction, filename, content, model
        )
        # Строка уже в queued: если Redis недоступен, помечаем её failed,
        # чтобы извлечение не осталось навсегда «в очереди», и отвечаем 503.
        try:
            await run_in_threadpool(
                application.state.extraction_enqueuer, str(extraction.id)
            )
        except Exception as exc:  # noqa: BLE001 — любой сбой постановки = 503
            logger.warning(
                "Не удалось поставить извлечение правила %s в очередь: %s",
                extraction.id,
                exc,
            )
            code = getattr(exc, "code", None) or QUEUE_UNAVAILABLE_CODE
            await run_in_threadpool(
                extraction_store.mark_enqueue_failed,
                str(extraction.id),
                str(code or QUEUE_UNAVAILABLE_CODE),
                EXTRACTION_QUEUE_UNAVAILABLE_MESSAGE,
            )
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=EXTRACTION_QUEUE_UNAVAILABLE_MESSAGE,
            ) from exc
        return extraction

    @application.get(
        "/api/v1/extractions/{extraction_id}",
        response_model=ExtractionResponse,
        tags=["Извлечение правил"],
        summary="Получить статус извлечения правил",
        responses={
            404: {"model": ErrorResponse, "description": "Извлечение не найдено"},
            503: {"model": ErrorResponse, "description": "Хранилище базы данных не настроено"},
        },
    )
    async def get_extraction_status(extraction_id: UUID) -> ExtractionResponse:
        """возвращает статус, подпись статуса, этап и ошибки извлечения"""
        if extraction_store is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Хранилище базы данных не настроено",
            )
        extraction = await run_in_threadpool(
            extraction_store.get_extraction, str(extraction_id)
        )
        if extraction is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Извлечение не найдено",
            )
        return extraction

    @application.get(
        "/api/v1/extractions/{extraction_id}/result",
        response_class=FileResponse,
        response_model=None,
        tags=["Извлечение правил"],
        summary="Скачать извлечённые правила",
        responses={
            200: {
                "description": "JSON с извлечёнными правилами и метаданными",
                "content": {"application/json": {"schema": {"type": "string"}}},
            },
            404: {
                "model": ErrorResponse,
                "description": "Извлечение не найдено или результат ещё не готов",
            },
            503: {"model": ErrorResponse, "description": "Хранилище базы данных не настроено"},
        },
    )
    async def download_extraction_result(extraction_id: UUID) -> FileResponse:
        """отдаёт result.json извлечения, пока файла нет — 404"""
        if extraction_store is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Хранилище базы данных не настроено",
            )
        try:
            path, filename = await run_in_threadpool(
                extraction_store.read_result, str(extraction_id)
            )
        except ExtractionNotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Извлечение не найдено",
            ) from exc
        except ExtractionNotReadyError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Результат извлечения ещё не готов",
            ) from exc
        return FileResponse(
            path,
            media_type="application/json; charset=utf-8",
            filename=filename,
            headers={"Cache-Control": "no-store"},
        )

    @application.get(
        "/api/v1/checks/{check_id}",
        response_model=CheckResponse,
        tags=["Проверки"],
        summary="Получить статус проверки",
        responses={
            404: {"model": ErrorResponse, "description": "Проверка не найдена"},
            503: {"model": ErrorResponse, "description": "Хранилище базы данных не настроено"},
        },
    )
    async def get_check_status(check_id: UUID) -> CheckResponse:
        """возвращает стадию, счётчики и готовность результата проверки"""
        if store is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Хранилище базы данных не настроено",
            )
        check = await run_in_threadpool(store.get_check, str(check_id))
        if check is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Проверка не найдена",
            )
        return check

    @application.get(
        "/api/v1/checks/{check_id}/report",
        response_model=dict[str, Any],
        tags=["Проверки"],
        summary="Получить JSON-отчёт проверки",
        responses={
            404: {"model": ErrorResponse, "description": "Проверка не найдена"},
            409: {"model": ErrorResponse, "description": "Результат проверки ещё не готов"},
            503: {"model": ErrorResponse, "description": "Хранилище базы данных не настроено"},
        },
    )
    async def get_check_report(check_id: UUID) -> dict[str, Any]:
        """отдаёт отчёт, сохранённый воркером, без абсолютных путей хранилища"""
        if store is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Хранилище базы данных не настроено",
            )
        try:
            return await run_in_threadpool(store.read_report, str(check_id))
        except CheckNotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Проверка не найдена",
            ) from exc
        except CheckNotReadyError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Результат проверки ещё не готов",
            ) from exc

    @application.get(
        "/api/v1/checks/{check_id}/report.md",
        response_class=Response,
        response_model=None,
        tags=["Проверки"],
        summary="Скачать пользовательский Markdown-отчёт",
        responses={
            200: {
                "description": "Markdown-отчёт для пользователя с примерами и советами",
                "content": {
                    "text/markdown": {
                        "schema": {"type": "string"},
                    }
                },
            },
            404: {"model": ErrorResponse, "description": "Проверка не найдена"},
            409: {"model": ErrorResponse, "description": "Результат проверки ещё не готов"},
            503: {"model": ErrorResponse, "description": "Хранилище базы данных не настроено"},
        },
    )
    async def download_report_markdown(check_id: UUID) -> Response:
        """отдаёт пользовательский отчёт <stem>_report.md без технических id"""
        if store is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Хранилище базы данных не настроено",
            )
        try:
            content = await run_in_threadpool(
                store.read_report_markdown, str(check_id)
            )
            if content is None:
                raise CheckNotReadyError("Пользовательский отчёт недоступен")
            filename = await run_in_threadpool(
                store.report_markdown_download_name, str(check_id)
            )
        except CheckNotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Проверка не найдена",
            ) from exc
        except CheckNotReadyError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Результат проверки ещё не готов",
            ) from exc
        return Response(
            content=content,
            media_type="text/markdown; charset=utf-8",
            headers={
                "Content-Disposition": _attachment_header(filename),
                "Cache-Control": "no-store",
            },
        )

    @application.get(
        "/api/v1/checks/{check_id}/report.pdf",
        response_class=Response,
        response_model=None,
        tags=["Проверки"],
        summary="Скачать пользовательский PDF-отчёт",
        responses={
            200: {
                "description": "PDF-отчёт с проверенными требованиями и замечаниями",
                "content": {
                    PDF_MEDIA_TYPE: {
                        "schema": {"type": "string", "format": "binary"},
                    }
                },
            },
            404: {"model": ErrorResponse, "description": "Проверка не найдена"},
            409: {"model": ErrorResponse, "description": "Результат проверки ещё не готов"},
            503: {"model": ErrorResponse, "description": "Хранилище базы данных не настроено"},
        },
    )
    async def download_report_pdf(check_id: UUID) -> Response:
        """отдаёт пользовательский отчёт <stem>_report.pdf"""
        if store is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Хранилище базы данных не настроено",
            )
        try:
            content = await run_in_threadpool(store.read_report_pdf, str(check_id))
            if content is None:
                raise CheckNotReadyError("Пользовательский PDF-отчёт недоступен")
            filename = await run_in_threadpool(
                store.report_pdf_download_name, str(check_id)
            )
        except CheckNotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Проверка не найдена",
            ) from exc
        except CheckNotReadyError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Результат проверки ещё не готов",
            ) from exc
        return Response(
            content=content,
            media_type=PDF_MEDIA_TYPE,
            headers={
                "Content-Disposition": _attachment_header(filename),
                "Cache-Control": "no-store",
            },
        )

    @application.get(
        "/api/v1/checks/{check_id}/annotated",
        response_class=FileResponse,
        response_model=None,
        tags=["Проверки"],
        summary="Скачать размеченный документ",
        responses={
            200: {
                "description": "Размеченный документ с комментариями или подсветкой",
                "content": {
                    DOCX_MEDIA_TYPE: {
                        "schema": {"type": "string", "format": "binary"}
                    },
                    PDF_MEDIA_TYPE: {
                        "schema": {"type": "string", "format": "binary"}
                    },
                },
            },
            404: {"model": ErrorResponse, "description": "Проверка не найдена"},
            409: {"model": ErrorResponse, "description": "Результат проверки ещё не готов"},
            503: {"model": ErrorResponse, "description": "Хранилище базы данных не настроено"},
        },
    )
    async def download_annotated(check_id: UUID) -> FileResponse:
        """отдаёт размеченный файл из хранилища с именем <stem>_annotated.<ext>"""
        if store is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Хранилище базы данных не настроено",
            )
        try:
            path, filename = await run_in_threadpool(
                store.get_annotated_file, str(check_id)
            )
        except CheckNotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Проверка не найдена",
            ) from exc
        except CheckNotReadyError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Результат проверки ещё не готов",
            ) from exc
        return FileResponse(
            path,
            media_type=_media_type_for(path),
            filename=filename,
        )

    return application


app = create_app()
