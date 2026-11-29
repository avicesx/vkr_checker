"""Сводка замечаний в начале документа: текст и полезная нагрузка.

Сводка состоит из двух блоков:

* «Замечания без точного места: N из M» — находки, которым не нашлось адреса
  (проверки всего документа: поля, объём, формат страницы, или рассинхронизация
  адреса). Их нельзя молча выбросить, поэтому они уходят в начало документа.
* «Не проверено в PDF: N правил» — правила, которые автоматически не
  проверялись: формат не позволяет (например, PDF не хранит разрывы страниц)
  или в документе нечего проверять. Это не находки, подсвечивать их нечем,
  поэтому они живут только списком в сводке.

Способ размещения выбирает ``SummaryMode``:

* ``COMMENT_ON_FIRST`` — комментарий к первому абзацу тела. Текст документа не
  меняется, нумерация страниц не сдвигается, поэтому это режим по умолчанию.
* ``INSERT_BLOCK`` — отдельный абзац-сводка перед первым элементом тела. Видно
  без открытия панели комментариев, но страницы сдвигаются на одну.

Здесь только текст и полезная нагрузка (``SummaryPayload`` с режимом и
строками); вставку комментария или абзаца делает форматный слой. Так сводка
тестируется без DOCX/PDF и одинаково звучит в обоих форматах.

Формат блока непоместившихся находок:

    Замечания без точного места: 2 из 12
    margin — Поля страницы меньше требуемых (стр. 4)
    document_volume — Объём работы превышает норму (стр. ?)

Повторяющиеся записи (одинаковые код, сообщение и страница) схлопываются в
одну строку с пометкой «(×2)»: при массовой ошибке одного вида читать
двадцать одинаковых строк бессмысленно. Счётчик в заголовке при этом остаётся
числом находок, а не строк.

Формат блока непроверенного:

    Не проверено в PDF: 30 правил
    Формат не позволяет: Шрифт текста; Подписи таблиц; …
    В документе нечего проверять: Оглавление; Обязательные разделы; …

Причины и формулировки берутся из ``rule_engine.verification``
(``unchecked_reason``/``unchecked_label``/``unchecked_hint``): отчёт и
аннотация обязаны называть непроверенное одинаково. Если движка рядом нет
(лёгкое окружение), блок просто не строится.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .models import (
    AnnotationOptions,
    AnnotationResult,
    SummaryMode,
    UncheckedRule,
    UnplacedFinding,
    text_value,
)
from .text import rule_name, truncate_comment

__all__ = [
    "FORMAT_LIMIT_LABEL",
    "NO_OBJECTS_LABEL",
    "UNCHECKED_HEADING",
    "UNCHECKED_HEADING_PDF",
    "SummaryLine",
    "SummaryPayload",
    "build_unplaced_summary",
    "collect_unchecked",
    "format_summary_heading",
    "format_summary_line",
    "format_unchecked_block",
    "format_unchecked_heading",
    "summary_from_result",
]

#: Начало блока непроверенного в DOCX и в отчёте.
UNCHECKED_HEADING = "Не проверено автоматически"
#: Начало блока непроверенного в PDF: там причина чаще всего в формате.
UNCHECKED_HEADING_PDF = "Не проверено в PDF"
#: Подзаголовок группы «формат не хранит свойство».
FORMAT_LIMIT_LABEL = "Формат не позволяет"
#: Подзаголовок группы «в документе нечего проверять».
NO_OBJECTS_LABEL = "В документе нечего проверять"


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
    ``findings_total`` — число всех находок прогона. ``unchecked`` — правила,
    которые не проверялись: у них нет адреса, поэтому они попадают только в
    текст сводки. Форматный слой читает ``heading``/``lines``/``text`` и
    размещает их согласно ``mode``. Поле ``text`` заполняет
    ``build_unplaced_summary``: сводка — тоже комментарий, поэтому она
    обрезается до ``max_comment_chars``.
    """

    heading: str
    lines: Tuple[SummaryLine, ...]
    findings_unplaced: int
    findings_total: int
    mode: SummaryMode = SummaryMode.COMMENT_ON_FIRST
    text: str = ""
    unchecked: Tuple[UncheckedRule, ...] = ()
    unchecked_heading: str = ""

    @property
    def has_unplaced(self) -> bool:
        """True, если в сводке есть находки без точного места."""
        return self.findings_unplaced > 0

    @property
    def has_unchecked(self) -> bool:
        """True, если в сводке есть непроверенные правила."""
        return bool(self.unchecked)

    @property
    def has_content(self) -> bool:
        """True, если сводку вообще нужно размещать."""
        return self.has_unplaced or self.has_unchecked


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


def _rules_word(count: int) -> str:
    """Согласование «правило/правила/правил» с числом."""
    remainder = abs(int(count)) % 100
    if 11 <= remainder <= 14:
        return "правил"
    last = remainder % 10
    if last == 1:
        return "правило"
    if 2 <= last <= 4:
        return "правила"
    return "правил"


def format_unchecked_heading(count: int, parse_mode: str = "docx_only") -> str:
    """Заголовок блока непроверенного: «Не проверено [в PDF]: N правил»."""
    mode = text_value(parse_mode).strip().lower()
    prefix = UNCHECKED_HEADING_PDF if mode == "pdf_only" else UNCHECKED_HEADING
    return f"{prefix}: {int(count)} {_rules_word(count)}"


