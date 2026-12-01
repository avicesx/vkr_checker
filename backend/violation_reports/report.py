from __future__ import annotations

import re
from collections import Counter
from datetime import datetime, timezone
from enum import Enum
from typing import Iterable, Literal, Optional

from pydantic import BaseModel, Field

from parser.core.schema import (
    BlockUnion,
    CommentArtifact,
    ConsecutiveEmptyParagraphs,
    FigureNumberingIssue,
    ParagraphBlock,
    ParsedDocxDocument,
    TableBlock,
    TocPageNumberWithoutRenderedNumber,
    TrackChangeArtifact,
    VisualObject,
)
from rule_engine.findings import (
    Confidence,
    FindingKind,
    RuleAssessment,
    RuleCheckReport,
    Violation as RuleViolation,
)
from rule_engine.verification import (
    UncheckedReason,
    UnknownRuleEvidenceError,
    unchecked_hint,
    unchecked_label,
    unchecked_reason,
)


ParseMode = Literal["docx_only", "pdf_only", "docx_pdf"]
"""режим разбора, от которого зависит точность номеров страниц в отчёте"""

PaginationSource = Literal[
    "pdf_exact", "docx_native_breaks", "geometric_fallback", "unknown"
]
"""источник пагинации: точные номера страниц даёт только эталонный PDF"""

_PAGINATION_SOURCES: dict[str, PaginationSource] = {
    "pdf_exact": "pdf_exact",
    "docx_native_breaks": "docx_native_breaks",
    "geometric_fallback": "geometric_fallback",
}


class ReportCategory(str, Enum):
    """категории для группировки нарушений в отчёте"""

    FORMATTING = "formatting"
    STRUCTURE = "structure"
    REVIEW_ARTIFACTS = "review_artifacts"
    DOCUMENT_INTEGRITY = "document_integrity"
    FIGURES = "figures"
    PAGE_LAYOUT = "page_layout"
    BIBLIOGRAPHY = "bibliography"
    CAPTIONS = "captions"


class ReportSeverity(str, Enum):
    """уровни критичности, назначаемые адаптером отчёта"""

    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class ViolationLocation(BaseModel):
    """наиболее точное доступное место обнаруженного нарушения"""

    block_id: Optional[str] = None
    section_idx: Optional[int] = Field(default=None, ge=0)
    page_start: Optional[int] = Field(default=None, ge=1)
    page_end: Optional[int] = Field(default=None, ge=1)
    text_excerpt: Optional[str] = None
    scope: str = "document"


class Violation(BaseModel):
    """обнаруженное нарушение или группа однотипных нарушений

    ``count`` — сколько находок движка представляет запись, ``locations`` —
    полный список адресов группы (без обрезки; в Markdown показываются примеры).
    Для одиночного нарушения ``count`` равен единице, а адрес лежит в ``location``.
    ``occurrences`` — число дефектных фрагментов внутри адресов, ``found`` —
    сводка по подтипам (для микротипографики: кавычки, тире, пробелы).
    """

    id: str
    rule_id: Optional[str] = None
    code: Optional[str] = Field(
        default=None,
        description="Код требования из контракта, по нему выбирается название",
    )
    count: int = Field(default=1, ge=1)
    occurrences: int = Field(
        default=1,
        ge=1,
        description="Сколько дефектных фрагментов внутри адреса (для группы — сумма)",
    )
    found: dict[str, int] = Field(
        default_factory=dict,
        description="Сводка находок по подтипам (для микротипографики — суммы)",
    )
    category: ReportCategory
    severity: ReportSeverity
    kind: FindingKind = Field(
        default="error",
        description="Тип замечания: error, warning (измерено) или advice",
    )
    location: ViolationLocation
    locations: list[ViolationLocation] = Field(default_factory=list)
    description: str
    recommendation: str
    source: str
    visual_id: Optional[str] = Field(
        default=None,
        description="Идентификатор визуального объекта для технической строки",
    )
    quote: Optional[str] = Field(
        default=None,
        description=(
            "Дословная цитата требования из методички для нарушения движка правил"
        ),
    )
    expected_text: Optional[str] = Field(
        default=None,
        description="Что требуется по правилу, словами правила",
    )
    found_text: Optional[str] = Field(
        default=None,
        description="Что обнаружено в документе, словами правила",
    )


class ViolationGroup(BaseModel):
    """замечания одного типа и одной категории отчёта"""

    category: ReportCategory
    title: str
    kind: FindingKind = "error"
    violations: list[Violation] = Field(default_factory=list)


class ViolationSummary(BaseModel):
    """общее число нарушений и их количество по критичности"""

    total_violations: int = Field(ge=0)
    critical: int = Field(ge=0)
    high: int = Field(ge=0)
    medium: int = Field(ge=0)
    low: int = Field(ge=0)


class NotAssessedRule(BaseModel):
    """правило, которое не удалось проверить из-за нехватки данных"""

    rule_id: str
    code: str
    observed_text: str = ""
    confidence: Confidence = "medium"


class UncheckedRule(BaseModel):
    """правило, не проверенное автоматически, с человеческой причиной

    ``reason_kind`` отделяет предел формата (``format_limit``: PDF не хранит
    свойство) от отсутствия объектов (``no_objects``: в документе нечего
    проверять). ``reason`` — готовый текст из ``rule_engine.verification``.
    """

    rule_id: str
    code: str
    reason_kind: UncheckedReason
    reason: str
    observed_text: str = ""
    confidence: Confidence = "medium"


class ReportCoverage(BaseModel):
    """сводка покрытия и типов замечаний

    Нарушения в отчёт попадают из ``RuleCheckReport.violations``, а оценки
    отвечают только за этот блок: ``not_assessed`` не превращается в нарушение.

    ``errors``/``warnings``/``advice`` считают находки движка правил по типу
    (ошибка, измеренное предупреждение, совет), а ``unchecked`` — число правил,
    которые не удалось проверить автоматически. Аномалии парсера в эти счётчики
    не входят: они остаются в ``groups`` и ``summary``, а их количество
    показывают ``rule_findings`` и ``parser_findings``. Поля
    ``failed``/``not_assessed``/``not_assessed_rules`` сохранены для обратной
    совместимости схемы отчёта.
    """

    rules_assessed: int = Field(default=0, ge=0)
    passed: int = Field(default=0, ge=0)
    failed: int = Field(default=0, ge=0)
    not_assessed: int = Field(default=0, ge=0)
    not_assessed_rules: list[NotAssessedRule] = Field(default_factory=list)
    errors: int = Field(default=0, ge=0)
    warnings: int = Field(default=0, ge=0)
    advice: int = Field(default=0, ge=0)
    unchecked: int = Field(default=0, ge=0)
    unchecked_rules: list[UncheckedRule] = Field(default_factory=list)
    rule_findings: int = Field(
        default=0, ge=0, description="Замечания движка правил, вошедшие в типы"
    )
    parser_findings: int = Field(
        default=0,
        ge=0,
        description="Аномалии парсера, которые не входят в типы замечаний",
    )
    parse_mode: ParseMode = Field(
        default="docx_only",
        description="Режим разбора: от него зависит точность номеров страниц",
    )
    pagination_source: PaginationSource = Field(
        default="unknown",
        description=(
            "Источник пагинации: номера страниц точные только при pdf_exact, "
            "при геометрической оценке они приблизительные"
        ),
    )


