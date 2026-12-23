"""PDF-отчёт о проверке для автора работы.

Отчёт строится из того же :class:`ViolationReport`, что JSON и Markdown,
поэтому счётчики, формулировки требований и адреса замечаний не расходятся
между форматами. Кириллица рендерится встроенным в backend шрифтом DejaVu Sans
(см. ``backend/fonts/LICENSE``); системные шрифты не требуются.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from html import escape
from pathlib import Path
from typing import Iterable, Optional

import pymupdf

from .report import ReportCategory, ReportCoverage, Violation, ViolationLocation, ViolationReport
from .titles import category_title, parser_title, rule_title

__all__ = ["FONT_DIR", "render_report_pdf"]

#: Каталог со встроенными TTF-шрифтами (лежит рядом с backend при сборке образа).
FONT_DIR = Path(__file__).resolve().parent.parent / "fonts"

_KIND_SECTIONS = (
    ("error", "Нарушения", "Нарушений с указанием места не найдено."),
    ("warning", "Предупреждения", "Предупреждений с указанием места не найдено."),
    ("advice", "Советы", "Советов с указанием места не найдено."),
)

_SEVERITY_LABELS = {
    "critical": "критическая",
    "high": "высокая",
    "medium": "средняя",
    "low": "низкая",
}

_TYPOGRAPHY_LABELS = {
    "wrong_quotes": "кавычки",
    "wrong_dashes": "тире",
    "multiple_spaces": "лишние пробелы",
    "space_before_punctuation": "пробел перед знаком препинания",
    "missing_nbsp": "неразрывные пробелы",
}

_PARSE_MODE_LABELS = {
    "docx_only": "DOCX",
    "pdf_only": "PDF",
    "docx_pdf": "DOCX и PDF-эталон",
}

_UNCHECKED_KIND_LABELS = {
    "format_limit": "ограничение формата",
    "no_objects": "в документе нет объектов для проверки",
}

_CSS = """
@font-face {
  font-family: "DejaVuReport";
  src: url(DejaVuSans.ttf);
}
@font-face {
  font-family: "DejaVuReport";
  font-weight: bold;
  src: url(DejaVuSans-Bold.ttf);
}
@font-face {
  font-family: "DejaVuReportMono";
  src: url(DejaVuSansMono.ttf);
}
body {
  font-family: "DejaVuReport";
  font-size: 9.3pt;
  line-height: 1.38;
  color: #1d2b38;
}
h1 {
  font-size: 19pt;
  line-height: 1.18;
  color: #12324f;
  margin: 0 0 8pt 0;
}
h2 {
  font-size: 14pt;
  color: #12324f;
  margin: 17pt 0 7pt 0;
  padding-bottom: 3pt;
  border-bottom: 1pt solid #416d8e;
}
h3 {
  font-size: 11.3pt;
  color: #1e4c6d;
  margin: 13pt 0 5pt 0;
}
h4 {
  font-size: 10pt;
  color: #264b66;
  margin: 10pt 0 4pt 0;
}
h1, h2, h3, h4 {
  page-break-after: avoid;
}
.finding, .manual {
  page-break-inside: avoid;
}
p {
  margin: 0 0 4pt 0;
}
.lead {
  color: #4a5d6d;
  font-size: 9.5pt;
  margin-bottom: 9pt;
}
table.meta {
  width: 100%;
  border-collapse: collapse;
  margin: 0 0 10pt 0;
}
table.meta td {
  border-bottom: 0.5pt solid #d4dde5;
  padding: 3.5pt 5pt;
  vertical-align: top;
}
table.meta td.label {
  width: 27%;
  font-weight: bold;
  color: #3f566a;
}
table.counts {
  width: 100%;
  border-collapse: collapse;
  margin: 2pt 0 7pt 0;
}
table.counts th {
  font-size: 8.6pt;
  color: #42586c;
  background-color: #edf2f6;
  padding: 5pt 4pt 3pt 4pt;
  border: 0.6pt solid #cad6df;
  text-align: center;
  font-weight: bold;
}
table.counts td {
  font-size: 16pt;
  font-weight: bold;
  color: #12324f;
  padding: 5pt 4pt 7pt 4pt;
  border: 0.6pt solid #cad6df;
  text-align: center;
}
.muted {
  color: #526574;
  font-size: 8.7pt;
}
.finding {
  margin: 6pt 0 9pt 0;
  padding: 7pt 9pt 8pt 9pt;
  border: 0.6pt solid #c8d5df;
  background-color: #f7f9fb;
}
.finding-title {
  font-weight: bold;
  color: #173a55;
  font-size: 9.8pt;
  margin-bottom: 3pt;
}
.finding-meta {
  color: #586b7b;
  font-size: 8.3pt;
  margin-bottom: 4pt;
}
.kv {
  margin: 2pt 0;
}
.label {
  font-weight: bold;
  color: #2d4559;
}
.mono {
  font-family: "DejaVuReportMono";
  font-size: 8.6pt;
}
.quote {
  margin: 4pt 0;
  padding: 4pt 6pt;
  border-left: 2pt solid #6f90aa;
  background-color: #eef4f8;
  color: #233a4e;
}
.locations {
  margin: 1pt 0 3pt 0;
}
.location {
  margin: 1pt 0 2pt 11pt;
}
.manual {
  margin: 5pt 0 7pt 0;
  padding: 6pt 8pt;
  border-left: 2pt solid #9a7c4d;
  background-color: #faf7f1;
}
.manual-title {
  font-weight: bold;
  color: #493b26;
  margin-bottom: 2pt;
}
.empty {
  color: #586b7b;
  margin: 4pt 0 7pt 0;
}
"""


@dataclass(frozen=True, slots=True)
class _FindingGroup:
    category: ReportCategory
    title: str
    violations: list[Violation]


def render_report_pdf(
    report: ViolationReport,
    *,
    document_filename: Optional[str] = None,
    guidelines_filename: Optional[str] = None,
    profile: Optional[str] = None,
    ruleset_id: Optional[str] = None,
    ruleset_version: Optional[str] = None,
) -> bytes:
    """Возвращает PDF-отчёт для готового :class:`ViolationReport`.

    ``document_filename``, имя методички и сведения о наборе правил в отчёте
    отсутствуют, поэтому их передаёт пайплайн (или вызывающий код). Если
    ``profile`` не задан, в строке профиля показывается ``ruleset_id``.
    """
    html = _build_html(
        report,
        document_filename=document_filename,
        guidelines_filename=guidelines_filename,
        profile=profile,
        ruleset_id=ruleset_id,
        ruleset_version=ruleset_version,
    )
    return _html_to_pdf(html)


def _build_html(
    report: ViolationReport,
    *,
    document_filename: Optional[str],
    guidelines_filename: Optional[str],
    profile: Optional[str],
    ruleset_id: Optional[str],
    ruleset_version: Optional[str],
) -> str:
    violations = _all_violations(report)
    located = [item for item in violations if _is_located(item)]
    unlocated = [item for item in violations if not _is_located(item)]
    parts: list[str] = [
        "<!DOCTYPE html><html lang=\"ru\"><head><meta charset=\"utf-8\">",
        "<title>Отчёт о проверке</title></head><body>",
        "<h1>Отчёт о результатах проверки</h1>",
        (
            "<p class=\"lead\">Сводка и подробные замечания к работе "
            f"«<span class=\"mono\">{_text(document_filename or report.document_name)}</span>».</p>"
        ),
        _render_metadata(
            report,
            document_filename=document_filename,
            guidelines_filename=guidelines_filename,
            profile=profile,
            ruleset_id=ruleset_id,
            ruleset_version=ruleset_version,
        ),
        "<h2>Сводка</h2>",
        _render_summary(report.coverage, report.summary.total_violations),
        (
            "<p class=\"muted\">В ошибки, предупреждения и советы входят "
            "замечания движка правил; замечания парсера показаны в общем "
            "списке находок и учтены в числе всех нарушений.</p>"
        ),
    ]

    number = 1
    for kind, title, empty_text in _KIND_SECTIONS:
        parts.append(f"<h2>{_text(title)}</h2>")
        kind_items = [item for item in located if item.kind == kind]
        if not kind_items:
            parts.append(f"<p class=\"empty\">{_text(empty_text)}</p>")
            continue
        parts.extend(_render_groups(kind_items, number))
        number += len(kind_items)

    parts.append("<h2>Замечания без указания места</h2>")
    if unlocated:
        parts.append(
            "<p class=\"muted\">Эти находки относятся к документу в целом "
            "или не содержат адреса в тексте.</p>"
        )
        parts.extend(_render_groups(unlocated, 1))
    else:
        parts.append(
            "<p class=\"empty\">Замечаний без указания места нет.</p>"
        )

    parts.extend(_render_unchecked(report.coverage))
    parts.append("</body></html>")
    return "".join(parts)


def _render_metadata(
    report: ViolationReport,
    *,
    document_filename: Optional[str],
    guidelines_filename: Optional[str],
    profile: Optional[str],
    ruleset_id: Optional[str],
    ruleset_version: Optional[str],
) -> str:
    rows: list[tuple[str, str]] = [
        ("Файл", document_filename or report.document_name),
        ("Дата формирования", _format_datetime(report.generated_at)),
        ("Методичка", guidelines_filename or "не указана"),
        ("Профиль / набор правил", profile or ruleset_id or "не указан"),
    ]
    if profile and ruleset_id and ruleset_id != profile:
        rows.append(("Идентификатор набора правил", ruleset_id))
    rows.extend(
        [
            ("Версия набора правил", ruleset_version or "не указана"),
            (
                "Режим разбора",
                _PARSE_MODE_LABELS.get(
                    report.parse_mode, report.parse_mode or "не указан"
                ),
            ),
        ]
    )
    cells = "".join(
        "<tr><td class=\"label\">"
        f"{_text(label)}</td><td class=\"mono\">{_text(value)}</td></tr>"
        for label, value in rows
    )
    return f"<table class=\"meta\">{cells}</table>"


def _render_summary(coverage: ReportCoverage, total: int) -> str:
    cards = (
        ("Ошибки", coverage.errors),
        ("Предупреждения", coverage.warnings),
        ("Советы", coverage.advice),
        ("Не проверено", coverage.unchecked),
    )
    header = "".join(f"<th>{_text(label)}</th>" for label, _ in cards)
    values = "".join(f"<td>{value}</td>" for _, value in cards)
    return (
        "<table class=\"counts\">"
        f"<tr>{header}</tr><tr>{values}</tr></table>"
        f"<p><span class=\"label\">Всего нарушений:</span> {total}. "
        f"<span class=\"label\">Замечаний движка правил:</span> {coverage.rule_findings}; "
        f"<span class=\"label\">замечаний парсера:</span> {coverage.parser_findings}. "
        f"<span class=\"label\">Проверено правил:</span> {coverage.rules_assessed}, "
        f"выполнено: {coverage.passed}, не оценено: {coverage.not_assessed}.</p>"
    )


def _render_groups(violations: list[Violation], start_number: int) -> list[str]:
    parts: list[str] = []
    number = start_number
    for group in _group_violations(violations):
        parts.append(f"<h3>{_text(category_title(group.category))}</h3>")
        parts.append(f"<h4>{_text(group.title)}</h4>")
        for violation in group.violations:
            parts.append(_render_violation(violation, number))
            number += 1
    return parts


def _render_violation(violation: Violation, number: int) -> str:
    title = _violation_title(violation)
    severity = _SEVERITY_LABELS.get(str(getattr(violation.severity, "value", violation.severity)), "")
    meta = [f"Нарушение {number}", f"критичность: {severity}"]
    parts = [
        "<div class=\"finding\">",
        f"<div class=\"finding-title\">{number}. {_text(title)}</div>",
        f"<div class=\"finding-meta mono\">{_text(' · '.join(meta))}</div>",
        _kv("Формулировка требования", violation.description),
    ]
    if (violation.expected_text or "").strip():
        parts.append(_kv("Ожидаемо", violation.expected_text))
    found = _found_text(violation)
    if found:
        parts.append(_kv("Найдено", found))
    if (violation.quote or "").strip():
        parts.append(
            "<div class=\"quote\"><span class=\"label\">Цитата из методички.</span> "
            f"{_rich(violation.quote)}</div>"
        )
    if violation.count > 1 or violation.occurrences > 1:
        quantity = f"Нарушений: {violation.count}"
        if violation.occurrences > 1:
            quantity += f"; дефектных фрагментов: {violation.occurrences}"
        parts.append(f"<div class=\"finding-meta\">{_text(quantity)}</div>")
    locations = _locations(violation)
    concrete = [location for location in locations if _location_has_details(location)]
    if concrete:
        parts.append("<div class=\"kv\"><span class=\"label\">Место.</span></div>")
        parts.append("<div class=\"locations\">")
        for location in concrete:
            parts.append(
                f"<div class=\"location\">• {_rich(_format_location(location))}</div>"
            )
        parts.append("</div>")
    if (violation.recommendation or "").strip():
        parts.append(_kv("Рекомендация", violation.recommendation))
    parts.append("</div>")
    return "".join(parts)


def _render_unchecked(coverage: ReportCoverage) -> list[str]:
    rules = list(coverage.unchecked_rules)
    parts = ["<h2>Непроверенные пункты</h2>"]
    count = coverage.unchecked
    if not rules:
        parts.append(
            "<p class=\"empty\">Все правила удалось проверить автоматически.</p>"
        )
        return parts
    parts.append(
        f"<p>Не проверено автоматически: {count} "
        f"{_plural(count, 'пункт', 'пункта', 'пунктов')}.</p>"
    )
    for rule in rules:
        title = rule_title(code=getattr(rule, "code", None), rule_id=rule.rule_id)
        reason_kind = getattr(rule.reason_kind, "value", rule.reason_kind)
        parts.append("<div class=\"manual\">")
        parts.append(f"<div class=\"manual-title\">{_text(title)}</div>")
        parts.append(
            f"<div class=\"kv\">{_rich(getattr(rule, 'reason', '') or 'Проверьте требование вручную.')}</div>"
        )
        label = _UNCHECKED_KIND_LABELS.get(str(reason_kind))
        if label:
            parts.append(
                "<div class=\"finding-meta\">"
                f"Причина: {_text(label)}</div>"
            )
        parts.append("</div>")
    return parts


def _all_violations(report: ViolationReport) -> list[Violation]:
    return [violation for group in report.groups for violation in group.violations]


def _violation_title(violation: Violation) -> str:
    if violation.source == "rule_engine":
        return rule_title(
            code=violation.code,
            rule_id=violation.rule_id,
            requirement=violation.expected_text or violation.description,
        )
    return parser_title(violation.id, violation.description)


def _group_violations(violations: Iterable[Violation]) -> list[_FindingGroup]:
    groups: dict[tuple[ReportCategory, str], _FindingGroup] = {}
    order: list[tuple[ReportCategory, str]] = []
    for violation in violations:
        title = _violation_title(violation)
        identity = (violation.category, title)
        group = groups.get(identity)
        if group is None:
            group = _FindingGroup(category=violation.category, title=title, violations=[])
            groups[identity] = group
            order.append(identity)
        group.violations.append(violation)
    return [groups[identity] for identity in order]


def _found_text(violation: Violation) -> str:
    parts: list[str] = []
    if (violation.found_text or "").strip():
        parts.append(violation.found_text.strip())
    summary: list[str] = []
    for key, value in violation.found.items():
        if isinstance(value, int) and value > 0:
            summary.append(f"{_TYPOGRAPHY_LABELS.get(key, key)}: {value}")
    if summary:
        parts.append("(" + ", ".join(summary) + ")")
    return " ".join(parts)


def _locations(violation: Violation) -> list[ViolationLocation]:
    result: list[ViolationLocation] = []
    for location in [violation.location, *violation.locations]:
        if location not in result:
            result.append(location)
    return result


def _location_has_details(location: ViolationLocation) -> bool:
    return bool(
        location.section_idx is not None
        or location.page_start is not None
        or location.page_end is not None
        or (location.text_excerpt or "").strip()
    )


def _is_located(violation: Violation) -> bool:
    return any(_location_has_details(location) for location in _locations(violation))


def _format_location(location: ViolationLocation) -> str:
    parts: list[str] = []
    if location.page_start is not None:
        if location.page_end is not None and location.page_end != location.page_start:
            parts.append(f"стр. {location.page_start}–{location.page_end}")
        else:
            parts.append(f"стр. {location.page_start}")
    elif location.page_end is not None:
        parts.append(f"стр. до {location.page_end}")
    if location.section_idx is not None:
        parts.append(f"раздел № {location.section_idx + 1}")
    if (location.text_excerpt or "").strip():
        parts.append(f"«{location.text_excerpt.strip()}»")
    return ", ".join(parts) or "весь документ"


def _format_datetime(value: datetime) -> str:
    return value.isoformat(timespec="seconds") if value.tzinfo else value.isoformat()


def _plural(count: int, one: str, few: str, many: str) -> str:
    if count % 10 == 1 and count % 100 != 11:
        return one
    if 2 <= count % 10 <= 4 and not 12 <= count % 100 <= 14:
        return few
    return many


def _kv(label: str, value: Optional[str]) -> str:
    return (
        f"<p class=\"kv\"><span class=\"label\">{_text(label)}.</span> "
        f"{_rich(value)}</p>"
    )


def _text(value: object) -> str:
    return escape(str(value or ""), quote=True)


def _rich(value: Optional[str]) -> str:
    """Экранирует текст и сохраняет переносы строк исходного документа."""
    return _text(value).replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br/>")


def _html_to_pdf(html: str) -> bytes:
    font_dir = FONT_DIR
    for filename in (
        "DejaVuSans.ttf",
        "DejaVuSans-Bold.ttf",
        "DejaVuSansMono.ttf",
    ):
        if not (font_dir / filename).is_file():
            raise RuntimeError(
                f"Не найден встроенный шрифт PDF-отчёта: {font_dir / filename}"
            )
    archive = pymupdf.Archive(str(font_dir))
    story = pymupdf.Story(html=html, user_css=_CSS, archive=archive)

    page = pymupdf.paper_rect("a4")
    where = page + (43, 45, -43, -48)

    def rectfn(_rect_num: int, _filled: object):
        return page, where, None

    result = story.write_with_links(rectfn)
    if isinstance(result, bytes):
        return result
    if isinstance(result, pymupdf.Document):
        try:
            # Story кладёт в документ полные TTF; для письма-отчёта достаточно
            # используемых глиф. Сжатие и сабсетинг заметно уменьшают файл.
            result.subset_fonts()
            return result.tobytes(garbage=4, deflate=True)
        finally:
            result.close()
    # Совместимость с версиями, где возвращается поток байтов.
    if hasattr(result, "tobytes"):
        return result.tobytes()
    return bytes(result)
