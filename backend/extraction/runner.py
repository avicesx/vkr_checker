"""Шаги извлечения правил из методички: разбор, извлечение, проверка, сохранение.

Модуль ничего не знает про БД и RQ: каждый шаг — чистая функция над файлами и
данными, поэтому её удобно проверять по отдельности. Оркестрацию (статусы,
попытки, логи этапов) делает :mod:`app.extraction_jobs`, а обращение к Ollama и
ML-конвейеру — :mod:`extraction.ml_adapter`.

Контракт шагов::

    parse_guidelines(source) -> str            # текст методички
    extract_rules(text, model, base_url) -> dict  # {"ruleset": ..., "extraction": ...}
    validate_ruleset(ruleset) -> dict          # набор, проверенный контрактом 2.2.0
    save_result(path, payload) -> Path         # атомарная запись result.json

Ошибки шагов — подклассы :class:`extraction.errors.ExtractionError` с кодом
каталога ``app.errors``: воркер покажет пользователю русский текст, а
технические подробности оставит в логе.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any

from app.errors import is_encrypted_document

from . import ml_adapter
from .errors import (
    EncryptedGuidelineError,
    GuidelineNotRecognizedError,
    GuidelineParseError,
)

LOGGER = logging.getLogger(__name__)

#: Этапы извлечения — попадают в ``extraction_job.stage`` и в логи.
STAGE_PARSE = "parse_guidelines"
STAGE_EXTRACT = "extract"
STAGE_VALIDATE = "validate"
STAGE_SAVE = "save"

#: Поддерживаемые форматы методичек.
SUPPORTED_SUFFIXES = (".docx", ".pdf")


def parse_guidelines(source_path: Path | str) -> str:
    """Извлекает плоский текст методички (DOCX/PDF) для передачи модели.

    DOCX и PDF разбираются теми же функциями, что и в ML-конвейере
    (``ML/methodic_parser.py``): python-docx и pdfplumber сохраняют заголовки и
    порядок блоков, а pdfplumber заодно убирает колонтитулы и номера страниц.
    Если pdfplumber не установлен, для PDF используется pymupdf, а если нет и
    его — ошибка ``parse_error`` с просьбой доустановить зависимость.
    """
    path = Path(source_path)
    if not path.is_file():
        raise GuidelineParseError(f"Файл методички не найден: {path}")

    suffix = path.suffix.lower()
    if suffix not in SUPPORTED_SUFFIXES:
        raise GuidelineParseError(
            f"Формат методички {suffix or '(без расширения)'} не поддерживается: "
            "нужен DOCX или PDF"
        )
    if suffix == ".docx" and is_encrypted_document(path):
        raise EncryptedGuidelineError(
            "Методичка защищена паролем: снимите защиту и загрузите файл снова"
        )

    try:
        text = _docx_text(path) if suffix == ".docx" else _pdf_text(path)
    except (EncryptedGuidelineError, GuidelineParseError):
        raise
    except Exception as exc:
        raise GuidelineParseError(
            f"Не удалось прочитать методичку {path.name}: {exc}"
        ) from exc

    if not text.strip():
        raise GuidelineNotRecognizedError(
            "В методичке не нашлось текста: возможно, это скан без OCR. "
            "Загрузите документ с текстовым слоем."
        )
    return text


def _docx_text(path: Path) -> str:
    """Текст DOCX через ML-парсер (python-docx: абзацы, заголовки, таблицы)."""
    _require_module("docx", "python-docx")
    parser = ml_adapter.import_ml("methodic_parser")
    return parser.extract_text(str(path))


def _pdf_text(path: Path) -> str:
    """Текст PDF: pdfplumber из ML-парсера, запасной вариант — pymupdf."""
    if importlib.util.find_spec("pdfplumber") is not None:
        parser = ml_adapter.import_ml("methodic_parser")
        return parser.extract_text(str(path))
    if importlib.util.find_spec("pymupdf") is not None:
        return _pdf_text_with_pymupdf(path)
    raise GuidelineParseError(
        "Для чтения PDF нужен пакет pdfplumber (или pymupdf): "
        "установите зависимости из backend/requirements.txt"
    )


def _pdf_text_with_pymupdf(path: Path) -> str:
    """Запасной разбор PDF через pymupdf, когда pdfplumber недоступен."""
    import pymupdf  # noqa: PLC0415 — тяжёлый импорт только для PDF

    with pymupdf.open(path) as document:
        if document.needs_pass:
            raise EncryptedGuidelineError(
                "Методичка-PDF защищена паролем: снимите защиту и загрузите файл снова"
            )
        return "\n\n".join(page.get_text("text") for page in document)


def _require_module(module: str, package: str) -> None:
    """Проверяет зависимость до вызова ML, чтобы не получить ``sys.exit``."""
    if importlib.util.find_spec(module) is None:
        raise GuidelineParseError(
            f"Для чтения методички нужен пакет {package}: "
            "установите зависимости из backend/requirements.txt"
        )


def extract_rules(text: str, *, model: str, base_url: str) -> dict[str, Any]:
    """Извлекает правила из текста через ML-адаптер.

    :returns: ``{"ruleset": dict, "extraction": dict}`` — набор правил и
        служебная статистика ML-конвейера.
    :raises GuidelineNotRecognizedError: модель не вернула ни одного правила.
    :raises ExtractionUnavailableError: Ollama недоступна.
    :raises ExtractionTimeoutError: Ollama не ответила вовремя.
    """
    result = ml_adapter.extract(text, model=model, base_url=base_url)
    ruleset = result.get("ruleset") if isinstance(result, dict) else None
    if not isinstance(ruleset, dict) or not ruleset.get("rules"):
        extraction = (result or {}).get("extraction") or {}
        LOGGER.warning(
            "Модель не вернула правил (чанков %s, статус %s)",
            extraction.get("chunks_count"),
            extraction.get("status"),
            extra={"stage": STAGE_EXTRACT, "status": "failed"},
        )
        raise GuidelineNotRecognizedError(
            "Модель не нашла ни одного правила в методичке. "
            "Проверьте, что в документе есть разделы с требованиями."
        )
    return result


def validate_ruleset(ruleset: dict[str, Any] | None) -> dict[str, Any]:
    """Проверяет набор правил контрактом 2.2.0 и возвращает словарь для записи."""
    if not isinstance(ruleset, dict) or not ruleset.get("rules"):
        raise GuidelineNotRecognizedError("Набор правил пуст — сохранять нечего")
    return ml_adapter.validate_ruleset(ruleset)


def save_result(result_path: Path | str, payload: dict[str, Any]) -> Path:
    """Атомарно пишет ``result.json`` с правами только для владельца."""
    path = Path(result_path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    handle, temporary_name = tempfile.mkstemp(
        prefix=".result-", suffix=".json", dir=path.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    return path


def rules_count(ruleset: dict[str, Any]) -> int:
    """Число правил в проверенном наборе."""
    rules = ruleset.get("rules") if isinstance(ruleset, dict) else None
    return len(rules) if isinstance(rules, list) else 0


def ruleset_id(ruleset: dict[str, Any]) -> str | None:
    """Идентификатор набора правил (``ruleset_id`` контракта 2.2.0)."""
    value = ruleset.get("ruleset_id") if isinstance(ruleset, dict) else None
    return str(value)[:64] if value else None