class ViolationReport(BaseModel):
    """отчёт для страницы результата или скачивания в Markdown"""

    schema_version: str = "2.2"
    document_name: str
    generated_at: datetime
    summary: ViolationSummary
    coverage: ReportCoverage = Field(default_factory=ReportCoverage)
    groups: list[ViolationGroup] = Field(default_factory=list)
    parse_mode: ParseMode = Field(
        default="docx_only",
        description="Режим разбора документа, из которого построен отчёт",
    )

    def to_markdown(self) -> str:
        """формирует отчёт в Markdown для скачивания"""
        unchecked_kinds = len(_unique_labels(self.coverage.unchecked_rules))
        lines = [
            f"# Отчёт о нарушениях: {_escape_markdown(self.document_name)}",
            "",
            f"- Дата формирования: {self.generated_at.isoformat()}",
            (
                f"- Всего нарушений: {self.summary.total_violations} — "
                f"движок правил: {self.coverage.rule_findings}, "
                f"замечания парсера: {self.coverage.parser_findings}"
            ),
            (
                "- Типы замечаний: "
                f"ошибки — {self.coverage.errors}, "
                f"предупреждения — {self.coverage.warnings}, "
                f"советы — {self.coverage.advice}"
            ),
            (
                f"- Не проверено автоматически: {self.coverage.unchecked} "
                f"{_plural(self.coverage.unchecked, 'правило', 'правила', 'правил')} "
                f"({unchecked_kinds} "
                f"{_plural(unchecked_kinds, 'вид', 'вида', 'видов')} требований)"
            ),
            (
                "- Критичность: "
                f"критические — {self.summary.critical}, "
                f"высокие — {self.summary.high}, "
                f"средние — {self.summary.medium}, "
                f"низкие — {self.summary.low}"
            ),
            (
                "- Покрытие правил: "
                f"проверено — {self.coverage.rules_assessed}, "
                f"выполнено — {self.coverage.passed}, "
                f"не оценено — {self.coverage.not_assessed}"
            ),
        ]

        for kind, title, empty_text in _KIND_SECTIONS:
            lines.extend(["", f"## {title}"])
            kind_groups = [group for group in self.groups if group.kind == kind]
            if not kind_groups:
                lines.append(empty_text)
                continue
            number = 0
            for group in kind_groups:
                lines.extend(["", f"### {_category_title(group.category)}"])
                for violation in group.violations:
                    number += 1
                    if violation.count > 1 and violation.rule_id:
                        lines.extend(_format_grouped_violation(violation, number))
                        continue
                    lines.extend(_format_single_violation(violation, number))

        lines.extend(["", "## Не проверено"])
        lines.extend(_format_unchecked_section(self.coverage))
        return "\n".join(lines) + "\n"


_CATEGORY_TITLES = {
    ReportCategory.FORMATTING: "Оформление",
    ReportCategory.STRUCTURE: "Структура документа",
    ReportCategory.REVIEW_ARTIFACTS: "Артефакты рецензирования",
    ReportCategory.DOCUMENT_INTEGRITY: "Целостность документа",
    ReportCategory.FIGURES: "Рисунки и иллюстрации",
    ReportCategory.PAGE_LAYOUT: "Разметка страниц",
    ReportCategory.BIBLIOGRAPHY: "Список литературы и ссылки на источники",
    ReportCategory.CAPTIONS: "Подписи рисунков и таблиц",
}

