"""Ошибки очереди проверок: коды, понятные сообщения и классификация.

Модуль — единственный каталог кодов ошибок проверки. Для каждого кода
заданы русское сообщение (его видит пользователь) и «что делать дальше»;
технические подробности исключений остаются в логах и в API не попадают.

Модуль не зависит от пайплайна на уровне импорта: ``services.check_pipeline``
сам импортирует ``app.statuses``/``app.errors``, поэтому классы разбора и
конвертации подгружаются лениво, а санитайзер путей — при первом обращении.
"""

from __future__ import annotations

import errno
import logging
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path

LOGGER = logging.getLogger(__name__)

#: Код ошибки, когда проверку не удалось поставить в Redis.
QUEUE_UNAVAILABLE_CODE = "queue_unavailable"

#: Понятный пользователю текст недоступности очереди (отдаётся в HTTP 503).
QUEUE_UNAVAILABLE_MESSAGE = (
    "Очередь обработки временно недоступна: сервис Redis не отвечает. "
    "Проверка не поставлена в очередь — попробуйте отправить её позже."
)

#: Текст недоступности очереди для извлечения правил: та же причина, но
#: сообщение говорит про извлечение, а не про проверку.
EXTRACTION_QUEUE_UNAVAILABLE_MESSAGE = (
    "Не удалось поставить извлечение правил в очередь. "
    "Сервис очереди недоступен, повторите позже."
)

#: Что делать пользователю, если очередь извлечений недоступна.
EXTRACTION_QUEUE_UNAVAILABLE_NEXT_STEP = (
    "Повторите запрос через минуту; если ошибка повторится, "
    "сообщите администратору."
)


@dataclass(frozen=True, slots=True)
class ErrorSpec:
    """Описание ошибки: код, текст для пользователя и следующий шаг."""

    code: str
    message: str
    next_step: str
    retryable: bool = False


