"""Сводка замечаний без точного места: текст и полезная нагрузка.

Находки, которым не нашлось адреса (проверки всего документа: поля, объём,
формат страницы, или рассинхронизация адреса), нельзя молча выбросить: они
уходят в начало документа. Способ размещения выбирает ``SummaryMode``:

* ``COMMENT_ON_FIRST`` — комментарий к первому абзацу тела. Текст документа не
  меняется, нумерация страниц не сдвигается, поэтому это режим по умолчанию.
* ``INSERT_BLOCK`` — отдельный абзац-сводка перед первым элементом тела. Видно
  без открытия панели комментариев, но страницы сдвигаются на одну.

Здесь только текст и полезная нагрузка (``SummaryPayload`` с режимом и
строками); вставку комментария или абзаца делает форматный слой. Так сводка
тестируется без DOCX/PDF и одинаково звучит в обоих форматах.

Формат:

    Замечания без точного места: 2 из 12
    margin — Поля страницы меньше требуемых (стр. 4)
    document_volume — Объём работы превышает норму (стр. ?)

Повторяющиеся записи (одинаковые код, сообщение и страница) схлопываются в
одну строку с пометкой «(×2)»: при массовой ошибке одного вида читать
двадцать одинаковых строк бессмысленно. Счётчик в заголовке при этом остаётся
числом находок, а не строк.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Dict, Iterable, List, Optional, Tuple

from .models import (
    AnnotationOptions,
    AnnotationResult,
    SummaryMode,
    UnplacedFinding,
    text_value,
)
from .text import truncate_comment

__all__ = [
    "SummaryLine",
    "SummaryPayload",
    "build_unplaced_summary",
    "format_summary_heading",
    "format_summary_line",
    "summary_from_result",
]


@dataclass(frozen=True)
class SummaryLine:
    """Одна строка сводки: «код — сообщение (стр. N)» и счётчик повторов."""

    code: str
    message: str
    page: Optional[int] = None
    reason: str = ""
    count: int = 1


@dataclass(frozen=True)
class SummaryPayload:
    """Готовая сводка: заголовок, строки, режим размещения и готовый текст.

    ``findings_unplaced`` — число находок в сводке (с повторами),
    ``findings_total`` — число всех находок прогона. Форматный слой читает
    ``heading``/``lines``/``text`` и размещает их согласно ``mode``. Поле
    ``text`` заполняет ``build_unplaced_summary``: сводка — тоже комментарий,
    поэтому она обрезается до ``max_comment_chars``.
    """

    heading: str
    lines: Tuple[SummaryLine, ...]
    findings_unplaced: int
    findings_total: int
    mode: SummaryMode = SummaryMode.COMMENT_ON_FIRST
    text: str = ""

    @property
    def has_unplaced(self) -> bool:
        """True, если сводку вообще нужно размещать."""
        return self.findings_unplaced > 0


def format_summary_heading(unplaced_count: int, total: int) -> str:
    """Заголовок «Замечания без точного места: N из M»."""
    return f"Замечания без точного места: {int(unplaced_count)} из {int(total)}"


def format_summary_line(line: SummaryLine) -> str:
    """Строка «код — сообщение (стр. N)», при повторах «… (×2)»."""
    code = line.code or "?"
    message = " ".join(line.message.split()) or "без сообщения"
    page = f"стр. {line.page}" if line.page is not None else "стр. ?"
    suffix = f" (×{line.count})" if line.count > 1 else ""
    return f"{code} — {message} ({page}){suffix}"


def build_unplaced_summary(
    unplaced: Iterable[UnplacedFinding],
    findings_total: int,
    options: Optional[AnnotationOptions] = None,
    *,
    max_chars: Optional[int] = None,
) -> SummaryPayload:
    """Собирает сводку по ``unplaced``-находкам.

    :param unplaced: находки, которым не нашлось места (в порядке появления).
    :param findings_total: всего находок в прогоне — знаменатель «N из M».
    :param options: параметры аннотации; отсюда ``summary_mode`` и предел длины.
    :param max_chars: явный предел длины текста; по умолчанию
        ``options.max_comment_chars``. При обрезке счётчик в заголовке сохраняет
        количество находок, а ``lines`` остаются полными: форматный слой может
        построить сводку иначе (например, несколькими комментариями), не теряя
        данные.
    :return: полезная нагрузка сводки (текст и режим), без размещения.
    """
    options = options or AnnotationOptions()
    findings = tuple(unplaced)
    merged: List[SummaryLine] = []
    index: Dict[Tuple[str, str, Optional[int]], int] = {}
    for finding in findings:
        code = text_value(finding.code).strip()
        message = text_value(finding.message).strip()
        key = (code, " ".join(message.split()), finding.page)
        position = index.get(key)
        if position is None:
            index[key] = len(merged)
            merged.append(
                SummaryLine(
                    code=code,
                    message=message,
                    page=finding.page,
                    reason=text_value(finding.reason),
                )
            )
            continue
        previous = merged[position]
        merged[position] = replace(previous, count=previous.count + 1)
    heading = format_summary_heading(len(findings), int(findings_total))
    payload = SummaryPayload(
        heading=heading,
        lines=tuple(merged),
        findings_unplaced=len(findings),
        findings_total=int(findings_total),
        mode=options.summary_mode,
    )
    if not payload.has_unplaced:
        return payload
    body = "\n".join(format_summary_line(line) for line in payload.lines)
    limit = options.max_comment_chars if max_chars is None else int(max_chars)
    return replace(payload, text=truncate_comment(f"{heading}\n\n{body}", limit))


def summary_from_result(
    result: AnnotationResult,
    options: Optional[AnnotationOptions] = None,
) -> Optional[SummaryPayload]:
    """Сводка из готового ``AnnotationResult``; ``None``, если терять нечего.

    ``options`` нужны, чтобы сохранить выбранный ``summary_mode`` и предел
    длины; без них сводка строится с параметрами по умолчанию.
    """
    payload = build_unplaced_summary(result.unplaced, result.findings_total, options)
    return payload if payload.has_unplaced else None