_CODE_DETAILS: dict[
    str, tuple[ReportCategory, ReportSeverity, str]
] = {
    "font": (
        ReportCategory.FORMATTING,
        ReportSeverity.MEDIUM,
        "Проверьте гарнитуру, кегль и начертание текста по методичке.",
    ),
    "indent": (
        ReportCategory.FORMATTING,
        ReportSeverity.LOW,
        "Проверьте отступ первой строки абзаца в исходном документе.",
    ),
    "line_spacing": (
        ReportCategory.FORMATTING,
        ReportSeverity.MEDIUM,
        "Проверьте межстрочный интервал основного текста по методичке.",
    ),
    "alignment": (
        ReportCategory.FORMATTING,
        ReportSeverity.MEDIUM,
        "Проверьте выравнивание абзаца по методичке.",
    ),
    "margin": (
        ReportCategory.PAGE_LAYOUT,
        ReportSeverity.MEDIUM,
        "Проверьте размеры полей страницы по методичке.",
    ),
    "page_format": (
        ReportCategory.PAGE_LAYOUT,
        ReportSeverity.MEDIUM,
        "Проверьте формат страницы по методичке.",
    ),
    "page_number_position": (
        ReportCategory.PAGE_LAYOUT,
        ReportSeverity.LOW,
        "Проверьте расположение нумерации страниц по выбранной методичке.",
    ),
    "widow_control": (
        ReportCategory.PAGE_LAYOUT,
        ReportSeverity.LOW,
        "Включите контроль висячих строк, чтобы одиночные строки не оставались на соседней странице.",
    ),
    "heading_levels": (
        ReportCategory.STRUCTURE,
        ReportSeverity.MEDIUM,
        "Приведите иерархию заголовков к непрерывной: старт с первого уровня, без перескоков.",
    ),
    "heading_numbering": (
        ReportCategory.STRUCTURE,
        ReportSeverity.MEDIUM,
        "Проверьте последовательность и глубину нумерации разделов.",
    ),
    "heading_format": (
        ReportCategory.STRUCTURE,
        ReportSeverity.LOW,
        "Приведите оформление заголовка к требуемому виду.",
    ),
    "keep_next": (
        ReportCategory.STRUCTURE,
        ReportSeverity.LOW,
        "Включите неотрывность заголовка от следующего абзаца.",
    ),
    "heading_page_break": (
        ReportCategory.STRUCTURE,
        ReportSeverity.MEDIUM,
        "Начинайте структурный раздел с новой страницы.",
    ),
    "required_sections": (
        ReportCategory.STRUCTURE,
        ReportSeverity.HIGH,
        "Добавьте обязательные разделы и расположите их в требуемом порядке.",
    ),
    "toc": (
        ReportCategory.STRUCTURE,
        ReportSeverity.MEDIUM,
        "Сверьте оглавление с заголовками и нумерацией страниц документа.",
    ),
    "document_volume": (
        ReportCategory.STRUCTURE,
        ReportSeverity.MEDIUM,
        "Сверьте объём работы с методическими указаниями.",
    ),
    "microtypography": (
        ReportCategory.FORMATTING,
        ReportSeverity.LOW,
        "Приведите кавычки, тире и пробелы к типографской норме: «ёлочки», длинное тире, одиночные пробелы.",
    ),
    "equation_numbering": (
        ReportCategory.STRUCTURE,
        ReportSeverity.MEDIUM,
        "Пронумеруйте вынесенные формулы и проверьте ссылки на них в тексте.",
    ),
    "bibliography_count": (
        ReportCategory.BIBLIOGRAPHY,
        ReportSeverity.MEDIUM,
        "Дополните список литературы до требуемого числа источников.",
    ),
    "bibliography_order": (
        ReportCategory.BIBLIOGRAPHY,
        ReportSeverity.HIGH,
        "Перенумеруйте источники подряд, без пропусков и повторяющихся номеров.",
    ),
    "bibliography_recency": (
        ReportCategory.BIBLIOGRAPHY,
        ReportSeverity.LOW,
        "Добавьте свежие источники: не менее трети списка должны составлять издания последних лет.",
    ),
    "bibliography_link": (
        ReportCategory.BIBLIOGRAPHY,
        ReportSeverity.HIGH,
        "Проверьте, что ссылка указывает на существующий источник и оформлена по методичке.",
    ),
    "bibliography_cited": (
        ReportCategory.BIBLIOGRAPHY,
        ReportSeverity.MEDIUM,
        "Добавьте ссылку на источник в тексте или удалите неиспользуемую запись списка.",
    ),
    "bibliography_format": (
        ReportCategory.BIBLIOGRAPHY,
        ReportSeverity.MEDIUM,
        "Оформите библиографическую запись по образцу из методички.",
    ),
    "caption_numbering": (
        ReportCategory.CAPTIONS,
        ReportSeverity.MEDIUM,
        "Проверьте сквозную нумерацию подписей и устраните дубли, пропуски и нарушения порядка.",
    ),
    "caption_format": (
        ReportCategory.CAPTIONS,
        ReportSeverity.MEDIUM,
        "Приведите подпись к требуемому виду: положение, шрифт, завершающие знаки.",
    ),
    "caption_reference": (
        ReportCategory.CAPTIONS,
        ReportSeverity.MEDIUM,
        "Добавьте в текст корректную ссылку на рисунок или таблицу.",
    ),
    "caption_placement": (
        ReportCategory.CAPTIONS,
        ReportSeverity.MEDIUM,
        "Расположите подпись относительно объекта, как требует методичка, и проверьте её выравнивание.",
    ),
    "inline_reference_format": (
        ReportCategory.BIBLIOGRAPHY,
        ReportSeverity.MEDIUM,
        "Оформите внутритекстовую ссылку по образцу: тип ссылки, номер и страница.",
    ),
    "table_layout": (
        ReportCategory.FORMATTING,
        ReportSeverity.MEDIUM,
        "Обведите таблицу видимыми рамками и впишите её в полосу набора.",
    ),
    "table_continuation": (
        ReportCategory.FORMATTING,
        ReportSeverity.MEDIUM,
        "Обозначьте продолжение таблицы, повторите шапку и уберите нижнюю рамку на переносе.",
    ),
    "table_header_format": (
        ReportCategory.FORMATTING,
        ReportSeverity.LOW,
        "Приведите шапку таблицы к требуемому регистру и уберите точку в конце.",
    ),
    "list_format": (
        ReportCategory.FORMATTING,
        ReportSeverity.LOW,
        "Приведите маркеры перечисления к требуемым для каждого уровня вложенности.",
    ),
    "heading_hyphenation": (
        ReportCategory.STRUCTURE,
        ReportSeverity.LOW,
        "Уберите переносы и сокращения из заголовка раздела.",
    ),
    "appendix_order": (
        ReportCategory.STRUCTURE,
        ReportSeverity.MEDIUM,
        "Расположите приложения в порядке первой ссылки и начинайте каждое с новой страницы.",
    ),
    "title_page_content": (
        ReportCategory.STRUCTURE,
        ReportSeverity.HIGH,
        "Добавьте на титульный лист обязательные реквизиты по методичке.",
    ),
    "figure_after_reference": (
        ReportCategory.FIGURES,
        ReportSeverity.MEDIUM,
        "Перенесите рисунок ниже первой ссылки на него или поставьте ссылку раньше.",
    ),
    "table_after_reference": (
        ReportCategory.FORMATTING,
        ReportSeverity.MEDIUM,
        "Перенесите таблицу ниже первой ссылки на неё или поставьте ссылку раньше.",
    ),
    "formula_placement": (
        ReportCategory.FORMATTING,
        ReportSeverity.MEDIUM,
        "Вынесите формулу в отдельную строку и выровняйте по методичке.",
    ),
    "footnote_numbering": (
        ReportCategory.FORMATTING,
        ReportSeverity.MEDIUM,
        "Приведите нумерацию сносок к сквозной или постраничной.",
    ),
    "source_note_figure": (
        ReportCategory.BIBLIOGRAPHY,
        ReportSeverity.MEDIUM,
        "Добавьте под рисунком ссылку на источник.",
    ),
    "source_note_table": (
        ReportCategory.BIBLIOGRAPHY,
        ReportSeverity.MEDIUM,
        "Добавьте под таблицей ссылку на источник.",
    ),
    "table_units": (
        ReportCategory.FORMATTING,
        ReportSeverity.LOW,
        "Укажите в шапке таблицы единицы измерения и период.",
    ),
    "formula_line_break": (
        ReportCategory.FORMATTING,
        ReportSeverity.LOW,
        "Начинайте строку переноса формулы со знака.",
    ),
    "figure_spacing": (
        ReportCategory.FIGURES,
        ReportSeverity.LOW,
        "Увеличьте отбивку между иллюстрациями и от нижнего края страницы.",
    ),
    "citation_required": (
        ReportCategory.BIBLIOGRAPHY,
        ReportSeverity.HIGH,
        "Поставьте ссылку на источник после цитаты.",
    ),
    "source_label": (
        ReportCategory.BIBLIOGRAPHY,
        ReportSeverity.LOW,
        "Оформите подпись «Источник» с описанием под таблицей.",
    ),
    "number_format": (
        ReportCategory.FORMATTING,
        ReportSeverity.LOW,
        "Записывайте десятичные числа с запятой.",
    ),
    "paragraph_style": (
        ReportCategory.FORMATTING,
        ReportSeverity.LOW,
        "Оформляйте абзац базовым стилем без прямого форматирования.",
    ),
}

# резервные категории для семейств правил, которых нет в _CODE_DETAILS:
# новые правила не должны оставаться без описания, даже если их code
# ещё не добавлен в точный маппинг
_RULE_PREFIX_FALLBACKS: tuple[
    tuple[str, tuple[ReportCategory, ReportSeverity, str]], ...
] = (
    (
        "bibliography_",
        (
            ReportCategory.BIBLIOGRAPHY,
            ReportSeverity.MEDIUM,
            "Сверьте ссылки и записи списка литературы с требованиями методички.",
        ),
    ),
    (
        "caption_",
        (
            ReportCategory.CAPTIONS,
            ReportSeverity.MEDIUM,
            "Сверьте оформление и нумерацию подписи с требованиями методички.",
        ),
    ),
    (
        "table_",
        (
            ReportCategory.FORMATTING,
            ReportSeverity.MEDIUM,
            "Проверьте шрифт и оформление текста в таблице по методичке.",
        ),
    ),
    (
        "heading_",
        (
            ReportCategory.STRUCTURE,
            ReportSeverity.MEDIUM,
            "Сверьте заголовки с требованиями методички.",
        ),
    ),
    (
        "page_",
        (
            ReportCategory.PAGE_LAYOUT,
            ReportSeverity.MEDIUM,
            "Сверьте разметку страницы с требованиями методички.",
        ),
    ),
    (
        "font_",
        (
            ReportCategory.FORMATTING,
            ReportSeverity.MEDIUM,
            "Проверьте гарнитуру, кегль и начертание текста по методичке.",
        ),
    ),
)

