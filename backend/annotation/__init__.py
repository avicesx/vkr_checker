"""Аннотация документов: общее ядро и точка входа для DOCX и PDF.

Пакет не зависит от формата: группировка, тексты и сводка живут здесь и не
импортируют ни python-docx, ни PyMuPDF. Форматные писатели подключаются
лениво — при первом вызове ``annotate_docx``/``annotate_pdf``, поэтому
``import annotation`` работает в лёгком окружении (воркер, тесты ядра,
песочница без офисных библиотек).

Контракт форматного писателя
----------------------------

Модуль ``annotation.docx_writer`` или ``annotation.pdf_writer`` должен
экспортировать один из вариантов:

* ``get_writer()`` — фабрику, возвращающую писателя;
* ``WRITER`` — готового писателя.

Писатель — объект с методом ``write`` либо вызываемый объект со следующей
сигнатурой::

    write(src_path: str, out_path: str, *, parsed, options: AnnotationOptions)
        -> AnnotationResult

``parsed`` — результат парсера (``ParsedDocument`` для PDF; для DOCX обычно
``None``, локатор открывает документ сам). Писатель обязан вернуть
``AnnotationResult`` с заполненными ``out_path``, ``comments_added``,
``findings_anchored``/``findings_unplaced``/``findings_total``, ``groups``,
``unplaced`` и ``warnings``; инвариант ``anchored + unplaced == total``
проверяет вызывающая сторона и тесты.

Выбор функции по суффиксу делает ``annotate``. Для прямого вызова доступны
``annotate_docx`` и ``annotate_pdf``; в тестах ядра вместо писателя формата
передаётся ``writer=`` — тогда офисные библиотеки не нужны вовсе.
"""
from __future__ import annotations

import importlib
from pathlib import Path
from typing import Any, Optional, Protocol, runtime_checkable

from .models import (
    AnnotationError,
    AnnotationOptions,
    AnnotationResult,
)

__all__ = [
    "FormatWriter",
    "annotate",
    "annotate_docx",
    "annotate_pdf",
    "default_out_path",
    "unsupported_format_message",
]

#: Суффикс → модуль писателя. Пакет не импортирует их до вызова.
_WRITER_MODULES = {
    ".docx": "docx_writer",
    ".pdf": "pdf_writer",
}

#: Подсказки для форматов, которые часто путают с поддерживаемыми.
_FORMAT_HINTS = {
    ".doc": "формат .doc не поддерживается, сконвертируйте файл в .docx",
}


def unsupported_format_message(suffix: str) -> str:
    """Объясняет, почему формат не поддержан, и что делать пользователю.

    Для старого бинарного ``.doc`` одного перечня поддерживаемых суффиксов
    мало: человеку нужен следующий шаг, поэтому сообщение прямо предлагает
    конвертацию в ``.docx``. Остальные суффиксы получают общий перечень.
    """
    hint = _FORMAT_HINTS.get(suffix)
    if hint:
        return hint
    supported = ", ".join(sorted(_WRITER_MODULES))
    return (
        f"формат {suffix or '<без суффикса>'} не поддерживается; "
        f"ожидается один из: {supported}"
    )


@runtime_checkable
class FormatWriter(Protocol):
    """Интерфейс форматного писателя, который реализуют DOCX- и PDF-модули."""

    def write(
        self,
        src_path: str,
        out_path: str,
        *,
        parsed: Any,
        options: AnnotationOptions,
    ) -> AnnotationResult:
        """Пишет аннотированную копию и возвращает результат прогона."""


def annotate(
    src_path: str,
    out_path: Optional[str] = None,
    *,
    parsed: Any = None,
    writer: Any = None,
    options: Optional[AnnotationOptions] = None,
) -> AnnotationResult:
    """Аннотирует документ, выбирая писателя по суффиксу файла.

    :param src_path: исходный ``.docx`` или ``.pdf``.
    :param out_path: путь копии; по умолчанию рядом с исходником добавляется
        ``.annotated`` перед суффиксом.
    :param parsed: результат парсера для PDF (``ParsedDocument``); для DOCX не
        нужен.
    :param writer: явный писатель (подходит для тестов и нестандартных
        сценариев); если не задан, модуль писателя импортируется лениво.
    :param options: параметры аннотации; по умолчанию ``AnnotationOptions()``.
    :return: ``AnnotationResult`` от писателя.
    :raises AnnotationError: формат не поддерживается или писатель недоступен.
    """
    suffix = Path(src_path).suffix.lower()
    if suffix == ".docx":
        return annotate_docx(
            src_path, out_path, parsed=parsed, writer=writer, options=options
        )
    if suffix == ".pdf":
        return annotate_pdf(
            src_path, out_path, parsed=parsed, writer=writer, options=options
        )
    raise AnnotationError(unsupported_format_message(suffix))


