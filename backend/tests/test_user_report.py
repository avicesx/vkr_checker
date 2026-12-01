"""Тесты пользовательского Markdown-отчёта.

Отчёт читает автор работы, а не разработчик: в тексте не должно быть кодов
правил и идентификаторов блоков, формулировки безличные, а однотипные находки
сведены в один пункт. Проверяется и точность мест: для DOCX номера страниц
примерные, для PDF и совместного разбора — точные.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import get_args

from violation_reports import (
    ReportCategory,
    ReportSeverity,
    Violation,
    ViolationGroup,
    ViolationLocation,
    ViolationReport,
    render_user_markdown,
)
from rule_engine.rules import RuleCode
from violation_reports.report import (
    NotAssessedRule,
    ReportCoverage,
    UncheckedRule,
    ViolationSummary,
)
from violation_reports.titles import PARSER_TITLES, RULE_TITLES

_WHEN = datetime(2026, 11, 6, tzinfo=timezone.utc)
_BLOCK_ID = "p_" + "00001"


def _location(
    *,
    page: int | None = 4,
    excerpt: str | None = "Фрагмент текста документа.",
    block_id: str = _BLOCK_ID,
    scope: str = "block",
) -> ViolationLocation:
    """создаёт адрес находки с номером страницы и цитатой"""
    return ViolationLocation(
        block_id=block_id,
        section_idx=0,
        page_start=page,
        page_end=page,
        text_excerpt=excerpt,
        scope=scope,
    )


def _violation(
    *,
    rule_id: str = "font_body_text",
    code: str | None = "font",
    count: int = 1,
    identifier: str | None = None,
    category: ReportCategory = ReportCategory.FORMATTING,
    severity: ReportSeverity = ReportSeverity.HIGH,
    kind: str = "error",
    pages: tuple[int, ...] = (4,),
    excerpt: str | None = "Фрагмент текста документа.",
    description: str = "Оформление не соответствует требованию.",
    recommendation: str = "Проверьте оформление по методичке.",
    expected_text: str | None = "шрифт 14 pt",
    found_text: str | None = "шрифт 12 pt",
    quote: str | None = None,
    found: dict[str, int] | None = None,
    source: str = "rule_engine",
    document_level: bool = False,
) -> Violation:
    """создаёт замечание отчёта без обращения к парсеру и движку правил"""
    if document_level:
        locations = [
            _location(page=None, excerpt=None, block_id="", scope="document")
        ]
    else:
        locations = [
            _location(
                page=page,
                excerpt=excerpt,
                block_id=f"p_{3100 + index:05d}",
            )
            for index, page in enumerate(pages)
        ]
    return Violation(
        id=identifier or f"{rule_id}:{_BLOCK_ID}",
        rule_id=rule_id if source == "rule_engine" else None,
        code=code if source == "rule_engine" else None,
        count=count,
        occurrences=count,
        found=found or {},
        category=category,
        severity=severity,
        kind=kind,  # type: ignore[arg-type]
        location=locations[0],
        locations=locations,
        description=description,
        recommendation=recommendation,
        source=source,
        quote=quote,
        expected_text=expected_text if source == "rule_engine" else None,
        found_text=found_text if source == "rule_engine" else None,
    )


def _report(
    violations: list[Violation],
    *,
    parse_mode: str = "docx_only",
    pagination_source: str | None = None,
    unchecked: list[UncheckedRule] | None = None,
    not_assessed: list[NotAssessedRule] | None = None,
) -> ViolationReport:
    """собирает отчёт с готовыми замечаниями, режимом разбора и источником страниц"""
    groups: list[ViolationGroup] = []
    for violation in violations:
        matching = [
            group
            for group in groups
            if group.category is violation.category and group.kind == violation.kind
        ]
        if matching:
            matching[0].violations.append(violation)
        else:
            groups.append(
                ViolationGroup(
                    category=violation.category,
                    title="",
                    kind=violation.kind,
                    violations=[violation],
                )
            )
    severity_counts = {
        ReportSeverity.CRITICAL: 0,
        ReportSeverity.HIGH: 0,
        ReportSeverity.MEDIUM: 0,
        ReportSeverity.LOW: 0,
    }
    for violation in violations:
        severity_counts[violation.severity] += violation.count
    unchecked_rules = list(unchecked or [])
    not_assessed_rules = list(not_assessed or [])
    source = pagination_source or (
        "pdf_exact" if parse_mode in ("pdf_only", "docx_pdf") else "geometric_fallback"
    )
    rule_kinds = {"error": 0, "warning": 0, "advice": 0}
    parser_findings = 0
    for violation in violations:
        if violation.source == "rule_engine":
            rule_kinds[violation.kind] += violation.count
        else:
            parser_findings += violation.count
    coverage = ReportCoverage(
        pagination_source=source,
        errors=rule_kinds["error"],
        warnings=rule_kinds["warning"],
        advice=rule_kinds["advice"],
        rule_findings=sum(rule_kinds.values()),
        parser_findings=parser_findings,
        rules_assessed=len(unchecked_rules) + len(not_assessed_rules),
        not_assessed=len(not_assessed_rules),
        not_assessed_rules=not_assessed_rules,
        unchecked=len(unchecked_rules),
        unchecked_rules=unchecked_rules,
        parse_mode=parse_mode,  # type: ignore[arg-type]
    )
    return ViolationReport(
        document_name="Иванов_А_А_Пояснительная_записка.docx",
        generated_at=_WHEN,
        summary=ViolationSummary(
            total_violations=sum(violation.count for violation in violations),
            critical=severity_counts[ReportSeverity.CRITICAL],
            high=severity_counts[ReportSeverity.HIGH],
            medium=severity_counts[ReportSeverity.MEDIUM],
            low=severity_counts[ReportSeverity.LOW],
        ),
        coverage=coverage,
        groups=groups,
        parse_mode=parse_mode,  # type: ignore[arg-type]
    )


def _render(violations: list[Violation], **kwargs: object) -> str:
    """рендерит отчёт по списку замечаний"""
    return render_user_markdown(_report(violations, **kwargs))  # type: ignore[arg-type]


def test_report_has_no_technical_identifiers() -> None:
    """в тексте нет кодов правил, идентификаторов блоков и служебных пометок"""
    violations = [
        _violation(rule_id="font_table_cells", code="font", count=2),
        _violation(
            rule_id="figure-numbering",
            code="caption_numbering",
            category=ReportCategory.FIGURES,
            identifier="figure-numbering:duplicate:tbl_0042",
            count=1,
        ),
        _violation(
            rule_id=None,  # type: ignore[arg-type]
            code=None,
            identifier="empty-paragraphs:p_0012:p_0020",
            source="parser",
            category=ReportCategory.FORMATTING,
            severity=ReportSeverity.LOW,
            kind="advice",
            description="Обнаружен пустой абзац.",
            recommendation="Удалите пустые абзацы.",
            excerpt=None,
        ),
    ]
    markdown = _render(violations)

    for fragment in (
        "font_table_cells",
        "figure-numbering",
        "empty-paragraphs",
        _BLOCK_ID,
        "p_0012",
        "tbl_0042",
        "rule_id",
        "block_id",
        "source",
    ):
        assert fragment not in markdown
    assert "_" not in markdown
    assert ": " not in markdown


def test_report_is_impersonal() -> None:
    """формулировки безличные, без местоимений и скобок"""
    violations = [
        _violation(count=3),
        _violation(
            rule_id="margin",
            code="margin",
            category=ReportCategory.PAGE_LAYOUT,
            severity=ReportSeverity.MEDIUM,
            kind="warning",
            expected_text="правое поле 20 мм",
            found_text="правое поле 15 мм",
        ),
    ]
    markdown = _render(violations)

    assert markdown.startswith("# Проверка документа «")
    assert "Найдено 4 замечания." in markdown
    assert "Обнаружено — шрифт 12 pt, требуется — шрифт 14 pt." in markdown
    assert "Что сделать — Проверьте оформление по методичке." in markdown
    for banned in (" я ", " мы ", "нашёл", "нашел", "нашла", "мной", "автором"):
        assert banned not in markdown
    assert "(" not in markdown
    assert ")" not in markdown
    assert " - " not in markdown


def test_many_findings_group_into_rules() -> None:
    """633 находки трёх правил дают три пункта, а не 633"""
    violations = [
        _violation(rule_id="font_table_cells", code="font", count=400),
        _violation(
            rule_id="alignment_table_cells",
            code="alignment",
            count=200,
            expected_text="выравнивание по левому краю",
            found_text="выравнивание по центру",
        ),
        _violation(
            rule_id="list_format_default",
            code="list_format",
            count=33,
            expected_text="маркер — дефис",
            found_text="маркер — цифра",
        ),
    ]
    markdown = _render(violations)

    assert "Найдено 633 замечания." in markdown
    assert markdown.count("### ") == 3
    assert "Найдено 400 замечаний." in markdown
    assert "Найдено 200 замечаний." in markdown
    assert "Найдено 33 замечания." in markdown


def test_places_are_approximate_for_docx_only() -> None:
    """для DOCX номера страниц примерные"""
    violations = [_violation(pages=(4, 6, 8))]

    assert "Места — примерно стр. 4, 6, 8." in _render(violations)


def test_places_are_exact_for_pdf_and_mixed_modes() -> None:
    """при подтверждённой PDF пагинации номера страниц точные"""
    violations = [_violation(pages=(4, 6, 8))]

    for mode in ("pdf_only", "docx_pdf"):
        markdown = _render(violations, parse_mode=mode, pagination_source="pdf_exact")
        assert "Места — стр. 4, 6, 8." in markdown
        assert "примерно" not in markdown


def test_places_are_approximate_for_geometric_fallback_in_docx_pdf() -> None:
    """в docx_pdf без сверки с PDF страницы из геометрии, значит примерные"""
    violations = [_violation(pages=(4, 6, 8))]

    markdown = _render(
        violations, parse_mode="docx_pdf", pagination_source="geometric_fallback"
    )

    assert "Места — примерно стр. 4, 6, 8." in markdown
    assert "Места — стр." not in markdown


def test_places_are_approximate_for_native_docx_breaks() -> None:
    """маркеры разрыва Word тоже не дают точных номеров страниц"""
    violations = [_violation(pages=(4,))]

    markdown = _render(
        violations, parse_mode="docx_pdf", pagination_source="docx_native_breaks"
    )

    assert "Места — примерно стр. 4." in markdown


def test_places_are_limited_to_six_numbers() -> None:
    """в строке мест не больше шести номеров, остальные сведены в счётчик"""
    violations = [_violation(pages=tuple(range(1, 11)))]

    markdown = _render(violations)

    assert "Места — примерно стр. 1, 2, 3, 4, 5, 6 и ещё 4." in markdown


def test_parser_findings_have_no_requirement_line() -> None:
    """у находок парсера нет строки требования, а описание печатается по одной находке"""
    single = _render(
        [
            _violation(
                rule_id=None,  # type: ignore[arg-type]
                code=None,
                identifier="hidden-text:" + _BLOCK_ID,
                source="parser",
                severity=ReportSeverity.MEDIUM,
                kind="warning",
                description="Обнаружен скрытый текст.",
                recommendation="Удалите скрытый текст.",
            )
        ]
    )
    series = _render(
        [
            _violation(
                rule_id=None,  # type: ignore[arg-type]
                code=None,
                identifier="empty-paragraphs:p_0012:p_0020",
                source="parser",
                severity=ReportSeverity.LOW,
                kind="advice",
                description="Обнаружен пустой абзац.",
                recommendation="Удалите пустые абзацы.",
                excerpt=None,
            ),
            _violation(
                rule_id=None,  # type: ignore[arg-type]
                code=None,
                identifier="empty-paragraphs:p_0040:p_0041",
                source="parser",
                severity=ReportSeverity.LOW,
                kind="advice",
                description="Обнаружен пустой абзац.",
                recommendation="Удалите пустые абзацы.",
                excerpt=None,
            ),
        ]
    )

    assert "требуется —" not in single
    assert "Обнаружен скрытый текст." in single
    assert "Скрытый текст" in single
    assert "Найдено 2 замечания." in series
    assert "требуется —" not in series
    assert "Обнаружен пустой абзац." not in series


def test_titles_come_from_title_registry() -> None:
    """заголовки пунктов берутся из словаря названий, а не из кодов"""
    violations = [
        _violation(rule_id="font_body_text", code="font", count=2),
        _violation(
            rule_id="page_margins",
            code="margin",
            category=ReportCategory.PAGE_LAYOUT,
            severity=ReportSeverity.MEDIUM,
            kind="warning",
        ),
        _violation(
            rule_id="bibliography_order",
            code="bibliography_order",
            category=ReportCategory.BIBLIOGRAPHY,
            severity=ReportSeverity.LOW,
            kind="advice",
        ),
    ]
    markdown = _render(violations)

    assert "### Шрифт основного текста" in markdown
    assert "### Поля страницы" in markdown
    assert "### Порядок нумерации источников" in markdown


def test_unknown_rule_falls_back_to_requirement_text() -> None:
    """неизвестное правило получает очищенный текст требования"""
    violations = [
        _violation(
            rule_id="custom_layout_rule",
            code=None,
            description="Требование оформления не выполнено",
            expected_text="Абзац оформлен по образцу методички (без отступа)",
        )
    ]
    markdown = _render(violations)

    assert "### Абзац оформлен по образцу методички, без отступа" in markdown
    assert "custom_layout_rule" not in markdown


def test_intro_breakdown_matches_total_with_parser_findings() -> None:
    """сумма частей вводной строки равна общему числу замечаний"""
    markdown = _render(
        [
            _violation(count=3, pages=(4, 5, 6)),
            _violation(
                rule_id="font_table", code="font", kind="warning", pages=(7,)
            ),
            _violation(
                rule_id=None,  # type: ignore[arg-type]
                code=None,
                identifier="hidden-text:" + _BLOCK_ID,
                source="parser",
                severity=ReportSeverity.MEDIUM,
                kind="warning",
                description="Обнаружен скрытый текст.",
                recommendation="Удалите скрытый текст.",
            ),
        ]
    )
    intro = markdown.splitlines()[2]

    assert "Найдено 4 замечания" in intro
    assert "Ошибок — 3" in intro
    assert "предупреждений — 1" in intro
    assert "Отдельно — 1 замечание парсера к документу." in intro


def test_single_finding_reads_as_one() -> None:
    """число и название согласованы: одно замечание, один пустой абзац"""
    markdown = _render(
        [
            _violation(
                rule_id=None,  # type: ignore[arg-type]
                code=None,
                identifier="empty-paragraphs:p_0012:p_0013",
                source="parser",
                severity=ReportSeverity.LOW,
                kind="advice",
                description="Обнаружен пустой абзац.",
                recommendation="Удалите пустые абзацы.",
                excerpt=None,
            )
        ]
    )

    assert "Найдено 1 замечание." in markdown
    assert "Обнаружен пустой абзац." in markdown
    assert "1 пустых абзацев" not in markdown


def test_start_section_lists_three_most_important_items() -> None:
    """блок «С чего начать» ставит ошибки выше предупреждений и советов"""
    violations = [
        _violation(
            rule_id="list_format_default",
            code="list_format",
            count=50,
            severity=ReportSeverity.LOW,
            kind="advice",
        ),
        _violation(
            rule_id="heading_alignment",
            code="heading_format",
            count=10,
            category=ReportCategory.STRUCTURE,
            severity=ReportSeverity.MEDIUM,
            kind="warning",
        ),
        _violation(rule_id="font_body_text", code="font", count=2),
        _violation(
            rule_id="alignment_table_cells",
            code="alignment",
            count=1,
            category=ReportCategory.STRUCTURE,
        ),
    ]
    markdown = _render(violations)
    start = markdown.split("## С чего начать", 1)[1].split("\n## ", 1)[0]

    assert start.count("\n1. ") == 1
    assert start.count("\n2. ") == 1
    assert start.count("\n3. ") == 1
    assert start.count("\n4. ") == 0
    assert start.index("Шрифт основного текста") < start.index("Выравнивание в таблицах")
    assert start.index("Выравнивание в таблицах") < start.index("Выравнивание заголовков")
    assert "Оформление перечислений" not in start


def test_document_level_items_get_their_own_section() -> None:
    """общие замечания ко всему документу стоят отдельным разделом до плана работ"""
    violations = [
        _violation(
            rule_id="required_sections_chapters",
            code="required_sections",
            category=ReportCategory.STRUCTURE,
            document_level=True,
            expected_text="не более 3 основных глав",
            found_text="основных глав — 5",
        ),
        _violation(rule_id="font_body_text", code="font", count=2),
    ]
    markdown = _render(violations)

    assert "## Замечания ко всему документу" in markdown
    assert markdown.index("## Замечания ко всему документу") < markdown.index(
        "## С чего начать"
    )
    document_section = markdown.split("## Замечания ко всему документу", 1)[1].split(
        "\n## ", 1
    )[0]
    assert "### Состав и число глав" in document_section
    assert "### Шрифт основного текста" not in document_section
    assert "## Структура документа" not in markdown
    assert "## Оформление" in markdown


def test_document_wide_codes_are_reported_once_for_the_whole_document() -> None:
    """поля страниц и число источников стоят только в разделе для всего документа"""
    violations = [
        _violation(
            rule_id="page_margins",
            code="margin",
            category=ReportCategory.PAGE_LAYOUT,
            expected_text="правое поле 20 мм",
            found_text="правое поле 15 мм",
            pages=(1,),
        ),
        _violation(
            rule_id="bibliography_count",
            code="bibliography_count",
            category=ReportCategory.BIBLIOGRAPHY,
            expected_text="источников не меньше 35",
            found_text="источников в списке — 16",
        ),
        _violation(rule_id="font_body_text", code="font", count=2),
    ]
    markdown = _render(violations)
    document_section = markdown.split("## Замечания ко всему документу", 1)[1].split(
        "\n## ", 1
    )[0]

    assert "### Поля страницы" in document_section
    assert "### Число источников" in document_section
    assert "## Разметка страниц" not in markdown
    assert "## Список литературы и ссылки на источники" not in markdown
    assert markdown.count("### Поля страницы") == 1
    assert markdown.count("### Число источников") == 1
    assert "Места — " not in document_section


def test_rule_with_findings_is_not_listed_as_unchecked() -> None:
    """правило с находками не попадает в ручную проверку из-за непроверенной части"""
    not_assessed = [
        NotAssessedRule(
            rule_id="microtypography_footnotes",
            code="microtypography",
            observed_text="сноски не размечены в разборе",
        )
    ]
    violations = [
        _violation(
            rule_id="microtypography_prose",
            code="microtypography",
            count=3,
            found={"wrong_quotes": 3},
            expected_text="кавычки-ёлочки",
            found_text="прямые кавычки",
        )
    ]
    markdown = _render(violations, not_assessed=not_assessed)

    assert "### Кавычки, тире и пробелы" in markdown
    assert "## Что проверить руками" not in markdown


def test_paragraph_page_break_reads_opposite_to_section() -> None:
    """раздел и параграф получают разные рекомендации по разрыву страницы"""
    violations = [
        _violation(
            rule_id="heading_page_break",
            code="heading_page_break",
            category=ReportCategory.STRUCTURE,
            kind="warning",
            recommendation="Начинайте структурный раздел с новой страницы.",
            expected_text="раздел должен начинаться с новой страницы",
            found_text="раздел начинается на текущей странице",
        ),
        _violation(
            rule_id="heading_page_break_subsection",
            code="heading_page_break",
            category=ReportCategory.STRUCTURE,
            kind="warning",
            recommendation="Не начинайте параграф с новой страницы.",
            expected_text="параграф не должен начинаться с новой страницы",
            found_text="параграф начинается на странице 19",
        ),
    ]
    markdown = _render(violations)

    assert "Что сделать — Не начинайте параграф с новой страницы." in markdown
    assert "Что сделать — Начинайте структурный раздел с новой страницы." in markdown


def test_microtypography_uses_subtype_counts() -> None:
    """микротипографика показывает подтипы и их число, а не перечень фрагментов"""
    violations = [
        _violation(
            rule_id="microtypography_nbsp",
            code="microtypography",
            count=5,
            found={"missing_nbsp": 3, "wrong_quotes": 2},
            found_text="лишние пробелы (43 с; таблице 1; рис. 2)",
            expected_text="неразрывные пробелы в числах и ссылках",
        )
    ]
    markdown = _render(violations)

    assert "кавычки 2" in markdown
    assert "неразрывные пробелы 3" in markdown
    assert "43 с" not in markdown


def test_examples_are_limited_to_two() -> None:
    """примеров не больше двух, повторяющиеся цитаты не дублируются"""
    violations = [
        _violation(pages=(4,), excerpt="Первый фрагмент текста."),
        _violation(pages=(5,), excerpt="Второй фрагмент текста."),
        _violation(pages=(6,), excerpt="Третий фрагмент текста."),
    ]
    markdown = _render(violations)

    assert "Пример — «Первый фрагмент текста»." in markdown
    assert "Ещё пример — «Второй фрагмент текста»." in markdown
    assert "Третий фрагмент текста" not in markdown


def test_manual_section_lists_unchecked_rules() -> None:
    """непроверенные правила попадают в раздел для ручной проверки"""
    unchecked = [
        UncheckedRule(
            rule_id="toc",
            code="toc",
            reason_kind="format_limit",
            reason="оглавление не восстановлено из разметки",
        ),
        UncheckedRule(
            rule_id="footnote_numbering",
            code="footnote_numbering",
            reason_kind="no_objects",
            reason="сноски не найдены в разборе",
        ),
    ]
    markdown = _render([_violation()], unchecked=unchecked)
    section = markdown.split("## Что проверить руками", 1)[1]

    assert "## Что проверить руками" in markdown
    assert "Автоматическая проверка не охватила 2 правила." in section
    assert "- Состав оглавления — " in section
    assert "- Нумерация сносок — " in section
    assert "toc" not in section


def test_manual_section_is_absent_when_everything_is_checked() -> None:
    """если непроверенных правил нет, раздела для ручной проверки нет"""
    markdown = _render([_violation()])

    assert "## Что проверить руками" not in markdown


def test_not_assessed_rules_are_listed_by_hand() -> None:
    """правила без нужных данных тоже попадают в ручную проверку"""
    not_assessed = [
        NotAssessedRule(
            rule_id="title_page_content",
            code="title_page_content",
            observed_text="титульный лист не распознан",
        )
    ]
    markdown = _render([_violation()], not_assessed=not_assessed)

    assert "## Что проверить руками" in markdown
    assert "- Титульный лист — " in markdown


def test_empty_report_states_no_findings() -> None:
    """пустой отчёт сообщает об отсутствии замечаний без пустых разделов"""
    markdown = _render([])

    assert "Замечаний не найдено." in markdown
    assert "## С чего начать" not in markdown
    assert "### " not in markdown


def test_every_contract_code_has_human_title() -> None:
    """у каждого кода контракта есть человеческое название без технических знаков"""
    codes = set(get_args(RuleCode))

    assert codes == set(RULE_TITLES)
    assert len(codes) == 49
    for title in RULE_TITLES.values():
        assert title
        assert "_" not in title
        assert ":" not in title


def test_parser_finding_prefixes_have_human_titles() -> None:
    """все префиксы находок парсера из отчёта названы по-человечески"""
    prefixes = {
        "track-change",
        "comment",
        "empty-paragraphs",
        "hidden-text",
        "embedded-object",
        "broken-field",
        "shaded-background",
        "non-black-text",
        "toc-page-number",
        "uncaptioned-visual",
        "caption-without-visual",
        "unreferenced-figure",
        "unreferenced-table",
        "figure-numbering",
        "table-numbering",
        "pdf-docx-mismatch",
    }

    assert prefixes <= set(PARSER_TITLES)
    for title in PARSER_TITLES.values():
        assert title
        assert "_" not in title
