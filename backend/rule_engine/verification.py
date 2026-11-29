"""Достоверность проверок и типы находок нормоконтроля.

Модуль отделяет два разных вопроса:

* **достоверность** (``evidence``) — откуда движок узнал факт: из явной
  разметки DOCX (``exact``), из геометрии PDF и эвристической реконструкции
  (``measured``) или узнать неоткуда (``none``);
* **тип находки** (``finding type``) — как показать результат читателю:
  ``error`` (нарушение, доказанное разметкой), ``warning`` (измеренное
  отклонение или требование методички уровня warning), ``advice`` (совет) или
  ``unchecked`` (автоматически не проверялось).

Таблица ``EVIDENCE_BY_RULE`` заполнена по матрице ``docs/FINDING_TIERS.md``:
каждое правило профиля и базового набора имеет запись для всех трех режимов
разбора. Неизвестное правило — это ошибка конфигурации, а не повод молча
подставить ``exact``: ``evidence_for`` поднимает ``UnknownRuleEvidenceError``.

Ключ таблицы — ``(rule_id или code, режим)``. Сначала ищется ``rule_id``:
профили вузов переопределяют поведение правила, не меняя его код (например,
``heading_page_break_subsection`` измеряется уже в DOCX). Если правило
собрано в тесте под произвольным ``rule_id``, используется код: он всегда
описывает семейство проверки.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Literal, Optional, Tuple

from parser.core.mode import ParseMode

from .findings import EvidenceSource, FindingType
from .rules import RuleCode, Strictness


UncheckedReason = Literal["format_limit", "no_objects"]
"""Почему проверка не выполнена автоматически.