def annotate_docx(
    src_path: str,
    out_path: Optional[str] = None,
    *,
    parsed: Any = None,
    writer: Any = None,
    options: Optional[AnnotationOptions] = None,
) -> AnnotationResult:
    """Аннотирует DOCX: комментарии Word в местах нарушений.

    Писатель по умолчанию — ``annotation.docx_writer`` (python-docx). Локатор
    ``annotation.docx_locator`` переводит ``block_id`` в XML-элементы, писатель
    ставит комментарии на все ``w:r`` группы; если в блоке нет текста, берётся
    следующий непустой элемент того же контейнера, иначе находка уходит в
    сводку (``REASON_EMPTY_ANCHOR``).

    :param parsed: не используется DOCX-писателем (документ открывается по
        пути), но принимается, чтобы сигнатура совпадала с ``annotate_pdf``.
    """
    return _annotate_with(".docx", src_path, out_path, parsed, writer, options)


def annotate_pdf(
    src_path: str,
    out_path: Optional[str] = None,
    *,
    parsed: Any = None,
    writer: Any = None,
    options: Optional[AnnotationOptions] = None,
) -> AnnotationResult:
    """Аннотирует PDF: подсветка в местах нарушений, замечания — стикерами.

    Писатель по умолчанию — ``annotation.pdf_writer`` (PyMuPDF). Локатор
    ``annotation.pdf_locator`` строит по ``block_id`` список прямоугольников
    ``(page_index, Rect)``; подсветка красится по строгости, текст берётся из
    ``annotation.text``. Находки без адреса собираются в один стикер на первой
    странице (сводка), чтобы не потеряться.

    :param parsed: ``ParsedDocument`` из ``parser.pdf``; нужен PDF-локатору,
        поэтому для штатного писателя обязателен.
    """
    return _annotate_with(".pdf", src_path, out_path, parsed, writer, options)


def default_out_path(src_path: str) -> str:
    """Путь копии по умолчанию: ``report.docx`` → ``report.annotated.docx``."""
    source = Path(src_path)
    return str(source.with_name(f"{source.stem}.annotated{source.suffix}"))


def _annotate_with(
    suffix: str,
    src_path: str,
    out_path: Optional[str],
    parsed: Any,
    writer: Any,
    options: Optional[AnnotationOptions],
) -> AnnotationResult:
    """Общая обвязка ``annotate_docx``/``annotate_pdf``: писатель и результат."""
    options = options or AnnotationOptions()
    target = str(out_path or default_out_path(src_path))
    active_writer = writer if writer is not None else _load_writer(suffix)
    result = _invoke_writer(active_writer, src_path, target, parsed, options)
    if not isinstance(result, AnnotationResult):
        raise AnnotationError(
            f"писатель {suffix} вернул {type(result).__name__}, ожидается AnnotationResult"
        )
    if not result.out_path:
        result.out_path = target
    return result


def _load_writer(suffix: str) -> Any:
    """Лениво импортирует модуль писателя и достаёт из него писателя."""
    module_name = f"{__name__}.{_WRITER_MODULES[suffix]}"
    try:
        module = importlib.import_module(module_name)
    except ImportError as exc:
        raise AnnotationError(
            f"писатель {module_name} недоступен: {exc}. "
            "Для DOCX нужен python-docx>=1.2, для PDF — PyMuPDF."
        ) from exc
    factory = getattr(module, "get_writer", None)
    if callable(factory):
        return factory()
    candidate = getattr(module, "WRITER", None)
    if candidate is not None and (callable(candidate) or hasattr(candidate, "write")):
        return candidate
    for fallback_name in ("write_document", "annotate", "write"):
        fallback = getattr(module, fallback_name, None)
        if callable(fallback):
            return fallback
    raise AnnotationError(
        f"модуль {module_name} не экспортирует get_writer(), WRITER или функцию записи"
    )


def _invoke_writer(
    writer: Any,
    src_path: str,
    out_path: str,
    parsed: Any,
    options: AnnotationOptions,
) -> Any:
    """Вызывает писателя в едином виде: объект с ``write`` или функция."""
    target = getattr(writer, "write", None)
    if target is None:
        target = writer
    if not callable(target):
        raise AnnotationError(
            f"писатель {type(writer).__name__} не вызываемый и не имеет метода write"
        )
    return target(src_path, out_path, parsed=parsed, options=options)