_GROUP_MIN_SIZE = 4
_GROUP_EXAMPLES_LIMIT = 10
_GROUP_TYPOGRAPHY_EXAMPLES_LIMIT = 3
_MICROTYPOGRAPHY_LABELS = {
    "wrong_quotes": "кавычки",
    "wrong_dashes": "тире",
    "multiple_spaces": "лишние пробелы",
    "space_before_punctuation": "пробел перед знаком препинания",
    "missing_nbsp": "неразрывные пробелы",
}
_MICROTYPOGRAPHY_ORDER = tuple(_MICROTYPOGRAPHY_LABELS)
_GROUP_EXAMPLE_EXCERPT = 80
_TABLE_BLOCK_RE = re.compile(r"^tbl_(\d+)_")

#: Тип замечания для аномалий парсера: критичность — это серьёзность, а не
#: достоверность, поэтому шкала сводится к трём типам находок.
_PARSER_KIND_BY_SEVERITY: dict[ReportSeverity, FindingKind] = {
    ReportSeverity.CRITICAL: "error",
    ReportSeverity.HIGH: "error",
    ReportSeverity.MEDIUM: "warning",
    ReportSeverity.LOW: "advice",
}

#: Порядок и заголовки четырёх разделов Markdown-отчёта.
_KIND_SECTIONS: tuple[tuple[FindingKind, str, str], ...] = (
    ("error", "Нарушения", "Нарушений не найдено."),
    (
        "warning",
        "Предупреждения",
        "Предупреждений нет.",
    ),
    ("advice", "Советы", "Советов нет."),
)

_DEFAULT_DETAILS = (
    ReportCategory.FORMATTING,
    ReportSeverity.MEDIUM,
    "Сверьте оформление с выбранной методичкой.",
)


def _code_details(
    code: str,
    rule_id: str,
) -> tuple[ReportCategory, ReportSeverity, str]:
    """находит категорию, критичность и рекомендацию по code правила

    Маппинг общий для семейств правил: новое правило с уже известным ``code``
    попадает в свою категорию автоматически. Для незнакомого ``code`` работает
    резервный поиск по префиксу семейства, чтобы нарушение не осталось без
    описания.
    """
    details = _CODE_DETAILS.get(code)
    if details is not None:
        return details
    for prefix, fallback_details in _RULE_PREFIX_FALLBACKS:
        if code.startswith(prefix) or rule_id.startswith(prefix):
            return fallback_details
    return _DEFAULT_DETAILS


def _engine_description(violation: RuleViolation) -> str:
    """собирает описание нарушения движка из сообщения правила и ожиданий"""
    parts = [violation.message.strip().rstrip(".")]
    expected = violation.expected_text.strip().rstrip(".")
    found = violation.found_text.strip().rstrip(".")
    if expected:
        parts.append(f"Ожидалось: {expected}")
    if found:
        parts.append(f"Обнаружено: {found}")
    return ". ".join(parts) + "."


def build_violation_report(
    document: ParsedDocxDocument,
    rule_report: Optional[RuleCheckReport] = None,
    *,
    generated_at: Optional[datetime] = None,
) -> ViolationReport:
    """преобразует аномалии парсера и нарушения движка правил в отчёт.

    Каждое нарушение ``RuleCheckReport`` попадает в отчёт с адресом (блок,
    страница, фрагмент текста). Однотипные находки одного правила (четыре и
    более) сворачиваются в одну запись с полным списком адресов в ``locations``;
    ``summary`` при этом считает исходные находки, а не записи. Оценки правил
    нужны только для сводки покрытия ``pass``/``not_assessed``.
    """
    violations: list[Violation] = []
    blocks = _index_blocks(document.blocks)

    def add(
        violation_id: str,
        category: ReportCategory,
        severity: ReportSeverity,
        description: str,
        recommendation: str,
        *,
        block_id: Optional[str] = None,
        page: Optional[int] = None,
        excerpt: Optional[str] = None,
        source: str = "parser",
        location: Optional[ViolationLocation] = None,
        visual_id: Optional[str] = None,
    ) -> None:
        violations.append(
            Violation(
                id=violation_id,
                category=category,
                severity=severity,
                kind=_PARSER_KIND_BY_SEVERITY[severity],
                location=location or _location(blocks, block_id, page, excerpt),
                description=description,
                recommendation=recommendation,
                source=source,
                visual_id=visual_id,
            )
        )

    anomalies = document.anomalies
    for artifact in anomalies.unaccepted_track_changes:
        add(
            f"track-change:{artifact.block_id}:{artifact.artifact_type}",
            ReportCategory.REVIEW_ARTIFACTS,
            ReportSeverity.HIGH,
            f"В документе осталась непринятая правка ({artifact.artifact_type}).",
            "Примите или отклоните правку и сохраните чистовую версию документа.",
            block_id=artifact.block_id,
            page=artifact.page_est,
            excerpt=artifact.text_snippet,
        )
    for comment in anomalies.leftover_comments:
        _add_comment(add, comment)
    for cluster in anomalies.empty_paragraph_clusters:
        add(
            f"empty-paragraphs:{cluster.start_block_id}:{cluster.end_block_id}",
            ReportCategory.FORMATTING,
            ReportSeverity.LOW,
            _empty_paragraphs_description(cluster.count),
            "Удалите пустые абзацы и задайте интервалы средствами форматирования.",
            block_id=cluster.start_block_id,
            page=cluster.page_est,
        )

    _add_block_id_issues(
        add,
        anomalies.hidden_text_block_ids,
        "hidden-text",
        ReportCategory.DOCUMENT_INTEGRITY,
        ReportSeverity.HIGH,
        "Обнаружен скрытый текст.",
        "Проверьте содержимое и снимите скрытие текста, если оно не требуется.",
    )
    _add_block_id_issues(
        add,
        anomalies.embedded_ole_block_ids,
        "embedded-object",
        ReportCategory.DOCUMENT_INTEGRITY,
        ReportSeverity.MEDIUM,
        "В абзаце обнаружен внедрённый OLE-объект, который требует ручной проверки.",
        "Проверьте объект в редакторе и убедитесь, что его содержимое отображается корректно.",
    )
    _add_block_id_issues(
        add,
        anomalies.broken_field_block_ids,
        "broken-field",
        ReportCategory.DOCUMENT_INTEGRITY,
        ReportSeverity.MEDIUM,
        "Обнаружено поле или ссылка с некорректным текстом.",
        "Обновите поле в редакторе документа и проверьте его отображение.",
    )
    _add_block_id_issues(
        add,
        anomalies.shaded_background_block_ids,
        "shaded-background",
        ReportCategory.FORMATTING,
        ReportSeverity.LOW,
        "У абзаца или его фрагмента обнаружена заливка фона.",
        "Проверьте, соответствует ли заливка требованиям оформления.",
    )
    _add_block_id_issues(
        add,
        anomalies.non_black_text_block_ids,
        "non-black-text",
        ReportCategory.FORMATTING,
        ReportSeverity.MEDIUM,
        "В абзаце обнаружен цветной текст.",
        "Проверьте цвет текста; основной текст обычно должен быть чёрным.",
    )

    for entry in anomalies.toc_page_numbers_without_rendered_numbers:
        add(
            f"toc-page-number:{entry.entry_block_id}",
            ReportCategory.STRUCTURE,
            ReportSeverity.MEDIUM,
            (
                "Номер страницы в оглавлении не подтверждён номером, "
                f"отрисованным в PDF (указано: {entry.extracted_page_str})."
            ),
            "Сверьте номер страницы в оглавлении с итоговым документом.",
            block_id=entry.entry_block_id,
        )

    for visual_id in anomalies.uncaptioned_visual_ids:
        _add_visual_issue(
            add,
            document,
            document.visuals.get(visual_id),
            visual_id,
            "uncaptioned-visual",
            ReportSeverity.MEDIUM,
            "Иллюстрация не имеет распознанной подписи.",
            "Добавьте подпись к иллюстрации, если этого требуют правила оформления.",
        )
    for block_id in anomalies.figure_captions_without_visual_ids:
        add(
            f"caption-without-visual:{block_id}",
            ReportCategory.FIGURES,
            ReportSeverity.MEDIUM,
            "Подпись рисунка не связана с найденным графическим объектом.",
            "Проверьте, что рисунок присутствует рядом с подписью и корректно распознаётся.",
            block_id=block_id,
        )
    for entity_id in anomalies.unreferenced_figure_ids:
        entity = next(
            (
                item
                for item in document.cross_ref_index.figures
                if item.entity_id == entity_id
            ),
            None,
        )
        add(
            f"unreferenced-figure:{entity_id}",
            ReportCategory.STRUCTURE,
            ReportSeverity.LOW,
            "На рисунок нет ссылки в основном тексте.",
            "Добавьте ссылку на рисунок в тексте или проверьте необходимость рисунка.",
            block_id=entity.caption_block_id if entity else None,
            page=entity.page_est if entity else None,
        )
    # поле может отсутствовать в промежуточных версиях схемы парсера
    for entity_id in getattr(anomalies, "unreferenced_table_ids", ()):
        entity = next(
            (
                item
                for item in document.cross_ref_index.tables
                if item.entity_id == entity_id
            ),
            None,
        )
        add(
            f"unreferenced-table:{entity_id}",
            ReportCategory.STRUCTURE,
            ReportSeverity.LOW,
            "На таблицу нет ссылки в основном тексте.",
            "Добавьте ссылку на таблицу в тексте или проверьте необходимость таблицы.",
            block_id=entity.caption_block_id if entity else None,
            page=entity.page_est if entity else None,
        )
    for issue in anomalies.figure_numbering_issues:
        _add_numbering_issue(add, issue)

    if anomalies.pdf_docx_mismatch_warning:
        add(
            "pdf-docx-mismatch",
            ReportCategory.DOCUMENT_INTEGRITY,
            ReportSeverity.HIGH,
            anomalies.pdf_docx_mismatch_warning,
            "Убедитесь, что PDF и DOCX получены из одной и той же версии документа.",
            source="parser",
        )

    assessments: list[RuleAssessment] = []
    if rule_report is not None:
        assessments = list(rule_report.assessments)
        engine_violations = [
            _build_rule_violation(blocks, rule_violation)
            for rule_violation in rule_report.violations
        ]
        violations.extend(_group_rule_violations(engine_violations))

    mode = getattr(document, "parse_mode", "docx_only")
    return _create_report(
        document.meta.filename,
        violations,
        generated_at or datetime.now(timezone.utc),
        _build_coverage(
            assessments,
            violations,
            mode,
            _pagination_source(document),
        ),
    )