#: Каталог ошибок проверки. Сообщения — законченные русские фразы без
#: технических деталей: исключения и пути остаются только в логах.
ERROR_SPECS: dict[str, ErrorSpec] = {
    "parse_error": ErrorSpec(
        code="parse_error",
        message=(
            "Не удалось разобрать документ. Проверьте, что файл открывается "
            "в Word или LibreOffice, и загрузите его снова."
        ),
        next_step=(
            "Откройте документ в Word или LibreOffice, сохраните его заново "
            "и повторите загрузку."
        ),
    ),
    "corrupted_docx": ErrorSpec(
        code="corrupted_docx",
        message="Файл повреждён или это не .docx. Пересохраните документ и загрузите снова.",
        next_step=(
            "Откройте файл в Word или LibreOffice и сохраните его в формате "
            ".docx, затем загрузите новую копию."
        ),
    ),
    "encrypted_docx": ErrorSpec(
        code="encrypted_docx",
        message=(
            "Документ защищён паролем, поэтому проверка невозможна. "
            "Снимите пароль и загрузите файл снова."
        ),
        next_step=(
            "Откройте документ в Word, снимите пароль (Файл → Сведения → "
            "Защита документа) и сохраните копию без пароля."
        ),
    ),
    "corrupted_pdf": ErrorSpec(
        code="corrupted_pdf",
        message=(
            "PDF повреждён или не является корректным PDF. Пересохраните "
            "документ в PDF и загрузите снова."
        ),
        next_step=(
            "Откройте PDF в программе просмотра и сохраните его заново либо "
            "экспортируйте документ в PDF повторно."
        ),
    ),
    "conversion_error": ErrorSpec(
        code="conversion_error",
        message=(
            "Не удалось сконвертировать документ (.doc/.odt). "
            "Пересохраните файл в .docx и загрузите снова."
        ),
        next_step=(
            "Откройте файл в Word или LibreOffice и сохраните его в формате "
            ".docx, затем загрузите новую копию."
        ),
    ),
    "timeout": ErrorSpec(
        code="timeout",
        message=(
            "Проверка заняла слишком много времени и была остановлена. "
            "Попробуйте отправить документ ещё раз; если ошибка повторится — "
            "уменьшите размер файла или обратитесь к администратору."
        ),
        next_step=(
            "Повторите проверку позже. Если документ очень большой, разделите "
            "его на части или уменьшите размер файла."
        ),
        retryable=True,
    ),
    "storage_error": ErrorSpec(
        code="storage_error",
        message=(
            "Не удалось сохранить результаты проверки. Попробуйте ещё раз "
            "немного позже."
        ),
        next_step=(
            "Повторите проверку через несколько минут; если ошибка "
            "повторится, обратитесь к администратору."
        ),
        retryable=True,
    ),
    "queue_unavailable": ErrorSpec(
        code=QUEUE_UNAVAILABLE_CODE,
        message=QUEUE_UNAVAILABLE_MESSAGE,
        next_step="Подождите несколько минут и отправьте проверку снова.",
        retryable=True,
    ),
    "unsupported_format": ErrorSpec(
        code="unsupported_format",
        message=(
            "Этот формат файла не поддерживается. Загрузите документ в "
            "формате .docx, .doc, .odt или .pdf."
        ),
        next_step=(
            "Сохраните работу в .docx (или .doc/.odt/.pdf) и загрузите файл "
            "снова."
        ),
    ),
    "ruleset_error": ErrorSpec(
        code="ruleset_error",
        message=(
            "Не удалось загрузить набор правил проверки. Обратитесь к "
            "администратору."
        ),
        next_step="Сообщите администратору код ошибки ruleset_error.",
        retryable=True,
    ),
    "ruleset_not_selected": ErrorSpec(
        code="ruleset_not_selected",
        message=(
            "Для проверки не выбран набор правил. Выберите методичку с "
            "подтверждённым набором правил или явно включите базовые правила."
        ),
        next_step=(
            "Загрузите проверку с подтверждённой методичкой или явно выберите "
            "режим базовых правил."
        ),
    ),
    "ruleset_not_ready": ErrorSpec(
        code="ruleset_not_ready",
        message=(
            "Для выбранной методички пока нет подтверждённого набора правил. "
            "Дождитесь проверки извлечённых правил или явно выберите базовые правила."
        ),
        next_step=(
            "Проверьте статус набора правил у администратора или повторите "
            "загрузку с явно выбранными базовыми правилами."
        ),
    ),
    "ruleset_not_found": ErrorSpec(
        code="ruleset_not_found",
        message="Выбранный набор правил не найден в реестре.",
        next_step="Выберите доступный набор правил или загрузите проверку снова.",
    ),
    "ruleset_unknown": ErrorSpec(
        code="ruleset_unknown",
        message="Указанный набор правил неизвестен.",
        next_step="Проверьте имя профиля или идентификатор набора правил.",
    ),
    "ruleset_invalid_selection": ErrorSpec(
        code="ruleset_invalid_selection",
        message="Некорректно указан режим или идентификатор набора правил.",
        next_step="Передайте один понятный селектор: base, профиль, db-<id> или auto.",
    ),
    "ruleset_compilation_failed": ErrorSpec(
        code="ruleset_compilation_failed",
        message="Сохранённый набор правил не удалось подготовить к проверке.",
        next_step="Сообщите администратору код ошибки ruleset_compilation_failed.",
    ),
    "guideline_not_found": ErrorSpec(
        code="guideline_not_found",
        message="Методичка не найдена в реестре.",
        next_step="Загрузите методичку заново или обратитесь к администратору.",
    ),
    "guideline_not_recognized": ErrorSpec(
        code="guideline_not_recognized",
        message=(
            "Методичку не удалось распознать: не найден ни один раздел с "
            "правилами. Проверьте файл и загрузите методичку снова."
        ),
        next_step=(
            "Убедитесь, что в документе есть разделы с требованиями к "
            "оформлению; при необходимости загрузите другую методичку."
        ),
    ),
    "extraction_unavailable": ErrorSpec(
        code="extraction_unavailable",
        message=(
            "Сервис извлечения правил временно недоступен. Попробуйте "
            "повторить извлечение немного позже."
        ),
        next_step=(
            "Подождите несколько минут и повторите извлечение; если ошибка "
            "повторится, обратитесь к администратору."
        ),
        retryable=True,
    ),
    "report_error": ErrorSpec(
        code="report_error",
        message=(
            "Не удалось собрать отчёт о проверке. Попробуйте отправить "
            "документ ещё раз."
        ),
        next_step="Повторите проверку позже; если ошибка повторится, обратитесь к администратору.",
        retryable=True,
    ),
    "annotation_error": ErrorSpec(
        code="annotation_error",
        message=(
            "Не удалось подготовить размеченный документ. Попробуйте "
            "отправить документ ещё раз."
        ),
        next_step="Повторите проверку позже; если ошибка повторится, обратитесь к администратору.",
        retryable=True,
    ),
    "internal_error": ErrorSpec(
        code="internal_error",
        message=(
            "Не удалось выполнить проверку из-за внутренней ошибки. "
            "Попробуйте ещё раз или обратитесь к администратору."
        ),
        next_step="Повторите проверку позже; если ошибка повторится, обратитесь к администратору.",
        retryable=True,
    ),
    "pipeline_unavailable": ErrorSpec(
        code="pipeline_unavailable",
        message=(
            "Сервис проверки временно недоступен. Попробуйте отправить "
            "документ ещё раз позже."
        ),
        next_step="Подождите несколько минут и повторите проверку.",
        retryable=True,
    ),
}