``format_limit`` — формат или парсер не сохраняет нужное свойство (например,
PDF не хранит ``w:widowControl``). ``no_objects`` — свойство в принципе
измеримо, но в разборе не нашлось объектов проверки (оглавление, подпись,
таблица-продолжение).
"""


class UnknownRuleEvidenceError(LookupError):
    """Для правила нет записи в таблице достоверности.

    Это не «неизвестный статус», а незаполненная матрица: молчаливый default
    скрыл бы правило от классификации, поэтому движок обязан упасть явно.
    """


class VerificationContractError(RuntimeError):
    """Чекер вернул оценку там, где по матрице проверить нечего.

    Если таблица говорит ``evidence="none"``, единственный допустимый статус
    проверки — ``not_assessed``. Иначе отчет противоречит сам себе: тип
    находки был бы ``unchecked``, а статус — ``pass`` или ``fail``.
    """


Evidence = EvidenceSource
"""Псевдоним для читателей матрицы: evidence бывает exact, measured или none."""


_MODE_ORDER: Tuple[ParseMode, ...] = ("docx_only", "pdf_only", "docx_pdf")

_RULE_EVIDENCE_GROUPS: Dict[
    Tuple[EvidenceSource, EvidenceSource, EvidenceSource],
    Tuple[str, ...],
] = {
    # Правило видно в DOCX по разметке; в PDF его приходится измерять по
    # геометрии или реконструировать по тексту.
    ("exact", "measured", "exact"): (
        "font_body_text",
        "indent_first_line",
        "alignment_body_text",
        "line_spacing_body",
        "page_margins",
        "page_format",
        "heading_levels",
        "heading_numbering",
        "heading_format_text",
        "heading_font",
        "heading_alignment",
        "heading_hyphenation_default",
        "required_sections",
        "required_sections_chapters",
        "toc",
        "toc_format_default",
        "caption_numbering_figures",
        "caption_numbering_tables",
        "caption_format_figures",
        "caption_format_tables",
        "caption_reference_figures",
        "caption_reference_tables",
        "caption_reference_appendix",
        "caption_placement_table",
        "caption_placement_figure",
        "caption_placement_appendix",
        "alignment_captions",
        "alignment_table_cells",
        "font_table_cells",
        "table_layout_borders",
        "table_header_format_default",
        "list_format_default",
        "appendix_order_default",
        "title_page_content_default",
        "figure_after_reference",
        "table_after_reference",
        "caption_numbering_single_table",
        "font_table_min",
    ),
    # PDF-парсер не извлекает эти свойства: проверка честно не оценивается.
    ("exact", "none", "exact"): (
        "microtypography_prose",
        "microtypography_nbsp",
        "microtypography_footnotes",
        "widow_control_body",
        "heading_page_break",
        "heading_keep_next",
        "equation_numbering",
        "table_continuation_default",
        "formula_placement",
        "footnote_numbering",
        "formula_line_break",
    ),
    # Текст и ссылки доступны в обоих форматах одинаково точно.
    ("exact", "exact", "exact"): (
        "bibliography_links_resolved",
        "bibliography_all_cited",
        "bibliography_order",
        "bibliography_recency",
        "bibliography_format_electronic",
        "bibliography_format_article",
        "bibliography_format_dot_dash",
        "inline_reference_format_body",
        "inline_reference_format_quoted_from",
        "inline_reference_format_author",
        "inline_reference_format_ibid",
        "inline_reference_format_section",
        "inline_reference_format_figure",
        "inline_reference_format_appendix",
        "source_label",
        "bibliography_count",
    ),
    # Объем в DOCX считается по оценке пагинации, в PDF — по точным страницам.
    ("measured", "exact", "exact"): ("document_volume",),
    # Положение номера в DOCX берется из разметки, в PDF — из аудита страниц.
    ("exact", "measured", "measured"): ("page_number_position",),
    # В DOCX подраздел проверяется по оценке начала страницы; в PDF разрывы
    # страниц не сохраняются, в docx_pdf явная разметка возвращается.
    ("measured", "none", "exact"): ("heading_page_break_subsection",),
}

_CODE_EVIDENCE: Dict[RuleCode, Tuple[EvidenceSource, EvidenceSource, EvidenceSource]] = {
    "font": ("exact", "measured", "exact"),
    "indent": ("exact", "measured", "exact"),
    "margin": ("exact", "measured", "exact"),
    "heading_levels": ("exact", "measured", "exact"),
    "heading_numbering": ("exact", "measured", "exact"),
    "heading_format": ("exact", "measured", "exact"),
    "required_sections": ("exact", "measured", "exact"),
    "toc": ("exact", "measured", "exact"),
    "page_number_position": ("exact", "measured", "measured"),
    "page_format": ("exact", "measured", "exact"),
    "line_spacing": ("exact", "measured", "exact"),
    "bibliography_link": ("exact", "exact", "exact"),
    "bibliography_cited": ("exact", "exact", "exact"),
    "bibliography_format": ("exact", "exact", "exact"),
    "caption_numbering": ("exact", "measured", "exact"),
    "caption_format": ("exact", "measured", "exact"),
    "caption_reference": ("exact", "measured", "exact"),
    "alignment": ("exact", "measured", "exact"),
    "widow_control": ("exact", "none", "exact"),
    "keep_next": ("exact", "none", "exact"),
    "heading_page_break": ("exact", "none", "exact"),
    "document_volume": ("measured", "exact", "exact"),
    "microtypography": ("exact", "none", "exact"),
    "equation_numbering": ("exact", "none", "exact"),
    "bibliography_count": ("exact", "exact", "exact"),
    "bibliography_order": ("exact", "exact", "exact"),
    "bibliography_recency": ("exact", "exact", "exact"),
    "inline_reference_format": ("exact", "exact", "exact"),
    "table_layout": ("exact", "measured", "exact"),
    "table_continuation": ("exact", "none", "exact"),
    "table_header_format": ("exact", "measured", "exact"),
    "caption_placement": ("exact", "measured", "exact"),
    "list_format": ("exact", "measured", "exact"),
    "heading_hyphenation": ("exact", "measured", "exact"),
    "appendix_order": ("exact", "measured", "exact"),
    "title_page_content": ("exact", "measured", "exact"),
    "figure_after_reference": ("exact", "measured", "exact"),
    "table_after_reference": ("exact", "measured", "exact"),
    "formula_placement": ("exact", "none", "exact"),
    "footnote_numbering": ("exact", "none", "exact"),
    # Семейства ниже не входят в базовый набор, но их чекеры есть в движке:
    # без записи произвольное правило из теста упало бы на неизвестной
    # достоверности.
    "source_note_figure": ("exact", "measured", "exact"),
    "source_note_table": ("exact", "measured", "exact"),
    "table_units": ("exact", "exact", "exact"),
    "formula_line_break": ("exact", "none", "exact"),
    "figure_spacing": ("exact", "measured", "exact"),
    "citation_required": ("exact", "exact", "exact"),
    "source_label": ("exact", "exact", "exact"),
    "number_format": ("exact", "exact", "exact"),
    "paragraph_style": ("exact", "none", "exact"),
}

EVIDENCE_BY_RULE: Dict[Tuple[str, ParseMode], EvidenceSource] = {}
"""(rule_id или code, режим) -> достоверность проверки."""


def _register(key: str, triple: Tuple[EvidenceSource, EvidenceSource, EvidenceSource]) -> None:
    """Раскладывает тройку режимов по таблице, не перетирая rule_id кодом."""
    for mode, evidence in zip(_MODE_ORDER, triple):
        EVIDENCE_BY_RULE.setdefault((key, mode), evidence)


for _triple, _rule_ids in _RULE_EVIDENCE_GROUPS.items():
    for _rule_id in _rule_ids:
        _register(_rule_id, _triple)

for _code, _triple in _CODE_EVIDENCE.items():
    _register(_code, _triple)


def evidence_for(
    rule_id: str,
    mode: ParseMode,
    *,
    code: Optional[str] = None,
) -> EvidenceSource:
    """Возвращает достоверность правила в режиме разбора.

    Сначала ищется точная запись правила, затем — запись кода. Если нет ни
    той, ни другой, матрица неполна: поднимается ``UnknownRuleEvidenceError``
    с указанием правила и режима, чтобы ошибку было видно в тестах и логах.
    """
    evidence = EVIDENCE_BY_RULE.get((rule_id, mode))
    if evidence is not None:
        return evidence
    if code is not None:
        evidence = EVIDENCE_BY_RULE.get((code, mode))
        if evidence is not None:
            return evidence
    raise UnknownRuleEvidenceError(
        f"Нет записи о достоверности правила {rule_id!r} (code={code!r}) "
        f"в режиме {mode!r}: дополните EVIDENCE_BY_RULE по матрице FINDING_TIERS"
    )


def kind_for(severity: Strictness, evidence: EvidenceSource) -> FindingType:
    """Определяет тип находки по строгости требования и достоверности.

    Приоритет: ``unchecked`` (данных нет) -> ``warning`` (измерение, а не
    разметка) -> ``advice`` (info) -> ``warning`` (severity=warning) ->
    ``error``. Требование уровня error, подтвержденное разметкой DOCX, — это
    ошибка; то же требование, измеренное по PDF, — предупреждение, потому что
    измерение несет геометрическую погрешность.
    """
    if evidence == "none":
        return "unchecked"
    if evidence == "measured":
        return "warning"
    if severity == "info":
        return "advice"
    if severity == "warning":
        return "warning"
    return "error"


def violation_kind(severity: Strictness, evidence: EvidenceSource) -> str:
    """Возвращает kind для нарушения: у нарушения не бывает ``unchecked``."""
    kind = kind_for(severity, evidence)
    if kind == "unchecked":  # pragma: no cover - защита типа Evidence
        raise ValueError("у нарушения не может быть evidence='none'")
    return kind


@dataclass(frozen=True)
class ToleranceGroup:
    """Числовой допуск сравнения measured-правила.

    ``tolerance`` — основной допуск в единицах ``unit``; ``secondary`` —
    второй допуск той же группы, если матрица задает два числа (например,
    выравнивание по краю ±3 мм и по центру ±4 мм, объем страниц 60–90).
    """

    name: str
    tolerance: float
    unit: str
    note: str
    secondary: Optional[float] = None


TOLERANCE_GROUPS: Dict[str, ToleranceGroup] = {
    "font": ToleranceGroup(
        name="font",
        tolerance=0.5,
        unit="pt",
        note="Кегль: ±0,5 pt; гарнитура сравнивается по нормализованному имени",
    ),
    "indent_first_line": ToleranceGroup(
        name="indent_first_line",
        tolerance=2.5,
        unit="мм",
        note=(
            "Красная строка: ±2,5 мм при норме 12,5 мм; в PDF дополнительно "
            "отсекается шум <0,5 мм и отклонения >30 мм"
        ),
    ),
    "page_margins": ToleranceGroup(
        name="page_margins",
        tolerance=3.0,
        unit="мм",
        note="Поля страницы: ±3,0 мм; в PDF допуск не уже 1,5 мм",
        secondary=1.5,
    ),
    "page_format": ToleranceGroup(
        name="page_format",
        tolerance=1.0,
        unit="мм",
        note="Формат листа: ±1,0 мм по каждой стороне; ориентация — точно",
    ),
    "line_spacing": ToleranceGroup(
        name="line_spacing",
        tolerance=0.25,
        unit="множитель",
        note="Межстрочный интервал: ±0,25 при норме 1,5; PDF приводит шаг делением на 1,15",
        secondary=1.15,
    ),
    "alignment": ToleranceGroup(
        name="alignment",
        tolerance=3.0,
        unit="мм",
        note="Выравнивание в PDF: ±3,0 мм по краю и ±4,0 мм по центру; в DOCX — точное значение",
        secondary=4.0,
    ),
    "tables": ToleranceGroup(
        name="tables",
        tolerance=1.0,
        unit="мм",
        note="Ширина таблицы: ±1,0 мм к ширине текстового поля; рамки проверяются только в DOCX",
    ),
    "page_numbers": ToleranceGroup(
        name="page_numbers",
        tolerance=3.0,
        unit="шт.",
        note="Положение номера оценивается при не менее max(3, страниц // 3) распознанных номерах",
    ),
    "headings": ToleranceGroup(
        name="headings",
        tolerance=3.0,
        unit="pt",
        note="Отбивки заголовков: ±3,0 pt; кегль заголовка — ±0,5 pt; выравнивание — ±3,0 мм",
        secondary=0.5,
    ),
    "volume": ToleranceGroup(
        name="volume",
        tolerance=60.0,
        unit="страниц",
        note="Объем: 60–90 страниц и 8000–18000 слов; нижняя граница — 60 страниц",
        secondary=90.0,
    ),
    "structure": ToleranceGroup(
        name="structure",
        tolerance=0.0,
        unit="",
        note="Структура и текст проверяются точно: числового допуска нет",
    ),
}

_TOLERANCE_GROUP_BY_CODE: Dict[str, str] = {
    "font": "font",
    "indent": "indent_first_line",
    "margin": "page_margins",
    "page_format": "page_format",
    "line_spacing": "line_spacing",
    "alignment": "alignment",
    "caption_placement": "alignment",
    "table_layout": "tables",
    "table_header_format": "tables",
    "page_number_position": "page_numbers",
    "document_volume": "volume",
    "heading_format": "headings",
    "heading_hyphenation": "headings",
    "required_sections": "structure",
    "toc": "structure",
}

_TOLERANCE_GROUP_BY_RULE: Dict[str, str] = {
    "font_body_text": "font",
    "font_table_cells": "font",
    "font_table_min": "font",
    "indent_first_line": "indent_first_line",
    "line_spacing_body": "line_spacing",
    "page_margins": "page_margins",
    "page_format": "page_format",
    "alignment_body_text": "alignment",
    "alignment_captions": "alignment",
    "alignment_table_cells": "alignment",
    "caption_placement_table": "alignment",
    "caption_placement_figure": "alignment",
    "caption_placement_appendix": "alignment",
    "table_layout_borders": "tables",
    "table_header_format_default": "tables",
    "document_volume": "volume",
    "heading_font": "headings",
    "heading_alignment": "alignment",
    "heading_hyphenation_default": "headings",
    "font_table_min": "font",
    "caption_numbering_single_table": "structure",
}


def tolerance_group_for(
    rule_id: str,
    *,
    code: Optional[str] = None,
) -> Optional[ToleranceGroup]:
    """Возвращает группу допусков правила или ``None``, если сравнение точное."""
    name = _TOLERANCE_GROUP_BY_RULE.get(rule_id)
    if name is None and code is not None:
        name = _TOLERANCE_GROUP_BY_CODE.get(code)
    if name is None:
        return None
    return TOLERANCE_GROUPS[name]


def violation_confidence(
    rule_id: str,
    evidence: EvidenceSource,
    *,
    code: Optional[str] = None,
) -> Literal["high", "medium", "low"]:
    """Уверенность в нарушении по достоверности и наличию числового допуска."""
    if evidence == "exact":
        return "high"
    if tolerance_group_for(rule_id, code=code) is not None:
        return "medium"
    return "low"


@dataclass(frozen=True)
class UncheckedHint:
    """Машинно-читаемая причина непроверки и текст для человека."""

    rule_id: str
    mode: ParseMode
    reason: UncheckedReason
    manual_check: str

    @property
    def text(self) -> str:
        """Готовая фраза для отчета и аннотации."""
        return f"Не проверено автоматически: {self.manual_check}"


_FORMAT_LIMIT_NOTES: Dict[str, str] = {
    "microtypography": (
        "PDF не сохраняет микротипографику как разметку: проверьте ёлочки, "
        "неразрывные пробелы, тире и кратные пробелы вручную"
    ),
    "microtypography_prose": (
        "PDF не сохраняет микротипографику прозы: проверьте кавычки-ёлочки, "
        "неразрывные пробелы, тире и кратные пробелы вручную"
    ),
    "microtypography_nbsp": (
        "PDF не сохраняет неразрывные пробелы: проверьте привязку предлогов, "
        "чисел и сокращений к словам вручную"
    ),
    "microtypography_footnotes": (
        "PDF не сохраняет микротипографику сносок: проверьте кавычки, тире и "
        "пробелы в сносках вручную"
    ),
    "widow_control": (
        "PDF не сохраняет w:widowControl: проверьте висячие строки на границах "
        "страниц вручную"
    ),
    "widow_control_body": (
        "PDF не сохраняет w:widowControl: проверьте висячие строки на границах "
        "страниц вручную"
    ),
    "keep_next": (
        "PDF не сохраняет w:keepNext: проверьте, что заголовки не оторваны от "
        "следующего текста"
    ),
    "heading_keep_next": (
        "PDF не сохраняет w:keepNext: проверьте, что заголовки не оторваны от "
        "следующего текста"
    ),
    "heading_page_break": (
        "PDF не сохраняет pageBreakBefore/w:br: проверьте, что главы и разделы "
        "начинаются с новой страницы"
    ),
    "heading_page_break_subsection": (
        "PDF не сохраняет pageBreakBefore/w:br: проверьте, что подразделы "
        "начинаются с новой страницы"
    ),
    "table_continuation": (
        "PDF не сохраняет связи продолжений таблиц: проверьте метку "
        "«Продолжение таблицы N» и повтор шапки вручную"
    ),
    "table_continuation_default": (
        "PDF не сохраняет связи продолжений таблиц: проверьте метку "
        "«Продолжение таблицы N» и повтор шапки вручную"
    ),
    "table_layout_borders": (
        "PyMuPDF не отдает рамки таблиц как свойства: проверьте линии со всех "
        "сторон визуально"
    ),
    "table_layout": (
        "PyMuPDF не отдает рамки таблиц как свойства: проверьте линии со всех "
        "сторон визуально (ширина таблицы при этом измерена)"
    ),
    "equation_numbering": (
        "PDF-парсер не извлекает формулы: проверьте нумерацию вынесенных формул "
        "вручную"
    ),
    "formula_placement": (
        "PDF-парсер не извлекает формулы: проверьте вынос формулы в отдельную "
        "строку и выравнивание вручную"
    ),
    "formula_line_break": (
        "PDF-парсер не извлекает формулы: проверьте, что знак при переносе "
        "стоит в начале следующей строки"
    ),
    "footnote_numbering": (
        "PDF-парсер не извлекает сноски: проверьте нумерацию и привязку сносок "
        "вручную"
    ),
    "page_number_position": (
        "в PDF распознано слишком мало номеров страниц: проверьте положение "
        "номеров вручную"
    ),
}

_NO_OBJECTS_NOTES: Dict[str, str] = {
    "toc": "в разборе не найдено оглавление — проверьте, есть ли оно и совпадает ли с заголовками",
    "toc_format_default": "в разборе не найдено оглавление — проверьте его оформление вручную",
    "title_page_content_default": "титульный лист не распознан — проверьте обязательные поля вручную",
    "required_sections": "структурные элементы не распознаны — проверьте обязательные разделы вручную",
    "required_sections_chapters": "главы не распознаны — проверьте обязательные разделы вручную",
    "appendix_order_default": "в разборе нет приложений — проверьте их наличие и порядок вручную",
    "table_header_format_default": "шапка таблицы не найдена в разборе — проверьте оформление граф вручную",
    "caption_numbering": "подписи объектов не найдены в разборе — проверьте нумерацию вручную",
    "caption_format": "подписи объектов не найдены в разборе — проверьте их формат вручную",
    "caption_reference": "подписи объектов не найдены в разборе — проверьте ссылки на них вручную",
    "caption_placement": "подписи объектов не найдены в разборе — проверьте их положение вручную",
    "list_format": "элементы списков не найдены в разборе — проверьте оформление списков вручную",
    "alignment": "строки для проверки выравнивания не найдены — проверьте выравнивание вручную",
    "bibliography_format": "подходящие описания источников не найдены в разборе — проверьте оформление библиографии вручную",
    "bibliography_format_electronic": "электронные источники не найдены в разборе — проверьте их оформление вручную",
    "bibliography_format_article": "статьи не найдены в списке литературы — проверьте их оформление вручную",
    "bibliography_count": "список литературы не распознан — проверьте число источников вручную",
    "inline_reference_format": "внутритекстовые ссылки не найдены в разборе — проверьте их оформление вручную",
    "figure_after_reference": "ссылки на рисунки не найдены в разборе — проверьте, есть ли они в тексте",
    "table_after_reference": "ссылки на таблицы не найдены в разборе — проверьте, есть ли они в тексте",
    "source_label": "подписи «Источник» не найдены в разборе — проверьте их наличие",
    "font_table_cells": "ячейки таблиц не найдены в разборе — проверьте шрифт в таблицах вручную",
    "font_table_min": "ячейки таблиц не найдены в разборе — проверьте шрифт в таблицах вручную",
    "table_continuation_default": "продолжения таблиц не найдены в разборе — проверьте их оформление вручную",
    "footnote_numbering": "сноски не найдены в разборе — проверьте их нумерацию вручную",
    "formula_line_break": "формулы для проверки переносов не найдены — проверьте переносы вручную",
    "page_number_position": (
        "распознано слишком мало номеров страниц — проверьте положение номеров "
        "вручную"
    ),
}

_NO_OBJECTS_FALLBACK = (
    "объекты для этого требования не найдены в разборе — проверьте требование "
    "вручную"
)

#: Короткие человеческие названия объектов проверки для сводных фраз отчёта.
#: Ключ — точный ``rule_id``/``code`` или семейство правила: поиск идёт по
#: префиксу до ``_``, как и у причин ``no_objects``.
_UNCHECKED_LABELS: Dict[str, str] = {
    "microtypography": "микротипографика",
    "microtypography_prose": "микротипографика прозы",
    "microtypography_nbsp": "неразрывные пробелы",
    "microtypography_footnotes": "микротипографика сносок",
    "widow_control": "висячие строки",
    "widow_control_body": "висячие строки",
    "keep_next": "неотрывность заголовков",
    "heading_keep_next": "неотрывность заголовков",
    "heading_page_break": "разрывы страниц перед заголовками",
    "heading_page_break_subsection": "разрывы страниц перед подразделами",
    "table_continuation": "продолжения таблиц",
    "table_continuation_default": "продолжения таблиц",
    "table_layout_borders": "рамки таблиц",
    "equation_numbering": "нумерация формул",
    "formula_placement": "вынос формул",
    "formula_line_break": "переносы формул",
    "footnote_numbering": "сноски",
    "paragraph_style": "стили абзацев",
    "document_volume": "объём документа",
    "toc": "оглавление",
    "toc_format_default": "оформление оглавления",
    "title_page_content": "титульный лист",
    "title_page_content_default": "титульный лист",
    "required_sections": "обязательные разделы",
    "required_sections_chapters": "обязательные разделы",
    "appendix_order": "приложения",
    "appendix_order_default": "приложения",
    "table_header_format": "шапки таблиц",
    "table_header_format_default": "шапки таблиц",
    "caption_numbering": "нумерация подписей",
    "caption_format": "оформление подписей",
    "caption_reference": "ссылки на подписи",
    "caption_placement": "положение подписей",
    "list_format": "списки",
    "list_format_default": "списки",
    "alignment": "выравнивание",
    "page_number_position": "положение номеров страниц",
    "source_label": "подписи «Источник»",
    "font": "шрифт",
    "font_table_cells": "шрифт в таблицах",
    "font_table_min": "шрифт в таблицах",
    "indent": "отступ первой строки",
    "line_spacing": "межстрочный интервал",
    "margin": "поля страницы",
    "page_format": "формат страницы",
    "heading_levels": "уровни заголовков",
    "heading_numbering": "нумерация заголовков",
    "heading_format": "оформление заголовков",
    "heading_hyphenation": "переносы в заголовках",
    "bibliography_link": "ссылки на источники",
    "bibliography_cited": "цитирование источников",
    "bibliography_order": "порядок источников",
    "bibliography_recency": "свежесть источников",
    "bibliography_format": "оформление библиографии",
    "bibliography_count": "число источников",
    "inline_reference_format": "внутритекстовые ссылки",
    "table_layout": "оформление таблиц",
    "figure_after_reference": "ссылки на рисунки",
    "table_after_reference": "ссылки на таблицы",
    "source_note_figure": "подписи «Источник» под рисунками",
    "source_note_table": "подписи «Источник» под таблицами",
    "table_units": "единицы измерения в таблицах",
    "figure_spacing": "интервалы вокруг рисунков",
    "citation_required": "ссылки на источники в тексте",
    "number_format": "формат чисел",
}

_UNCHECKED_LABEL_FALLBACK = "прочие требования оформления"


def unchecked_label(
    rule_id: str,
    *,
    code: Optional[str] = None,
) -> str:
    """Короткое название объекта проверки для сводки «не проверено».

    Текст не дублируется в отчёте и аннотации: обе точки берут подпись здесь.
    Для незнакомого правила возвращается человеческая общая формулировка, а не
    технический ``rule_id`` — в готовом списке не должно быть кодов.
    """
    for identifier in (rule_id, code):
        if not identifier:
            continue
        parts = identifier.split("_")
        for end in range(len(parts), 0, -1):
            label = _UNCHECKED_LABELS.get("_".join(parts[:end]))
            if label is not None:
                return label
    return _UNCHECKED_LABEL_FALLBACK


def _note_for(
    rule_id: str,
    *,
    code: Optional[str],
    reason: UncheckedReason,
) -> str:
    """Возвращает текст причины; ``format_limit`` без записи — ошибка матрицы."""
    if reason == "format_limit":
        note = _FORMAT_LIMIT_NOTES.get(rule_id)
        if note is None and code is not None:
            note = _FORMAT_LIMIT_NOTES.get(code)
        if note is None:
            raise ValueError(
                f"Нет причины format_limit для правила {rule_id!r} "
                f"(code={code!r}): формат не ограничивает проверку"
            )
        return note
    note = _no_objects_note(rule_id) or (
        _no_objects_note(code) if code is not None else None
    )
    return note or _NO_OBJECTS_FALLBACK


def _no_objects_note(identifier: str) -> Optional[str]:
    """Ищет текст непроверки по идентификатору и его смысловым префиксам.

    Правила профилей уточняют базовое правило суффиксом
    (``caption_numbering_figures``, ``alignment_body_text``), поэтому сначала
    проверяется точная запись, затем последовательно укорачивается хвост по
    ``_`` — до семейства, для которого текст уже описан.
    """
    parts = identifier.split("_")
    for end in range(len(parts), 0, -1):
        note = _NO_OBJECTS_NOTES.get("_".join(parts[:end]))
        if note is not None:
            return note
    return None


def unchecked_reason(
    rule_id: str,
    mode: ParseMode,
    *,
    code: Optional[str] = None,
) -> UncheckedReason:
    """Почему правило не проверено: предел формата или отсутствие объектов.

    Классификация общая для отчёта и аннотации: ``format_limit`` — матрица
    говорит ``evidence="none"`` (формат не хранит свойство), ``no_objects`` —
    свойство измеримо, но проверять в разборе нечего.
    """
    return (
        "format_limit"
        if evidence_for(rule_id, mode, code=code) == "none"
        else "no_objects"
    )


def unchecked_hint(
    rule_id: str,
    mode: ParseMode,
    *,
    reason: UncheckedReason = "format_limit",
    code: Optional[str] = None,
) -> UncheckedHint:
    """Описывает, почему правило не проверено и что проверить вручную.

    Неизвестное правило — ошибка (``UnknownRuleEvidenceError``): текст
    непроверки нельзя придумывать для правила, которого нет в матрице.
    """
    evidence_for(rule_id, mode, code=code)  # проверяет известность правила
    return UncheckedHint(
        rule_id=rule_id,
        mode=mode,
        reason=reason,
        manual_check=_note_for(rule_id, code=code, reason=reason),
    )


def unchecked_text(
    rule_id: str,
    mode: ParseMode,
    *,
    reason: UncheckedReason = "format_limit",
    code: Optional[str] = None,
) -> str:
    """Готовый текст для типа находки ``unchecked``."""
    return unchecked_hint(rule_id, mode, reason=reason, code=code).text


__all__ = [
    "EVIDENCE_BY_RULE",
    "Evidence",
    "TOLERANCE_GROUPS",
    "ToleranceGroup",
    "UncheckedHint",
    "UncheckedReason",
    "UnknownRuleEvidenceError",
    "VerificationContractError",
    "evidence_for",
    "kind_for",
    "tolerance_group_for",
    "unchecked_hint",
    "unchecked_label",
    "unchecked_reason",
    "unchecked_text",
    "violation_confidence",
    "violation_kind",
]
