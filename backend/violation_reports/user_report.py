"""Пользовательский Markdown-отчёт для автора работы.

Отчёт отвечает на три вопроса: что найдено, где именно и что с этим делать.
Технические коды правил, идентификаторы блоков и внутренние пометки в текст не
попадают — вместо них используются человеческие названия из
:mod:`violation_reports.titles`. Однотипные находки одного правила сводятся в
один пункт, поэтому 87 нарушений шрифта в таблицах дают один абзац, а не 87.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Optional, Sequence

from .report import (
    ReportCategory,
    ReportCoverage,
    Violation,
    ViolationLocation,
    ViolationReport,
    _plural,
)
from .titles import category_title, clean_text, parser_title, rule_title

_DOCUMENT_WIDE_CODES = frozenset({"margin", "document_volume", "bibliography_count"})
"""требования, которые проверяются для документа целиком, а не для места в тексте"""

_KIND_RANK = {"error": 0, "warning": 1, "advice": 2}
_KIND_LABELS = {"error": "ошибок", "warning": "предупреждений", "advice": "советов"}
_CATEGORY_ORDER = (
    ReportCategory.REVIEW_ARTIFACTS,
    ReportCategory.DOCUMENT_INTEGRITY,
    ReportCategory.FORMATTING,
    ReportCategory.STRUCTURE,
    ReportCategory.PAGE_LAYOUT,
    ReportCategory.FIGURES,
    ReportCategory.CAPTIONS,
    ReportCategory.BIBLIOGRAPHY,
)
_DOCUMENT_SECTION_TITLE = "Замечания ко всему документу"
_MANUAL_SECTION_TITLE = "Что проверить руками"
_START_SECTION_TITLE = "С чего начать"
_MAX_START_ITEMS = 3
_TYPOGRAPHY_CODE = "microtypography"
_TYPOGRAPHY_LABELS = {
    "wrong_quotes": "кавычки",
    "wrong_dashes": "тире",
    "multiple_spaces": "лишние пробелы",
    "space_before_punctuation": "пробел перед знаком препинания",
    "missing_nbsp": "неразрывные пробелы",
}
_MAX_PLACES = 6
_MAX_EXAMPLES = 2
_MAX_VARIANTS = 2
_MAX_VARIANT_LENGTH = 90
_MAX_EXCERPT_LENGTH = 120
_MAX_TITLE_DETAIL = 48
_SKIPPED_EXCERPTS = ("предыдущий номер", "секция ")


@dataclass
class _Item:
    """Один пункт отчёта: правило движка или вид находки парсера."""

    key: str
    category: ReportCategory
    title: str
    kind: str
    count: int
    violations: list[Violation] = field(default_factory=list)

    @property
    def is_document_level(self) -> bool:
        """Все ли адреса пункта указывают на документ целиком."""
        return all(_is_document_level(item) for item in self.violations)


def render_user_markdown(report: ViolationReport) -> str:
    """Собирает пользовательский Markdown по готовому отчёту о нарушениях."""
    items = _collect_items(report)
    approximate_pages = _pages_are_approximate(report)
    lines: list[str] = [
        f"# Проверка документа «{_document_label(report.document_name)}»",
        "",
        _intro_line(items, report.coverage),
        "",
    ]
    document_items = [item for item in items if item.is_document_level]
    if document_items:
        lines.extend(
            _item_section(
                f"## {_DOCUMENT_SECTION_TITLE}", document_items, approximate_pages
            )
        )
    lines.extend(_start_section(items))
    by_category: dict[ReportCategory, list[_Item]] = defaultdict(list)
    for item in items:
        if not item.is_document_level:
            by_category[item.category].append(item)
    for category in _CATEGORY_ORDER:
        category_items = by_category.get(category)
        if category_items:
            lines.extend(
                _item_section(
                    f"## {category_title(category)}", category_items, approximate_pages
                )
            )
    lines.extend(_manual_section(report, items))
    return "\n".join(lines).rstrip() + "\n"


def _collect_items(report: ViolationReport) -> list[_Item]:
    """Сводит находки отчёта в пункты по правилу или виду находки парсера."""
    items: dict[tuple[str, ReportCategory], _Item] = {}
    order: list[tuple[str, ReportCategory]] = []
    for group in report.groups:
        for violation in group.violations:
            key = _item_key(violation)
            identity = (key, violation.category)
            item = items.get(identity)
            if item is None:
                item = _Item(
                    key=key,
                    category=violation.category,
                    title=_item_title(violation),
                    kind=violation.kind,
                    count=0,
                )
                items[identity] = item
                order.append(identity)
            item.count += violation.count
            item.violations.append(violation)
            if _KIND_RANK.get(violation.kind, 3) < _KIND_RANK.get(item.kind, 3):
                item.kind = violation.kind
    result = [items[identity] for identity in order]
    for category in {item.category for item in result}:
        _disambiguate_titles([item for item in result if item.category is category])
    return result


def _item_key(violation: Violation) -> str:
    """Ключ группировки: правило движка или префикс находки парсера."""
    if violation.source == "rule_engine":
        return violation.rule_id or violation.id
    return violation.id.split(":", 1)[0]


def _item_title(violation: Violation) -> str:
    """Человеческое название пункта без технических идентификаторов."""
    if violation.source == "rule_engine":
        return rule_title(
            code=violation.code,
            rule_id=violation.rule_id,
            requirement=violation.expected_text or violation.description,
        )
    return parser_title(violation.id, violation.description)


def _disambiguate_titles(items: list[_Item]) -> None:
    """Уточняет совпавшие названия, чтобы пункты внутри раздела различались.

    Разные правила одного кода описывают разные объекты проверки; название
    дополняется требованием правила, а не номером правила.
    """
    counts: dict[str, int] = defaultdict(int)
    for item in items:
        counts[item.title] += 1
    for item in items:
        if counts[item.title] < 2:
            continue
        detail = _title_detail(item)
        if detail and detail.lower() != item.title.lower():
            item.title = f"{item.title} — {detail}"


def _title_detail(item: _Item) -> str:
    """Короткое уточнение названия из требования или описания находки."""
    for violation in item.violations:
        source = violation.expected_text or violation.description
        text = clean_text(source)
        if not text:
            continue
        if len(text) <= _MAX_TITLE_DETAIL:
            return text
        return _truncate(text, _MAX_TITLE_DETAIL).rstrip(" .")
    return ""


def _intro_line(items: Sequence[_Item], coverage: ReportCoverage) -> str:
    """Вводная строка: сколько замечаний движка и сколько нашёл парсер.

    Число в заголовке совпадает со счётчиком проверки в интерфейсе, потому что
    берётся из ``coverage`` (только вердикт нормоконтроля). Аномалии парсера
    перечисляются отдельной фразой: они не входят в типы замечаний движка.
    """
    total = coverage.rule_findings
    parser_findings = sum(
        item.count for item in items if item.violations[0].source != "rule_engine"
    )
    tail = ""
    if parser_findings:
        tail = (
            " Отдельно — "
            f"{parser_findings} "
            f"{_plural(parser_findings, 'замечание', 'замечания', 'замечаний')} "
            "парсера к документу."
        )
    if total == 0:
        head = "Замечаний не найдено."
        return head + tail
    parts: list[str] = []
    for kind, number in (
        ("error", coverage.errors),
        ("warning", coverage.warnings),
        ("advice", coverage.advice),
    ):
        if not number:
            continue
        label = _KIND_LABELS[kind]
        if not parts:
            label = label[0].upper() + label[1:]
        parts.append(f"{label} — {number}")
    head = (
        f"Найдено {total} "
        f"{_plural(total, 'замечание', 'замечания', 'замечаний')}"
    )
    if parts:
        head = f"{head}. {', '.join(parts)}"
    return f"{head}.{tail}"


def _start_section(items: Sequence[_Item]) -> list[str]:
    """Блок «С чего начать»: три пункта по важности и по количеству."""
    if not items:
        return []
    ranked = sorted(
        items, key=lambda item: (_KIND_RANK.get(item.kind, 3), -item.count)
    )
    top = ranked[:_MAX_START_ITEMS]
    lines = [f"## {_START_SECTION_TITLE}", ""]
    for index, item in enumerate(top, 1):
        count = (
            f"Найдено {item.count} "
            f"{_plural(item.count, 'замечание', 'замечания', 'замечаний')}."
        )
        line = f"{index}. **{item.title}**. {count}"
        action = _recommendation(item)
        if action:
            line = f"{line} Что сделать — {action}."
        lines.append(line)
    lines.append("")
    return lines


def _item_section(
    title: str, items: Sequence[_Item], approximate_pages: bool
) -> list[str]:
    """Раздел отчёта с пунктами по правилам."""
    ordered = sorted(
        items, key=lambda item: (_KIND_RANK.get(item.kind, 3), -item.count)
    )
    lines = [title, ""]
    for item in ordered:
        lines.append(f"### {item.title}")
        lines.append("")
        lines.append(_item_paragraph(item, approximate_pages))
        lines.append("")
    return lines


def _item_paragraph(item: _Item, approximate_pages: bool) -> str:
    """Один абзац пункта: сколько найдено, что обнаружено, где и что делать."""
    parts = [
        f"Найдено {item.count} "
        f"{_plural(item.count, 'замечание', 'замечания', 'замечаний')}."
    ]
    discovered = (
        _engine_comparison(item)
        if item.violations[0].source == "rule_engine"
        else _parser_statement(item)
    )
    if discovered:
        parts.append(discovered)
    parts.extend(_examples(item))
    if not item.is_document_level:
        places = _places(item, approximate_pages)
        if places:
            parts.append(places)
    action = _recommendation(item)
    if action:
        parts.append(f"Что сделать — {action}.")
    return " ".join(parts)


def _engine_comparison(item: _Item) -> Optional[str]:
    """Строка «Обнаружено — …, требуется — …» по требованию правила."""
    found = _typography_found(item) or _variants(
        [violation.found_text for violation in item.violations]
    )
    expected = _variants(
        [violation.expected_text for violation in item.violations]
    )
    if found and expected:
        return f"Обнаружено — {found}, требуется — {expected}."
    if found:
        return f"Обнаружено — {found}."
    if expected:
        return f"Требуется — {expected}."
    return None


def _typography_found(item: _Item) -> Optional[str]:
    """Сводка подтипов микротипографики: found_text здесь перечисляет фрагменты."""
    totals: dict[str, int] = {}
    for violation in item.violations:
        if violation.code != _TYPOGRAPHY_CODE or not violation.found:
            continue
        for key, value in violation.found.items():
            if isinstance(value, int) and value > 0:
                totals[key] = totals.get(key, 0) + value
    if not totals:
        return None
    order = [key for key in _TYPOGRAPHY_LABELS if key in totals]
    order.extend(sorted(key for key in totals if key not in _TYPOGRAPHY_LABELS))
    return ", ".join(
        f"{_TYPOGRAPHY_LABELS.get(key, key)} {totals[key]}" for key in order
    )


def _parser_statement(item: _Item) -> Optional[str]:
    """Описание единичной находки парсера: требование правила к ней не относится.

    У серии однотипных находок описание относится к одной из них, поэтому при
    нескольких случаях строка не печатается — предмет проверки называет заголовок.
    """
    if item.count != 1:
        return None
    for violation in item.violations:
        text = clean_text(violation.description)
        if text:
            return f"{text}."
    return None


def _variants(values: Sequence[Optional[str]]) -> Optional[str]:
    """Перечисляет различающиеся значения правила без служебных подробностей."""
    unique: list[str] = []
    for value in values:
        text = clean_text(value)
        if text and text not in unique:
            unique.append(text)
    if not unique:
        return None
    if any(len(text) > _MAX_VARIANT_LENGTH for text in unique):
        return None
    shown = unique[:_MAX_VARIANTS]
    result = ", ".join(shown)
    if len(unique) > _MAX_VARIANTS:
        result = f"{result} и другие"
    return result


def _examples(item: _Item) -> list[str]:
    """До двух примеров из текста документа с цитатой."""
    excerpts: list[str] = []
    for violation in item.violations:
        for location in _locations(violation):
            text = clean_text(location.text_excerpt)
            if len(text) < 4 or text.lower().startswith(_SKIPPED_EXCERPTS):
                continue
            if text in excerpts:
                continue
            excerpts.append(_truncate(text, _MAX_EXCERPT_LENGTH))
            if len(excerpts) >= _MAX_EXAMPLES:
                break
        if len(excerpts) >= _MAX_EXAMPLES:
            break
    labels = ("Пример", "Ещё пример")
    return [
        f"{labels[index] if index < len(labels) else 'Пример'} — «{text}»."
        for index, text in enumerate(excerpts)
    ]


def _places(item: _Item, approximate_pages: bool) -> Optional[str]:
    """Строка с номерами страниц: без точной пагинации они примерные."""
    pages: list[int] = []
    for violation in item.violations:
        for location in _locations(violation):
            page = location.page_start
            if page and page not in pages:
                pages.append(page)
    if not pages:
        return None
    pages.sort()
    shown = pages[:_MAX_PLACES]
    prefix = "Места — примерно стр. " if approximate_pages else "Места — стр. "
    text = prefix + ", ".join(str(page) for page in shown)
    if len(pages) > _MAX_PLACES:
        text = f"{text} и ещё {len(pages) - _MAX_PLACES}"
    return f"{text}."


def _recommendation(item: _Item) -> str:
    """Что сделать по пункту, без завершающей точки."""
    for violation in item.violations:
        text = clean_text(violation.recommendation)
        if text:
            return text
    return ""


def _manual_section(report: ViolationReport, items: Sequence[_Item]) -> list[str]:
    """Блок «Что проверить руками»: правила без находок и без автоматической проверки.

    Сначала идут правила, которые не удалось проверить из-за пределов формата,
    затем правила без нужных объектов разбора: пользователю важно видеть оба
    списка, иначе часть требований останется вне его внимания.

    Одно правило даёт несколько проверок: часть подтверждается, часть остаётся
    непроверенной. Если по правилу есть находки, оно уже описано в основном
    разделе, и повторять его здесь нельзя — иначе одно требование выглядит и
    найденным, и непроверенным.
    """
    covered_ids, covered_titles = _covered_rules(report, items)
    entries: list[tuple[str, str]] = []
    seen: set[str] = set()
    for rule in report.coverage.unchecked_rules:
        title = rule_title(getattr(rule, "code", None), rule.rule_id)
        if title in seen or _rule_is_covered(rule, title, covered_ids, covered_titles):
            continue
        seen.add(title)
        entries.append((title, clean_text(getattr(rule, "reason", ""))))
    for rule in report.coverage.not_assessed_rules:
        title = rule_title(getattr(rule, "code", None), rule.rule_id)
        if title in seen or _rule_is_covered(rule, title, covered_ids, covered_titles):
            continue
        seen.add(title)
        entries.append((title, clean_text(getattr(rule, "observed_text", ""))))
    if not entries:
        return []
    count = len(entries)
    lines = [
        f"## {_MANUAL_SECTION_TITLE}",
        "",
        (
            f"Автоматическая проверка не охватила {count} "
            f"{_plural(count, 'правило', 'правила', 'правил')}."
        ),
        "",
    ]
    for title, reason in entries:
        if reason:
            lines.append(f"- {title} — {reason.rstrip('.')}")
        else:
            lines.append(f"- {title} — проверьте требование вручную")
    lines.append("")
    return lines


def _covered_rules(
    report: ViolationReport, items: Sequence[_Item]
) -> tuple[set[str], set[str]]:
    """Что уже показано в основном разделе: правила и их названия."""
    titles = {item.title for item in items}
    ids: set[str] = set()
    for group in report.groups:
        for violation in group.violations:
            if violation.rule_id:
                ids.add(violation.rule_id)
            ids.add(_item_key(violation))
    return ids, titles


def _rule_is_covered(
    rule: object,
    title: str,
    covered_ids: set[str],
    covered_titles: set[str],
) -> bool:
    """Есть ли по этому правилу находки в основном разделе."""
    rule_id = getattr(rule, "rule_id", None)
    if rule_id and rule_id in covered_ids:
        return True
    return title in covered_titles


def _locations(violation: Violation) -> list[ViolationLocation]:
    """Все адреса записи: основной и полный список группы без повторов."""
    result: list[ViolationLocation] = []
    for location in [violation.location, *violation.locations]:
        if location not in result:
            result.append(location)
    return result


def _is_document_level(violation: Violation) -> bool:
    """Относится ли находка ко всему документу, а не к конкретному месту.

    Поля страниц, объём работы и число источников проверяются для документа
    целиком, но адрес получают по ближайшей секции или списку литературы.
    Поэтому кроме документных адресов учитывается код требования.
    """
    if violation.source == "rule_engine" and violation.code in _DOCUMENT_WIDE_CODES:
        return True
    return all(
        location.scope == "document" and location.page_start is None
        for location in _locations(violation)
    )


def _pages_are_approximate(report: ViolationReport) -> bool:
    """Страницы примерные, пока пагинацию не подтвердил эталонный PDF.

    Признак берётся из источника пагинации, а не из режима разбора: в docx_pdf
    литеральная сверка может не сойтись, и страницы тогда взяты из геометрии
    PDF, то есть такие же примерные, как в docx_only.
    """
    source = getattr(report.coverage, "pagination_source", "unknown")
    if source and source != "unknown":
        return source != "pdf_exact"
    return _parse_mode(report) == "docx_only"


def _parse_mode(report: ViolationReport) -> str:
    """Режим разбора: у отчёта он дублируется в покрытии для старых клиентов."""
    return report.parse_mode or report.coverage.parse_mode or "docx_only"


def _document_label(document_name: str) -> str:
    """Читаемое имя документа без расширения и подчёркиваний."""
    name = (document_name or "").replace("\\", "/").rsplit("/", 1)[-1]
    if "." in name:
        name = name.rsplit(".", 1)[0]
    label = clean_text(name.replace("_", " "))
    return label or "без названия"


def _truncate(text: str, limit: int) -> str:
    """Обрезает текст по границе слова и ставит многоточие."""
    if len(text) <= limit:
        return text
    cut = text[: limit - 1]
    space = cut.rfind(" ")
    if space > limit // 2:
        cut = cut[:space]
    return f"{cut.rstrip(' ,;:.—–-')}…"