#: Код по умолчанию для неизвестной ошибки.
DEFAULT_ERROR_CODE = "internal_error"

#: Сигнатура OLE compound file: так выглядят зашифрованные OOXML-документы.
_CFB_SIGNATURE = bytes.fromhex("d0cf11e0a1b11ae1")

#: Маркер зашифрованного OOXML внутри OLE-контейнера (UTF-16LE и ASCII).
_ENCRYPTED_PACKAGE_MARKERS = (
    b"EncryptedPackage",
    "EncryptedPackage".encode("utf-16-le"),
)

#: Коды ошибок файловой системы, при которых виновато хранилище, а не документ.
_STORAGE_ERRNOS = frozenset(
    value
    for value in (
        getattr(errno, "ENOSPC", None),
        getattr(errno, "EACCES", None),
        getattr(errno, "EROFS", None),
        getattr(errno, "EDQUOT", None),
    )
    if value is not None
)

#: Резервное выражение для путей, если санитайзер пайплайна недоступен.
_WINDOWS_PATH_RE = re.compile(r"[A-Za-z]:\\\\[^\s'\"]+")
_POSIX_PATH_RE = re.compile(r"(?<![\w.])/(?:[^\s/'\"/]+/)*[^\s/'\"/]+")


class OwnershipLostError(RuntimeError):
    """Исполнитель потерял право писать результат проверки.

    Номер попытки из ``app.jobs.start_attempt`` — это fencing-токен: пока
    строка остаётся в ``processing`` с тем же ``attempts``, исполнитель
    владеет задачей. Повторная выдача (после таймаута или из RQ) увеличивает
    ``attempts``, после чего старый исполнитель обязан прекратить работу и не
    трогать находки и артефакты нового владельца.
    """


class QueueUnavailableError(RuntimeError):
    """Очередь Redis недоступна: задачу не удалось поставить в RQ."""

    code = QUEUE_UNAVAILABLE_CODE
    error_message = QUEUE_UNAVAILABLE_MESSAGE


class CheckNotFoundError(LookupError):
    """Записи ``upload_check`` с таким идентификатором нет."""