def _pagination_source(document: object) -> PaginationSource:
    """источник пагинации документа: по нему видно, точные ли номера страниц.

    Поля в meta нет только у старых payload, для них источник считается
    неизвестным и отчёт говорит о страницах осторожно.
    """
    meta = getattr(document, "meta", None)
    value = getattr(meta, "pagination_source", None)
    if isinstance(value, str):
        return _PAGINATION_SOURCES.get(value, "unknown")
    return "unknown"


def _build_rule_violation(
    blocks: dict[str, BlockUnion],
    rule_violation: RuleViolation,
) -> Violation:
    """создаёт запись отчёта для одного нарушения движка"""
    category, severity, recommendation = _code_details(
        rule_violation.code, rule_violation.rule_id
    )
    recommendation = _rule_recommendation(rule_violation, recommendation)
    found = {}
    if rule_violation.code == "microtypography":
        found = {
            key: value
            for key, value in rule_violation.found.items()
            if isinstance(value, int) and value > 0
        }
    return Violation(
        id=rule_violation.violation_id,
        rule_id=rule_violation.rule_id,
        code=rule_violation.code,
        occurrences=rule_violation.occurrences,
        found=found,
        category=category,
        severity=severity,
        kind=rule_violation.kind,
        location=_engine_location(blocks, rule_violation),
        description=_engine_description(rule_violation),
        recommendation=recommendation,
        source="rule_engine",
        quote=_optional_text(rule_violation.quote),
        expected_text=_optional_text(rule_violation.expected_text),
        found_text=_optional_text(rule_violation.found_text),
    )


def _rule_recommendation(rule_violation: RuleViolation, default: str) -> str:
    """подбирает рекомендацию по правилу, а не только по коду требования.

    У кода ``heading_page_break`` два обратных правила: раздел должен начинаться
    с новой страницы, а параграф — нет. Код у них общий, поэтому рекомендация
    уточняется по ожидаемому тексту правила.
    """
    if _forbids_page_break(rule_violation):
        return "Не начинайте параграф с новой страницы."
    return default


def _forbids_page_break(rule_violation: RuleViolation) -> bool:
    """параграф не должен начинать новую страницу: правило обратно правилу раздела"""
    text = " ".join(
        value
        for value in (rule_violation.expected_text, rule_violation.message)
        if value
    ).lower()
    if "параграф" not in text:
        return False
    return "не долж" in text and "новой стран" in text


def _optional_text(value: Optional[str]) -> Optional[str]:
    """нормализует необязательный текст правила: пустая строка становится None"""
    if value is None:
        return None
    text = " ".join(value.split())
    return text or None


def _group_rule_violations(violations: list[Violation]) -> list[Violation]:
    """сворачивает однотипные нарушения одного правила в одну запись.

    Группировка — только представление: ``count`` хранит число исходных
    находок, ``locations`` — их полный список. Правила с числом находок
    меньше ``_GROUP_MIN_SIZE`` остаются отдельными записями, чтобы одиночные
    замечания не терялись в сводке.
    """
    by_rule: dict[str, list[Violation]] = {}
    order: list[str] = []
    for violation in violations:
        rule_id = violation.rule_id or violation.id
        if rule_id not in by_rule:
            by_rule[rule_id] = []
            order.append(rule_id)
        by_rule[rule_id].append(violation)

    result: list[Violation] = []
    for rule_id in order:
        items = by_rule[rule_id]
        if len(items) >= _GROUP_MIN_SIZE:
            result.append(_merge_rule_group(rule_id, items))
        else:
            result.extend(items)
    return result


def _microtypography_summary(found: dict[str, int]) -> str:
    """печатает суммы подтипов микротипографики в устойчивом порядке"""
    parts = [
        f"{_MICROTYPOGRAPHY_LABELS[key]} {found[key]}"
        for key in _MICROTYPOGRAPHY_ORDER
        if found.get(key, 0) > 0
    ]
    known = set(_MICROTYPOGRAPHY_ORDER)
    parts.extend(
        f"{key} {found[key]}"
        for key in sorted(found)
        if key not in known and isinstance(found[key], int) and found[key] > 0
    )
    return ", ".join(parts)


