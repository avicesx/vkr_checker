"""Человеческие названия замечаний и очистка текста для пользовательского отчёта.

Названия нужны, чтобы в готовом Markdown не появлялись технические коды правил
(``font_table_cells``, ``p_00001``): пользователь видит предмет проверки
(«Шрифт текста»), а не идентификатор. Названия сгруппированы по коду контракта
(``RULE_TITLES``), по известным правилам профиля (``RULE_ID_TITLES``) и по
префиксам находок парсера (``PARSER_TITLES``). Если названия нет, остаётся
очищенный текст требования методички — он всегда человеческий.
"""

from __future__ import annotations

import re
from typing import Optional

RULE_TITLES: dict[str, str] = {
    "font": "Шрифт текста",
    "indent": "Отступ первой строки",
    "line_spacing": "Межстрочный интервал",
    "alignment": "Выравнивание абзацев",
    "margin": "Поля страницы",
    "page_format": "Формат страницы",
    "page_number_position": "Нумерация страниц",
    "widow_control": "Висячие строки",
    "heading_levels": "Уровни заголовков",
    "heading_numbering": "Нумерация разделов",
    "heading_format": "Оформление заголовков",
    "keep_next": "Заголовок и следующий абзац",
    "heading_page_break": "Разрыв страницы перед разделом",
    "required_sections": "Обязательные разделы",
    "toc": "Оглавление",
    "document_volume": "Объём работы",
    "microtypography": "Кавычки, тире и пробелы",
    "equation_numbering": "Нумерация формул",
    "bibliography_count": "Число источников",
    "bibliography_order": "Порядок нумерации источников",
    "bibliography_recency": "Свежесть источников",
    "bibliography_link": "Соответствие записи источнику",
    "bibliography_cited": "Источники без ссылок в тексте",
    "bibliography_format": "Оформление библиографической записи",
    "caption_numbering": "Нумерация подписей",
    "caption_format": "Оформление подписей",
    "caption_reference": "Ссылки на рисунки и таблицы",
    "caption_placement": "Положение подписи",
    "inline_reference_format": "Внутритекстовые ссылки",
    "table_layout": "Границы таблиц",
    "table_continuation": "Перенос таблиц",
    "table_header_format": "Шапка таблицы",
    "list_format": "Оформление перечислений",
    "heading_hyphenation": "Переносы в заголовках",
    "appendix_order": "Приложения",
    "title_page_content": "Титульный лист",
    "figure_after_reference": "Рисунок после ссылки",
    "table_after_reference": "Таблица после ссылки",
    "formula_placement": "Размещение формул",
    "footnote_numbering": "Нумерация сносок",
    "source_note_figure": "Источник под рисунком",
    "source_note_table": "Источник под таблицей",
    "table_units": "Единицы измерения в таблицах",
    "formula_line_break": "Перенос формул",
    "figure_spacing": "Отбивки у рисунков",
    "citation_required": "Ссылка после цитаты",
    "source_label": "Подпись источника",
    "number_format": "Десятичные числа",
    "paragraph_style": "Стиль абзаца",
}
"""Названия по коду контракта: 49 кодов из ``RULES_CONTRACT.md``."""

RULE_ID_TITLES: dict[str, str] = {
    "alignment_body": "Выравнивание основного текста",
    "alignment_captions": "Выравнивание подписей",
    "alignment_table_cells": "Выравнивание в таблицах",
    "font_body_text": "Шрифт основного текста",
    "font_table_cells": "Шрифт в таблицах",
    "heading_alignment": "Выравнивание заголовков",
    "heading_format_text": "Оформление заголовков",
    "heading_hyphenation_default": "Переносы в заголовках",
    "heading_numbering_chapters": "Нумерация разделов",
    "heading_page_break_subsection": "Разрыв страницы перед параграфом",
    "inline_reference_format_body": "Внутритекстовые ссылки в тексте",
    "inline_reference_format_figure": "Внутритекстовые ссылки на рисунки",
    "inline_reference_format_table": "Внутритекстовые ссылки на таблицы",
    "list_format_default": "Оформление перечислений",
    "microtypography_nbsp": "Неразрывные пробелы",
    "microtypography_prose": "Кавычки, тире и пробелы",
    "page_margins": "Поля страницы",
    "required_sections_chapters": "Состав и число глав",
    "toc": "Состав оглавления",
    "toc_format_default": "Оформление оглавления",
    "caption_format_figures": "Оформление подписей рисунков",
    "caption_format_tables": "Оформление подписей таблиц",
    "caption_numbering_figures": "Нумерация подписей рисунков",
    "caption_numbering_tables": "Нумерация подписей таблиц",
    "caption_placement_figure": "Положение подписи рисунка",
    "caption_placement_table": "Положение подписи таблицы",
    "bibliography_format_dot_dash": "Оформление библиографической записи",
    "table_layout_borders": "Границы таблиц",
}
"""Уточнения по идентификаторам правил: отличается объект проверки, а не код."""

PARSER_TITLES: dict[str, str] = {
    "track-change": "Непринятые правки",
    "comment": "Комментарии в документе",
    "empty-paragraphs": "Пустые абзацы",
    "hidden-text": "Скрытый текст",
    "embedded-object": "Внедрённые объекты",
    "broken-field": "Некорректные поля",
    "shaded-background": "Заливка фона",
    "non-black-text": "Цвет текста",
    "toc-page-number": "Номера страниц в оглавлении",
    "uncaptioned-visual": "Иллюстрации без подписи",
    "caption-without-visual": "Подписи без иллюстрации",
    "unreferenced-figure": "Рисунки без ссылки в тексте",
    "unreferenced-table": "Таблицы без ссылки в тексте",
    "figure-numbering": "Нумерация подписей рисунков",
    "table-numbering": "Нумерация подписей таблиц",
    "pdf-docx-mismatch": "Расхождения между DOCX и PDF",
}
"""Названия находок парсера: ключ — часть идентификатора до первого двоеточия."""