def error_spec(code: str | None) -> ErrorSpec:
    """Возвращает описание ошибки по коду, для неизвестного — ``internal_error``."""
    key = str(code or "").strip()
    return ERROR_SPECS.get(key) or ERROR_SPECS[DEFAULT_ERROR_CODE]


def error_message(code: str | None) -> str:
    """Русское сообщение ошибки по коду (без технических подробностей)."""
    return error_spec(code).message


def error_next_step(code: str | None) -> str:
    """Что пользователю делать дальше при этой ошибке."""
    return error_spec(code).next_step


def extraction_error_next_step(code: str | None) -> str:
    """Следующий шаг для ошибки извлечения правил.

    Код ``queue_unavailable`` общий с проверками, но для извлечения
    формулировки говорят про извлечение, поэтому очередь извлечений даёт
    свой текст, а остальные коды берут общий каталог.
    """
    if str(code or "").strip() == QUEUE_UNAVAILABLE_CODE:
        return EXTRACTION_QUEUE_UNAVAILABLE_NEXT_STEP
    return error_next_step(code)


def error_retryable(code: str | None) -> bool:
    """Можно ли повторить операцию после этой ошибки.

    ``True`` — временный сбой (таймаут, недоступность очереди или сервиса,
    сбой хранилища), повтор осмыслен. ``False`` — проблема в самом документе:
    без его исправления повтор ничего не изменит.
    """
    return error_spec(code).retryable


def is_encrypted_document(path: str | Path) -> bool:
    """Проверяет, что OOXML-документ зашифрован паролем.

    Незашифрованный ``.docx`` — это ZIP-архив, а зашифрованный Word хранит
    внутри OLE-контейнера поток ``EncryptedPackage``. Чтение ограничено
    размером файла (загрузка и так ограничена 100 МиБ).
    """
    try:
        with open(path, "rb") as handle:
            if handle.read(len(_CFB_SIGNATURE)) != _CFB_SIGNATURE:
                return False
            handle.seek(0)
            payload = handle.read()
    except OSError:
        return False
    return any(marker in payload for marker in _ENCRYPTED_PACKAGE_MARKERS)


def classify_exception(
    exc: BaseException,
    *,
    source_suffix: str | None = None,
) -> ErrorSpec:
    """Сопоставляет исключение разбора с кодом и понятным сообщением.

    Технические подробности исключения сюда не попадают — они пишутся в лог
    вызывающей стороны. ``source_suffix`` уточняет природу файла: битый ZIP
    для ``.pdf`` — это повреждённый PDF, а не DOCX.

    Парсер часто оборачивает исходную ошибку в ``DocumentParsingError``
    (сохраняя её в ``__cause__``): тогда код выбирается по первопричине,
    иначе любая проблема пакета выглядела бы одинаковым ``parse_error``.
    """
    suffix = str(source_suffix or "").lower()
    spec = _classify_single(exc, suffix)
    if spec.code != "parse_error":
        return spec

    cause = exc.__cause__ or exc.__context__
    for _ in range(3):
        if cause is None or cause is exc:
            break
        cause_spec = _classify_single(cause, suffix)
        if cause_spec.code not in ("parse_error", "internal_error"):
            return cause_spec
        cause = cause.__cause__ or cause.__context__
    return spec