def _microtypography_span_example(found_text: str) -> Optional[str]:
    """извлекает первый span-пример из текста находки микротипографики.

    Чекер печатает примеры в конце ``found_text`` как ``(фрагмент; фрагмент)``;
    это реальные куски текста с ошибкой, в отличие от начала абзаца в location.
    """
    text = (found_text or "").rstrip()
    if not text.endswith(")"):
        return None
    start = text.rfind(" (")
    if start < 0:
        return None
    first = text[start + 2 : -1].split("; ", 1)[0].strip()
    return first or None


def _merge_rule_group(rule_id: str, items: list[Violation]) -> Violation:
    """собирает группу однотипных нарушений с полным списком адресов"""
    first = items[0]
    occurrences = sum(item.occurrences for item in items)
    found: dict[str, int] = {}
    if first.found:
        for item in items:
            for key, value in item.found.items():
                if isinstance(value, int):
                    found[key] = found.get(key, 0) + value
    description = (
        f"{first.description} Всего однотипных нарушений: {len(items)}."
    )
    subtype_summary = _microtypography_summary(found)
    if subtype_summary:
        base = first.description.split(". Обнаружено:", 1)[0].rstrip().rstrip(".")
        description = (
            f"{base}. Обнаружено: {subtype_summary}. "
            f"Всего однотипных нарушений: {len(items)}."
        )
    return first.model_copy(
        update={
            "id": f"group:{rule_id}",
            "count": len(items),
            "occurrences": occurrences,
            "found": found,
            "locations": [item.location for item in items],
            "description": description,
        }
    )


def _table_numbers(locations: Iterable[ViolationLocation]) -> list[int]:
    """извлекает номера таблиц из block_id вида ``tbl_0001_r0_c0_p0``"""
    numbers = {
        int(match.group(1))
        for location in locations
        if (match := _TABLE_BLOCK_RE.match(location.block_id or ""))
    }
    return sorted(numbers)


def _compact_number_ranges(numbers: list[int]) -> str:
    """сжимает последовательность номеров в диапазоны: 1, 3–6"""
    parts: list[str] = []
    start = previous = numbers[0]
    for number in numbers[1:]:
        if number == previous + 1:
            previous = number
            continue
        parts.append(str(start) if start == previous else f"{start}–{previous}")
        start = previous = number
    parts.append(str(start) if start == previous else f"{start}–{previous}")
    return ", ".join(parts)


def _table_range_label(locations: Iterable[ViolationLocation]) -> Optional[str]:
    """подпись с номерами таблиц, к которым относятся адреса группы"""
    numbers = _table_numbers(locations)
    if not numbers:
        return None
    if len(numbers) == 1:
        return f"таблица {numbers[0]}"
    return f"таблицы {_compact_number_ranges(numbers)}"


def _format_group_example(location: ViolationLocation) -> str:
    """форматирует один адрес группы для строки примеров в Markdown"""
    parts: list[str] = []
    if location.page_start is not None:
        parts.append(f"стр. {location.page_start}")
    elif location.section_idx is not None:
        parts.append("раздел документа")
    if location.text_excerpt:
        excerpt = location.text_excerpt
        if len(excerpt) > _GROUP_EXAMPLE_EXCERPT:
            excerpt = f"{excerpt[: _GROUP_EXAMPLE_EXCERPT - 3]}..."
        parts.append(f"«{_escape_markdown(excerpt)}»")
    return ", ".join(parts) or "весь документ"


_SEVERITY_TITLES = {
    ReportSeverity.CRITICAL: "критическое",
    ReportSeverity.HIGH: "высокое",
    ReportSeverity.MEDIUM: "среднее",
    ReportSeverity.LOW: "низкое",
}

_TECHNICAL_BLOCK_LIMIT = 5


def _format_technical(violation: Violation) -> str:
    """одна техническая строка с идентификаторами для инженера"""
    parts = []
    if violation.rule_id:
        parts.append(f"правило `{_escape_markdown(violation.rule_id)}`")
    else:
        parser_id = violation.id
        if violation.visual_id and parser_id.endswith(f":{violation.visual_id}"):
            parser_id = parser_id[: -(len(violation.visual_id) + 1)]
        parts.append(f"замечание парсера `{_escape_markdown(parser_id)}`")
    blocks: list[str] = []
    for location in [violation.location, *violation.locations]:
        block_id = location.block_id
        if block_id and block_id not in blocks:
            blocks.append(block_id)
    if blocks:
        shown = ", ".join(f"`{_escape_markdown(block)}`" for block in blocks[:5])
        if len(blocks) > _TECHNICAL_BLOCK_LIMIT:
            shown += f" … (всего {len(blocks)})"
        parts.append(("блок " if len(blocks) == 1 else "блоки ") + shown)
    if violation.visual_id:
        parts.append(f"объект `{_escape_markdown(violation.visual_id)}`")
    return "- Технически: " + ", ".join(parts)


def _format_single_violation(violation: Violation, number: int) -> list[str]:
    """запись об одной находке с человеческим заголовком"""
    return [
        "",
        f"#### Нарушение {number}",
        f"- Критичность: {_SEVERITY_TITLES[violation.severity]}",
        f"- Место: {_format_location(violation.location)}",
        f"- Описание: {_escape_markdown(violation.description)}",
        f"- Рекомендация: {_escape_markdown(violation.recommendation)}",
        _format_technical(violation),
    ]


def _format_grouped_violation(violation: Violation, number: int) -> list[str]:
    """формирует компактную Markdown-запись для группы однотипных нарушений"""
    limit = (
        _GROUP_TYPOGRAPHY_EXAMPLES_LIMIT
        if violation.found
        else _GROUP_EXAMPLES_LIMIT
    )
    examples = violation.locations[:limit]
    example_text = "; ".join(_format_group_example(item) for item in examples)
    if len(violation.locations) > limit:
        example_text += f"; … и ещё {len(violation.locations) - limit}"
    table_label = _table_range_label(violation.locations)
    subtype_summary = _microtypography_summary(violation.found)
    details = [item for item in (table_label, subtype_summary) if item]
    summary = (
        f"{violation.count} "
        f"{_plural(violation.count, 'нарушение', 'нарушения', 'нарушений')}"
    )
    if details:
        summary += f" ({', '.join(details)})"
    if example_text:
        summary += f", напр. {example_text}"
    return [
        "",
        f"#### Нарушение {number}",
        f"- Критичность: {_SEVERITY_TITLES[violation.severity]}",
        f"- {summary}",
        f"- Рекомендация: {_escape_markdown(violation.recommendation)}",
        _format_technical(violation),
    ]


def _engine_location(
    blocks: dict[str, BlockUnion],
    rule_violation: RuleViolation,
) -> ViolationLocation:
    """переносит адрес нарушения движка в модель адреса отчёта"""
    source = rule_violation.location
    excerpt = source.snippet or None
    if rule_violation.code == "microtypography":
        excerpt = _microtypography_span_example(rule_violation.found_text) or excerpt
    location = _location(
        blocks,
        source.block_id,
        source.page_start_est,
        excerpt,
    )
    page_end = source.page_end_est or location.page_end
    if source.block_id is not None:
        scope = "block"
    elif location.page_start is not None:
        scope = "page"
    elif source.section_idx is not None:
        scope = "section"
    else:
        scope = "document"
    return location.model_copy(
        update={
            "page_end": page_end,
            "section_idx": source.section_idx,
            "scope": scope,
        }
    )