def collect_unchecked(
    assessments: Optional[Iterable[Any]],
    parse_mode: str = "docx_only",
    *,
    rule_names: Optional[Dict[str, str]] = None,
) -> Tuple[UncheckedRule, ...]:
    """Собирает непроверенные правила из ``RuleCheckReport.assessments``.

    Берутся только оценки со статусом ``not_assessed``. Причина
    (``format_limit``/``no_objects``), человеческое название и формулировка
    приходят из ``rule_engine.verification`` — того же источника, что у
    отчёта, чтобы аннотация и отчёт не расходились в словах.

    Незнакомое матрице правило пропускается: придумывать для него текст
    непроверки нельзя (``UnknownRuleEvidenceError`` в движке).
    """
    if not assessments:
        return ()
    try:
        from rule_engine.verification import (
            UnknownRuleEvidenceError,
            unchecked_hint,
            unchecked_label,
            unchecked_reason,
        )
    except Exception:  # pragma: no cover - лёгкое окружение без движка
        return ()

    mode = text_value(parse_mode).strip().lower() or "docx_only"
    entries: List[UncheckedRule] = []
    seen: set[str] = set()
    for assessment in assessments:
        status = text_value(getattr(assessment, "status", "")).strip().lower()
        if status != "not_assessed":
            continue
        rule_id = text_value(getattr(assessment, "rule_id", "")).strip()
        if not rule_id or rule_id in seen:
            continue
        code = text_value(getattr(assessment, "code", "")).strip()
        try:
            reason = unchecked_reason(rule_id, mode, code=code or None)  # type: ignore[arg-type]
            hint = unchecked_hint(rule_id, mode, reason=reason, code=code or None)  # type: ignore[arg-type]
        except (UnknownRuleEvidenceError, ValueError):
            continue
        name = unchecked_label(rule_id, code=code or None)
        if name == rule_id and code:
            name = rule_name(code, rule_names)
        seen.add(rule_id)
        entries.append(
            UncheckedRule(
                rule_id=rule_id,
                name=name,
                reason=reason,
                code=code,
                text=hint.manual_check,
            )
        )
    return tuple(entries)


def format_unchecked_block(
    entries: Iterable[UncheckedRule], parse_mode: str = "docx_only"
) -> str:
    """Текст блока непроверенного: заголовок и две группы причин.

    Названия внутри группы не повторяются: три правила одной проверки в
    комментарии читаются как одна строка. Пустая группа не печатается.
    """
    items = tuple(entries)
    if not items:
        return ""
    lines = [format_unchecked_heading(len(items), parse_mode)]
    for reason, label in (
        ("format_limit", FORMAT_LIMIT_LABEL),
        ("no_objects", NO_OBJECTS_LABEL),
    ):
        names: List[str] = []
        for entry in items:
            if entry.reason != reason:
                continue
            if entry.name and entry.name not in names:
                names.append(entry.name)
        if names:
            lines.append(f"{label}: " + "; ".join(names))
    return "\n".join(lines)


def build_unplaced_summary(
    unplaced: Iterable[UnplacedFinding],
    findings_total: int,
    options: Optional[AnnotationOptions] = None,
    *,
    max_chars: Optional[int] = None,
    unchecked: Iterable[UncheckedRule] = (),
    parse_mode: str = "docx_only",
) -> SummaryPayload:
    """Собирает сводку по ``unplaced``-находкам и непроверенным правилам.

    :param unplaced: находки, которым не нашлось места (в порядке появления).
    :param findings_total: всего находок в прогоне — знаменатель «N из M».
    :param options: параметры аннотации; отсюда ``summary_mode`` и предел длины.
    :param max_chars: явный предел длины текста; по умолчанию
        ``options.max_comment_chars``. При обрезке счётчики в заголовках
        сохраняют количество находок, а ``lines``/``unchecked`` остаются
        полными: форматный слой может построить сводку иначе (например,
        несколькими комментариями), не теряя данные.
    :param unchecked: непроверенные правила (``collect_unchecked``); они
        добавляются вторым блоком и не входят в ``findings_total``.
    :param parse_mode: режим разбора — от него зависит заголовок блока
        непроверенного («в PDF» или «автоматически»).
    :return: полезная нагрузка сводки (текст и режим), без размещения.
    """
    options = options or AnnotationOptions()
    findings = tuple(unplaced)
    unchecked_entries = tuple(unchecked)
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

    unplaced_heading = (
        format_summary_heading(len(findings), int(findings_total)) if findings else ""
    )
    unchecked_heading = (
        format_unchecked_heading(len(unchecked_entries), parse_mode)
        if unchecked_entries
        else ""
    )
    payload = SummaryPayload(
        heading=unplaced_heading or unchecked_heading,
        lines=tuple(merged),
        findings_unplaced=len(findings),
        findings_total=int(findings_total),
        mode=options.summary_mode,
        unchecked=unchecked_entries,
        unchecked_heading=unchecked_heading,
    )
    blocks: List[str] = []
    if findings:
        body = "\n".join(format_summary_line(line) for line in payload.lines)
        blocks.append(f"{unplaced_heading}\n\n{body}")
    if unchecked_entries:
        blocks.append(format_unchecked_block(unchecked_entries, parse_mode))
    if not blocks:
        return payload
    limit = options.max_comment_chars if max_chars is None else int(max_chars)
    return replace(payload, text=truncate_comment("\n\n".join(blocks), limit))


def summary_from_result(
    result: AnnotationResult,
    options: Optional[AnnotationOptions] = None,
) -> Optional[SummaryPayload]:
    """Сводка из готового ``AnnotationResult``; ``None``, если показывать нечего.

    ``options`` нужны, чтобы сохранить выбранный ``summary_mode`` и предел
    длины; без них сводка строится с параметрами по умолчанию.
    """
    payload = build_unplaced_summary(
        result.unplaced,
        result.findings_total,
        options,
        unchecked=result.unchecked,
        parse_mode=result.parse_mode or "docx_only",
    )
    return payload if payload.has_content else None