def _classify_single(exc: BaseException, suffix: str) -> ErrorSpec:
    """Классифицирует одно исключение без разворачивания цепочки причин."""

    if isinstance(exc, (TimeoutError,)):
        return ERROR_SPECS["timeout"]
    if _is_job_timeout(exc):
        return ERROR_SPECS["timeout"]
    if _is_conversion_error(exc):
        return ERROR_SPECS["conversion_error"]

    if isinstance(exc, (zipfile.BadZipFile, zipfile.LargeZipFile)):
        return ERROR_SPECS["corrupted_pdf" if suffix == ".pdf" else "corrupted_docx"]

    module = type(exc).__module__ or ""
    if "fitz" in module or "pymupdf" in module:
        return ERROR_SPECS["corrupted_pdf"]

    if _is_storage_error(exc):
        return ERROR_SPECS["storage_error"]

    if suffix == ".pdf":
        # Ошибки PDF-парсера и защиты паролем пользователю объясняются одинаково:
        # файл нужно пересохранить/снять пароль и загрузить заново.
        return ERROR_SPECS["corrupted_pdf"]

    if _is_document_parsing_error(exc):
        return ERROR_SPECS["parse_error"]

    if isinstance(exc, (ValueError, KeyError, EOFError)):
        # ``zipfile``/``python-docx`` так сообщают о неполном пакете OOXML.
        return ERROR_SPECS["corrupted_docx"]

    return ERROR_SPECS["parse_error"]


def failure_details(exc: BaseException) -> tuple[str, str]:
    """Возвращает код и человеческий текст ошибки для терминального ``failed``.

    В ``error_message`` никогда не попадают ``str(exc)`` и трейсбек: только
    явный человеческий ``error_message`` исключения (если он есть) или текст
    каталога для кода. Технические подробности пишет в лог вызывающая сторона
    вместе с ``check_id``.
    """
    code = getattr(exc, "error_code", None) or getattr(exc, "code", None)
    if not code:
        code = "pipeline_unavailable" if isinstance(exc, ImportError) else "internal_error"
    resolved_code = str(code)
    explicit_message = getattr(exc, "error_message", None)
    if explicit_message:
        return resolved_code, str(explicit_message)
    return resolved_code, error_message(resolved_code)


def sanitize_failure_message(
    message: str,
    *,
    source=None,
    storage_dir=None,
) -> str:
    """Убирает абсолютные и внутренние пути из текста ошибки для API.

    Основную работу делает санитайзер пайплайна (он знает про каталоги
    хранилища); если модуль недоступен, используется локальное резервное
    правило, оставляющее только имя файла.
    """
    try:
        from services.check_pipeline import sanitize_error_message

        return sanitize_error_message(
            message,
            source=source,
            storage_dir=storage_dir,
        )
    except Exception:  # pragma: no cover - защита от сбоя импорта пайплайна
        LOGGER.debug("Санитайзер пайплайна недоступен", exc_info=True)
        value = " ".join(str(message or "").split())
        if not value:
            return error_message(DEFAULT_ERROR_CODE)
        value = _WINDOWS_PATH_RE.sub(lambda match: _basename(match.group(0)), value)
        value = _POSIX_PATH_RE.sub(lambda match: _basename(match.group(0)), value)
        return " ".join(value.split())


def _basename(path: str) -> str:
    """Возвращает последний сегмент пути, сохраняя понятное имя файла."""
    return re.split(r"[\\/]", path.rstrip("\\/"))[-1]


def _is_job_timeout(exc: BaseException) -> bool:
    """Таймаут задания RQ приходит из ``rq.timeouts`` и не наследует TimeoutError."""
    try:
        from rq.timeouts import JobTimeoutException
    except Exception:  # pragma: no cover - rq обязателен только для воркера
        return False
    return isinstance(exc, JobTimeoutException)


def _is_conversion_error(exc: BaseException) -> bool:
    try:
        from services.document_parsing import DocumentConversionError
    except Exception:  # pragma: no cover - защита от сбоя импорта пайплайна
        return False
    return isinstance(exc, DocumentConversionError)


def _is_document_parsing_error(exc: BaseException) -> bool:
    try:
        from services.document_parsing import DocumentParsingError
    except Exception:  # pragma: no cover - защита от сбоя импорта пайплайна
        return False
    return isinstance(exc, DocumentParsingError)


def _is_storage_error(exc: BaseException) -> bool:
    """Ошибки записи/чтения хранилища: нет места, прав или диск только для чтения."""
    if isinstance(exc, PermissionError):
        return True
    return isinstance(exc, OSError) and exc.errno in _STORAGE_ERRNOS