def _unchecked_rule(item: RuleAssessment, mode: str) -> UncheckedRule:
    """описывает непроверенное правило причиной и готовым текстом.

    Если правило отсутствует в матрице достоверности, причина не выдумывается:
    текст явно говорит, что запись отсутствует, и что требование нужно
    проверить вручную. Молчаливая подмена причины ``no_objects`` выглядела бы
    как штатное объяснение, хотя матрица о правиле ничего не знает.
    """
    reason_kind: UncheckedReason = "no_objects"
    matrix_gap = False
    fallback_reason = (
        "причина не описана в матрице достоверности — проверьте требование "
        "вручную"
    )
    try:
        reason_kind = unchecked_reason(item.rule_id, mode, code=item.code)
    except ValueError:
        reason_kind = "format_limit"
        matrix_gap = True
    except UnknownRuleEvidenceError:
        reason_kind = "no_objects"
        matrix_gap = True
    try:
        reason = unchecked_hint(
            item.rule_id, mode, reason=reason_kind, code=item.code
        ).manual_check
    except (UnknownRuleEvidenceError, ValueError):
        matrix_gap = True
        reason = fallback_reason
    if matrix_gap:
        reason = fallback_reason
    return UncheckedRule(
        rule_id=item.rule_id,
        code=item.code,
        reason_kind=reason_kind,
        reason=reason,
        observed_text=item.observed_text,
        confidence=item.confidence,
    )


def _build_coverage(
    assessments: Iterable[RuleAssessment],
    violations: Iterable[Violation],
    mode: str,
    pagination_source: PaginationSource = "unknown",
) -> ReportCoverage:
    """считает покрытие правил и типы замечаний движка.

    ``errors``/``warnings``/``advice`` считают только находки движка правил:
    аномалии парсера (скрытый текст, комментарии, отслеживаемые правки) — это
    дефекты документа, а не вердикт нормоконтроля, поэтому в типы замечаний
    они не входят и остаются только в ``groups`` и ``summary``.
    """
    items = list(assessments)
    violation_items = list(violations)
    status_counts = Counter(item.status for item in items)
    kind_counts: Counter[FindingKind] = Counter()
    rule_findings = 0
    parser_findings = 0
    for violation in violation_items:
        if violation.source == "rule_engine":
            kind_counts[violation.kind] += violation.count
            rule_findings += violation.count
        else:
            parser_findings += violation.count
    unchecked_rules = [
        _unchecked_rule(item, mode)
        for item in items
        if item.status == "not_assessed"
    ]
    return ReportCoverage(
        rules_assessed=len(items),
        passed=status_counts["pass"],
        failed=status_counts["fail"],
        not_assessed=status_counts["not_assessed"],
        not_assessed_rules=[
            NotAssessedRule(
                rule_id=item.rule_id,
                code=item.code,
                observed_text=item.observed_text,
                confidence=item.confidence,
            )
            for item in items
            if item.status == "not_assessed"
        ],
        errors=kind_counts["error"],
        warnings=kind_counts["warning"],
        advice=kind_counts["advice"],
        unchecked=len(unchecked_rules),
        unchecked_rules=unchecked_rules,
        rule_findings=rule_findings,
        parser_findings=parser_findings,
        parse_mode=mode,
        pagination_source=pagination_source,
    )


def _add_comment(add, comment: CommentArtifact) -> None:
    """добавляет в отчёт оставленный комментарий"""
    add(
        f"comment:{comment.comment_id}",
        ReportCategory.REVIEW_ARTIFACTS,
        ReportSeverity.MEDIUM,
        f"В документе остался комментарий: {comment.comment_body}",
        "Разрешите или удалите комментарий перед передачей чистовой версии.",
        block_id=comment.block_id,
        page=comment.page_est,
        excerpt=comment.commented_text,
    )


def _add_block_id_issues(
    add,
    block_ids: list[str],
    rule_id: str,
    category: ReportCategory,
    severity: ReportSeverity,
    description: str,
    recommendation: str,
) -> None:
    """добавляет в отчёт отдельный пункт для каждой блочной аномалии"""
    for block_id in block_ids:
        add(
            f"{rule_id}:{block_id}",
            category,
            severity,
            description,
            recommendation,
            block_id=block_id,
        )


_VISUAL_KIND_LABELS = {
    "raster_image": "рисунок",
    "vector_shape": "рисунок",
    "shape_group_canvas": "рисунок",
    "smart_art": "рисунок",
    "vml_legacy": "рисунок",
    "chart": "диаграмма",
    "ole_object": "объект",
}


def _visual_label(
    document: ParsedDocxDocument,
    visual: Optional[VisualObject],
    visual_id: str,
) -> str:
    """человеческая подпись объекта: номер подписи или «рисунок без подписи»"""
    entity = next(
        (
            item
            for item in document.cross_ref_index.figures
            if item.target_object_id == visual_id
            or (
                visual is not None
                and visual.caption_block_id is not None
                and item.caption_block_id == visual.caption_block_id
            )
        ),
        None,
    )
    if entity is not None:
        word = "таблица" if entity.entity_type == "table" else "рисунок"
        return f"{word} {entity.number_str}".strip()
    kind = visual.visual_kind if visual is not None else None
    return f"{_VISUAL_KIND_LABELS.get(kind, 'объект')} без подписи"


def _add_visual_issue(
    add,
    document: ParsedDocxDocument,
    visual: Optional[VisualObject],
    visual_id: str,
    rule_id: str,
    severity: ReportSeverity,
    description: str,
    recommendation: str,
) -> None:
    """добавляет аномалию объекта и определяет место содержащего его блока"""
    add(
        f"{rule_id}:{visual_id}",
        ReportCategory.FIGURES,
        severity,
        description,
        recommendation,
        block_id=visual.parent_block_id if visual else None,
        page=visual.page_est if visual else None,
        excerpt=_visual_label(document, visual, visual_id),
        visual_id=visual_id,
    )


_NUMBERING_ENTITY_FORMS = {
    "figure": ("рисунка", "рисунков"),
    "table": ("таблицы", "таблиц"),
    "appendix": ("приложения", "приложений"),
}


def _add_numbering_issue(add, issue: FigureNumberingIssue) -> None:
    """добавляет нарушение нумерации подписи рисунка, таблицы или приложения"""
    # поле entity_type может отсутствовать в промежуточных версиях схемы парсера
    entity_type = getattr(issue, "entity_type", "figure") or "figure"
    entity_single, entity_plural = _NUMBERING_ENTITY_FORMS.get(
        entity_type, _NUMBERING_ENTITY_FORMS["figure"]
    )
    is_table = entity_type == "table"
    issue_descriptions = {
        "duplicate": f"Обнаружен повтор номера подписи {entity_single}.",
        "gap": f"В последовательности номеров {entity_plural} обнаружен пропуск.",
        "out_of_order": (
            f"Номер подписи {entity_single} нарушает порядок нумерации."
        ),
    }
    add(
        (
            f"{'table' if is_table else 'figure'}-numbering:"
            f"{issue.issue_kind}:{issue.caption_block_id or issue.number_str}"
        ),
        ReportCategory.CAPTIONS if is_table else ReportCategory.FIGURES,
        ReportSeverity.MEDIUM,
        (f"{issue_descriptions[issue.issue_kind]} Номер: {issue.number_str}."),
        f"Проверьте сквозную нумерацию подписей {entity_plural}.",
        block_id=issue.caption_block_id,
        excerpt=(
            f"Предыдущий номер: {issue.previous_number_str}"
            if issue.previous_number_str
            else None
        ),
    )


