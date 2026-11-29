"""Фасад аннотаций для API и воркера: один вызов, без деталей формата.

Сервис не знает ни про python-docx, ни про PyMuPDF: он передаёт пути и
``parsed`` в ``annotation.annotate``, а тот по суффиксу выбирает писателя.
Единственная причина существовать этому модулю — стабильная точка импорта для
слоёв API/воркера, чтобы они не зависели от структуры пакета ``annotation``.
"""
from __future__ import annotations

from typing import Any, Mapping, Optional

from annotation import annotate
from annotation.models import (
    AnnotationError,
    AnnotationOptions,
    AnnotationResult,
    Granularity,
    SummaryMode,
)

__all__ = [
    "AnnotationError",
    "AnnotationOptions",
    "AnnotationResult",
    "Granularity",
    "SummaryMode",
    "annotate_document",
    "options_from_mapping",
]


def annotate_document(
    src_path: str,
    out_path: Optional[str] = None,
    *,
    parsed: Any = None,
    options: Optional[AnnotationOptions] = None,
) -> AnnotationResult:
    """Аннотирует DOCX или PDF и возвращает результат прогона.

    :param src_path: исходный файл; формат выбирается по суффиксу.
    :param out_path: путь копии; по умолчанию ``<имя>.annotated.<суффикс>``.
    :param parsed: ``ParsedDocument`` для PDF (нужен локатору); для DOCX не
        используется.
    :param options: параметры аннотации; ``None`` — значения по умолчанию
        (``TABLE`` + комментарий-сводка на первом абзаце).
    :raises AnnotationError: формат не поддержан или писатель недоступен.
    """
    return annotate(src_path, out_path, parsed=parsed, options=options)


def options_from_mapping(payload: Optional[Mapping[str, Any]]) -> AnnotationOptions:
    """Собирает ``AnnotationOptions`` из словаря запроса, игнорируя лишние ключи.

    API принимает JSON, где гранулярность и режим сводки приходят строками
    (``"table"``, ``"insert_block"``). Словарь с неизвестными ключами не должен
    валить запрос: лишнее отбрасывается, а неверные значения по-прежнему дают
    понятную ``ValueError`` из модели.
    """
    if not payload:
        return AnnotationOptions()
    known = {
        "granularity",
        "summary_mode",
        "author",
        "initials",
        "max_comment_chars",
        "existing_comments",
    }
    return AnnotationOptions(**{key: value for key, value in payload.items() if key in known})