CATEGORY_TITLES: dict[str, str] = {
    "formatting": "Оформление",
    "structure": "Структура документа",
    "review_artifacts": "Артефакты рецензирования",
    "document_integrity": "Целостность документа",
    "figures": "Рисунки и иллюстрации",
    "page_layout": "Разметка страниц",
    "bibliography": "Список литературы и ссылки на источники",
    "captions": "Подписи рисунков и таблиц",
}
"""Заголовки разделов отчёта по категориям."""

FALLBACK_TITLE = "Требование методички"

_TECHNICAL_CHARS = re.compile(r"[`*_]")
_SPACE_COLON = re.compile(r"\s*:\s*(?![/\d])")
_SPACE_DASH = re.compile(r"\s+[—–]\s+")
_SPACE_HYPHEN = re.compile(r"\s+-\s+")
_SPACES = re.compile(r"\s+")
_DOUBLE_COMMA = re.compile(r"\s*,\s*,+")
_COMMA_BEFORE_STOP = re.compile(r",\s*([.;!?…])")
_SPACE_BEFORE_STOP = re.compile(r"\s+([,.;!?…])")
_OPEN_QUOTE_SPACE = re.compile(r"«\s+")
_CLOSE_QUOTE_SPACE = re.compile(r"\s+»")
_QUOTED = re.compile(r"«[^»]*»")


def clean_text(value: Optional[str]) -> str:
    """Приводит текст правила к виду без скобок, двоеточий и лишних пробелов.

    Скобки раскрываются в запятую: содержание пояснения сохраняется, а сама
    скобка как знак из готового отчёта уходит. Двоеточие заменяется длинным
    тире, кроме адресов и времени, где оно несёт смысл. Текст внутри «кавычек»
    не переписывается: там стоят дословные обозначения вроде «1)», и трогать
    их нельзя.
    """
    if not value:
        return ""
    text = "".join(_clean_chunk(chunk) for chunk in _split_quoted(value))
    text = _SPACES.sub(" ", text)
    text = _DOUBLE_COMMA.sub(",", text)
    text = _DOUBLE_COMMA.sub(",", text)
    text = _COMMA_BEFORE_STOP.sub(r"\1", text)
    text = _SPACE_BEFORE_STOP.sub(r"\1", text)
    text = _OPEN_QUOTE_SPACE.sub("«", text)
    text = _CLOSE_QUOTE_SPACE.sub("»", text)
    return text.strip(" ,;:.—–-")


def _split_quoted(value: str) -> list[str]:
    """Делит текст на фрагменты вне «кавычек» и на кавычки с содержимым."""
    chunks: list[str] = []
    position = 0
    for match in _QUOTED.finditer(value):
        chunks.append(value[position : match.start()])
        chunks.append(match.group(0))
        position = match.end()
    chunks.append(value[position:])
    return chunks


def _clean_chunk(chunk: str) -> str:
    """Очищает фрагмент текста, не заходя внутрь кавычек."""
    if chunk.startswith("«") and chunk.endswith("»"):
        return _SPACES.sub(" ", chunk)
    text = chunk.replace("(", ", ").replace(")", " ")
    text = _TECHNICAL_CHARS.sub(" ", text)
    text = _SPACE_COLON.sub(" — ", text)
    text = _SPACE_DASH.sub(" — ", text)
    text = _SPACE_HYPHEN.sub(" — ", text)
    return text


def rule_title(
    code: Optional[str] = None,
    rule_id: Optional[str] = None,
    requirement: Optional[str] = None,
) -> str:
    """Возвращает название замечания движка правил по коду, правилу или требованию."""
    if rule_id and rule_id in RULE_ID_TITLES:
        return RULE_ID_TITLES[rule_id]
    if code and code in RULE_TITLES:
        return RULE_TITLES[code]
    if rule_id:
        prefix = _rule_prefix(rule_id)
        if prefix and prefix in RULE_TITLES:
            return RULE_TITLES[prefix]
    fallback = clean_text(requirement)
    if fallback:
        return _as_sentence(fallback)
    return FALLBACK_TITLE


def parser_title(finding_id: str, description: Optional[str] = None) -> str:
    """Возвращает название находки парсера по префиксу идентификатора."""
    prefix = (finding_id or "").split(":", 1)[0]
    if prefix in PARSER_TITLES:
        return PARSER_TITLES[prefix]
    fallback = clean_text(description)
    if fallback:
        return _as_sentence(fallback)
    return FALLBACK_TITLE


def category_title(category: object) -> str:
    """Возвращает заголовок раздела отчёта для категории или её значения."""
    value = getattr(category, "value", category)
    return CATEGORY_TITLES.get(str(value), FALLBACK_TITLE)


def _rule_prefix(rule_id: str) -> str:
    """Ищет самый длинный код контракта в начале идентификатора правила."""
    parts = rule_id.split("_")
    for end in range(len(parts), 0, -1):
        candidate = "_".join(parts[:end])
        if candidate in RULE_TITLES:
            return candidate
    return ""


def _as_sentence(text: str) -> str:
    """Делает название заголовком: первая буква заглавная, точка не нужна."""
    if not text:
        return text
    return text[0].upper() + text[1:]