def _create_report(
    document_name: str,
    violations: list[Violation],
    generated_at: datetime,
    coverage: ReportCoverage,
) -> ViolationReport:
    """группирует замечания по типу и категории, считает сводные показатели"""
    grouped: dict[tuple[FindingKind, ReportCategory], list[Violation]] = {}
    for violation in violations:
        grouped.setdefault((violation.kind, violation.category), []).append(violation)
    groups = [
        ViolationGroup(
            kind=kind,
            category=category,
            title=_category_title(category),
            violations=items,
        )
        for (kind, category), items in grouped.items()
    ]
    kind_order = {kind: index for index, (kind, _, _) in enumerate(_KIND_SECTIONS)}
    groups.sort(key=lambda group: kind_order[group.kind])
    severity_counts: Counter[ReportSeverity] = Counter()
    for item in violations:
        severity_counts[item.severity] += item.count
    total_violations = sum(item.count for item in violations)
    return ViolationReport(
        document_name=document_name,
        generated_at=generated_at,
        summary=ViolationSummary(
            total_violations=total_violations,
            critical=severity_counts[ReportSeverity.CRITICAL],
            high=severity_counts[ReportSeverity.HIGH],
            medium=severity_counts[ReportSeverity.MEDIUM],
            low=severity_counts[ReportSeverity.LOW],
        ),
        coverage=coverage,
        groups=groups,
        parse_mode=coverage.parse_mode,
    )


def _index_blocks(blocks: list[BlockUnion]) -> dict[str, BlockUnion]:
    """индексирует блоки верхнего уровня и содержимое ячеек таблиц по ID"""
    result: dict[str, BlockUnion] = {}
    pending = list(blocks)
    while pending:
        block = pending.pop()
        result[block.block_id] = block
        if isinstance(block, TableBlock):
            for row in block.rows:
                for cell in row.cells:
                    pending.extend(cell.blocks)
    return result


def _location(
    blocks: dict[str, BlockUnion],
    block_id: Optional[str],
    page: Optional[int],
    excerpt: Optional[str],
) -> ViolationLocation:
    """определяет блок, оценочную страницу и фрагмент текста для нарушения"""
    block = blocks.get(block_id) if block_id else None
    if isinstance(block, ParagraphBlock):
        page_start = page or block.page_start_est
        page_end = block.page_end_est if page is None else page
        text_excerpt = excerpt or block.text_visible.strip() or None
    elif isinstance(block, TableBlock):
        page_start = page or block.page_start_est
        page_end = block.page_end_est if page is None else page
        text_excerpt = excerpt or None
    else:
        page_start = page
        page_end = page
        text_excerpt = excerpt
    if text_excerpt:
        text_excerpt = text_excerpt.replace("\n", " ").strip()
        if len(text_excerpt) > 240:
            text_excerpt = f"{text_excerpt[:237]}..."
    return ViolationLocation(
        block_id=block_id,
        page_start=page_start,
        page_end=page_end,
        text_excerpt=text_excerpt,
        scope="block" if block_id else "document",
    )


def _unique_labels(rules: Iterable[UncheckedRule]) -> list[str]:
    """короткие названия объектов проверки без повторов, в порядке правил"""
    labels: list[str] = []
    seen: set[str] = set()
    for rule in rules:
        label = unchecked_label(rule.rule_id, code=rule.code)
        if label not in seen:
            seen.add(label)
            labels.append(label)
    return labels


def _numbered(labels: list[str]) -> str:
    """нумерует список для фразы «проверьте вручную»"""
    return "; ".join(f"{index}) {label}" for index, label in enumerate(labels, 1))


def _plural(count: int, one: str, few: str, many: str) -> str:
    """согласует существительное с числом: 1 правило, 2 правила, 5 правил"""
    if count % 10 == 1 and count % 100 != 11:
        return one
    if 2 <= count % 10 <= 4 and not 12 <= count % 100 <= 14:
        return few
    return many


def _empty_paragraphs_description(count: int) -> str:
    """описывает серию пустых абзацев с согласованием числа"""
    if count == 1:
        return "Обнаружен пустой абзац."
    word = _plural(count, "пустой абзац", "пустых абзаца", "пустых абзацев")
    return f"Обнаружено {count} {word} подряд."


def _format_unchecked_section(coverage: ReportCoverage) -> list[str]:
    """человеческий блок «Не проверено» с разбиением причин"""
    rules = coverage.unchecked_rules
    if not rules:
        return ["Все правила удалось проверить автоматически."]
    kinds = len(_unique_labels(rules))
    lines = [
        f"Не проверено автоматически: {coverage.unchecked} "
        f"{_plural(coverage.unchecked, 'правило', 'правила', 'правил')} "
        f"({kinds} {_plural(kinds, 'вид', 'вида', 'видов')} требований)."
    ]
    format_limit = [rule for rule in rules if rule.reason_kind == "format_limit"]
    no_objects = [rule for rule in rules if rule.reason_kind == "no_objects"]
    if format_limit:
        labels = _unique_labels(format_limit)
        if coverage.parse_mode in ("pdf_only", "docx_pdf"):
            intro = "В PDF нельзя проверить"
            advice = "загрузите DOCX для полной проверки или проверьте вручную"
        else:
            intro = "В выбранном формате нельзя проверить"
            advice = "проверьте вручную"
        lines.extend(
            [
                "",
                f"{intro} следующие пункты — {advice}: {_numbered(labels)}.",
            ]
        )
    if no_objects:
        labels = _unique_labels(no_objects)
        lines.extend(
            [
                "",
                (
                    "В документе нет объектов для проверки — проверьте вручную: "
                    f"{_numbered(labels)}."
                ),
            ]
        )
    lines.extend(["", "Технически:"])
    for rule in rules:
        lines.append(
            f"- правило `{_escape_markdown(rule.rule_id)}` — "
            f"{_escape_markdown(rule.reason)}"
        )
    return lines


def _category_title(category: ReportCategory) -> str:
    """возвращает отображаемое название категории"""
    return _CATEGORY_TITLES[category]


def _format_location(location: ViolationLocation) -> str:
    """форматирует место нарушения для вывода в Markdown"""
    if (
        location.scope == "document"
        and location.page_start is None
        and not location.text_excerpt
    ):
        return "весь документ"
    parts = []
    if location.page_start is not None:
        if location.page_end and location.page_end != location.page_start:
            parts.append(f"стр. {location.page_start}–{location.page_end}")
        else:
            parts.append(f"стр. {location.page_start}")
    if location.section_idx is not None and location.page_start is None:
        parts.append("раздел документа")
    if location.text_excerpt:
        parts.append(f"«{_escape_markdown(location.text_excerpt)}»")
    return ", ".join(parts) or "весь документ"


def _escape_markdown(value: str) -> str:
    """экранирует спецсимволы Markdown и переносы строк в извлечённом тексте"""
    return value.replace("\\", "\\\\").replace("|", "\\|").replace("\n", " ")
