"""Проверки правил заголовков: уровни, нумерация и оформление.

Тесты собирают минимальные DOCX с явными заголовками (стиль Heading1 и
outlineLvl) и проверяют, что каждое правило заголовков ловит ровно свою ошибку:
перескок уровня, разрыв нумерации, неверную глубину номера, точку в конце и
регистр. Все ограничения задаются данными правила, а не кодом движка.
"""
from __future__ import annotations

from conftest import DocxPackageBuilder
from parser.docx.pipeline import DocxParserPipeline
from parser.core.schema import (
    DocumentMeta,
    DocumentTreeNode,
    GlobalSettings,
    HeadingMetadata,
    PageCountInfo,
    ParagraphBlock,
    ParagraphPropertiesEffective,
    ParsedDocxDocument,
    ThemeData,
)
from rule_engine import RuleCheckReport, RuleEngine, RuleSet

TEXT = """
<w:p><w:r><w:t>Основной текст документа, оформленный по требованиям</w:t></w:r></w:p>
"""


def _heading(text: str, level: int = 1, align: str = "center") -> str:
    """Собирает абзац заголовка заданного уровня и выравнивания."""
    if level == 1:
        props = f'<w:pStyle w:val="Heading1"/><w:jc w:val="{align}"/>'
    else:
        props = f'<w:outlineLvl w:val="{level - 1}"/><w:jc w:val="{align}"/>'
    return f"<w:p><w:pPr>{props}</w:pPr><w:r><w:t>{text}</w:t></w:r></w:p>"


def _parse(builder: DocxPackageBuilder, body: str) -> ParsedDocxDocument:
    """Собирает DOCX из тела и возвращает результат разбора."""
    builder.set_body(body)
    return DocxParserPipeline(builder.build("headings.docx")).parse()


def _check(builder: DocxPackageBuilder, body: str, rule: dict) -> RuleCheckReport:
    """Прогоняет документ по набору из одного правила."""
    document = _parse(builder, body)
    ruleset = RuleSet.model_validate(
        {"ruleset_id": "headings", "ruleset_version": "1.0.0", "rules": [rule]}
    )
    return RuleEngine(ruleset).check(document)


def _levels_rule(**overrides: object) -> dict:
    rule = {
        "rule_id": "heading_levels",
        "code": "heading_levels",
        "message": "Иерархия заголовков",
        "target": {"scope": "headings"},
        "params": {"first_level": 1},
    }
    rule.update(overrides)
    return rule


def _numbering_rule(**overrides: object) -> dict:
    rule = {
        "rule_id": "heading_numbering",
        "code": "heading_numbering",
        "message": "Нумерация заголовков",
        "target": {"scope": "headings"},
        "params": {"number_ending": "any", "require_number_for_roles": []},
    }
    rule.update(overrides)
    return rule


def _format_rule(**overrides: object) -> dict:
    rule = {
        "rule_id": "heading_format",
        "code": "heading_format",
        "message": "Оформление заголовка",
        "target": {"scope": "headings"},
        "params": {"trailing_dot": "forbid"},
    }
    rule.update(overrides)
    return rule


def test_skipped_heading_level_is_reported(docx_builder: DocxPackageBuilder) -> None:
    """Переход с первого уровня сразу на третий нарушает иерархию."""
    body = _heading("1 Название раздела") + _heading("1.1.1 Пункт", level=3)

    report = _check(docx_builder, body, _levels_rule())

    assert report.summary.violations_total == 1
    violation = report.violations[0]
    assert violation.code == "heading_levels"
    assert violation.expected == {"max_level_after_previous": 2}
    assert violation.found == {"level": 3}


def test_skipped_levels_can_be_allowed(docx_builder: DocxPackageBuilder) -> None:
    """Флаг allow_skipped_levels снимает требование смежных уровней."""
    body = _heading("1 Название раздела") + _heading("1.1.1 Пункт", level=3)

    report = _check(
        docx_builder,
        body,
        _levels_rule(params={"allow_skipped_levels": True}),
    )

    assert report.summary.violations_total == 0


def test_first_heading_must_start_from_configured_level(
    docx_builder: DocxPackageBuilder,
) -> None:
    """Документ, начинающийся с подраздела, получает нарушение стартового уровня."""
    body = _heading("1.1 Подраздел без раздела", level=2) + TEXT

    report = _check(docx_builder, body, _levels_rule())

    assert report.summary.violations_total == 1
    assert report.violations[0].expected == {"first_level": 1}
    assert report.violations[0].found == {"level": 2}


def test_heading_deeper_than_max_level_is_reported(
    docx_builder: DocxPackageBuilder,
) -> None:
    """Заголовок глубже max_level нарушает ограничение вложенности."""
    body = (
        _heading("1 Раздел")
        + _heading("1.1 Подраздел", level=2)
        + _heading("1.1.1 Пункт", level=3)
        + _heading("1.1.1.1 Подпункт", level=4)
    )

    report = _check(docx_builder, body, _levels_rule(params={"max_level": 3}))

    assert report.summary.violations_total == 1
    assert report.violations[0].found == {"level": 4}
    assert report.violations[0].expected == {"max_level": 3}


def test_exclude_roles_hides_appendix_subtree(docx_builder: DocxPackageBuilder) -> None:
    """Приложение исключается из проверки вместе со своим поддеревом."""
    body = (
        _heading("1 Раздел")
        + _heading("ПРИЛОЖЕНИЕ А")
        + _heading("1.9 Пункт внутри приложения", level=3)
    )
    rule = _numbering_rule()

    without_exclusion = _check(docx_builder, body, rule)
    with_exclusion = _check(
        docx_builder,
        body,
        {
            **rule,
            "target": {"scope": "headings", "exclude_roles": ["appendix"]},
        },
    )

    assert without_exclusion.summary.violations_total == 1
    assert without_exclusion.summary.objects_checked == 3
    assert with_exclusion.summary.violations_total == 0
    assert with_exclusion.summary.objects_checked == 1

def test_numbering_gap_is_reported(docx_builder: DocxPackageBuilder) -> None:
    """Пропуск в нумерации разделов сообщает ожидаемый следующий номер."""
    body = _heading("1 Первый раздел") + _heading("3 Третий раздел")

    report = _check(docx_builder, body, _numbering_rule())

    assert report.summary.violations_total == 1
    violation = report.violations[0]
    assert violation.expected == {"next_section_number": "2"}
    assert violation.found == {"section_number": "3"}


def test_subsection_number_must_start_with_parent_number(
    docx_builder: DocxPackageBuilder,
) -> None:
    """Подраздел с чужим номером родителя получает нарушение."""
    body = _heading("1 Первый раздел") + _heading("2.1 Чужой подраздел", level=2)

    report = _check(docx_builder, body, _numbering_rule())

    assert report.summary.violations_total == 1
    assert report.violations[0].expected == {"parent_number": "1"}
    assert report.violations[0].found == {"section_number": "2.1"}


def test_number_depth_must_match_heading_level(docx_builder: DocxPackageBuilder) -> None:
    """Номер глубины 3 у заголовка второго уровня нарушает соответствие."""
    body = _heading("1 Раздел") + _heading("1.1.1 Пункт", level=2)

    report = _check(
        docx_builder,
        body,
        _numbering_rule(
            params={
                "check_sequence": False,
                "check_parent_number": False,
                "require_number_for_roles": [],
            }
        ),
    )

    assert report.summary.violations_total == 1
    violation = report.violations[0]
    assert violation.expected == {"number_depth": 2}
    assert violation.found == {"number_depth": 3, "section_number": "1.1.1"}


def test_required_number_for_role_is_reported(docx_builder: DocxPackageBuilder) -> None:
    """Если роль обязана быть пронумерована, заголовок без номера нарушает правило."""
    body = _heading("Анализ предметной области") + TEXT

    report = _check(
        docx_builder,
        body,
        _numbering_rule(params={"require_number_for_roles": ["main_chapter"]}),
    )

    assert report.summary.violations_total == 1
    assert report.violations[0].found == {"section_number": None}
    assert report.violations[0].found_text == "номер не найден"


def test_number_ending_requirement_is_checked(docx_builder: DocxPackageBuilder) -> None:
    """Требование к точке после номера проверяет запись номера."""
    body = _heading("1.1. Подраздел", level=2)

    without_dot = _check(
        docx_builder,
        body,
        _numbering_rule(
            params={
                "check_sequence": False,
                "check_parent_number": False,
                "number_ending": "without_dot",
                "require_number_for_roles": [],
            }
        ),
    )
    with_dot = _check(
        docx_builder,
        body,
        _numbering_rule(
            params={
                "check_sequence": False,
                "check_parent_number": False,
                "number_ending": "with_dot",
                "require_number_for_roles": [],
            }
        ),
    )

    assert without_dot.summary.violations_total == 1
    assert without_dot.violations[0].expected == {"number_ending": "without_dot"}
    assert with_dot.summary.violations_total == 0


def test_trailing_dot_in_heading_is_reported(docx_builder: DocxPackageBuilder) -> None:
    """Точка в конце заголовка ловится при требовании trailing_dot=forbid."""
    body = _heading("1 Раздел с точкой.") + TEXT

    report = _check(docx_builder, body, _format_rule())

    assert report.summary.violations_total == 1
    assert report.violations[0].expected == {"trailing_dot": "forbid"}
    assert report.violations[0].found == {"trailing_dot": "require"}


def test_required_trailing_dot_is_reported(docx_builder: DocxPackageBuilder) -> None:
    """Отсутствие обязательной точки в конце заголовка тоже нарушение."""
    body = _heading("1 Раздел без точки") + TEXT

    report = _check(docx_builder, body, _format_rule(params={"trailing_dot": "require"}))

    assert report.summary.violations_total == 1
    assert report.violations[0].found == {"trailing_dot": "forbid"}


def test_uppercase_requirement_is_checked(docx_builder: DocxPackageBuilder) -> None:
    """Заголовок со строчными буквами не проходит требование uppercase."""
    body = _heading("1 Раздел со строчными") + TEXT

    report = _check(docx_builder, body, _format_rule(params={"case": "uppercase"}))

    assert report.summary.violations_total == 1
    assert report.violations[0].expected == {"case": "uppercase"}
    assert report.violations[0].found == {"case": "capitalized"}


def test_capitalized_requirement_rejects_uppercase_heading(
    docx_builder: DocxPackageBuilder,
) -> None:
    """Полностью прописной заголовок не считается набранным с прописной буквы."""
    body = _heading("1 РАЗДЕЛ ЦЕЛИКОМ ПРОПИСНЫМИ") + TEXT

    report = _check(docx_builder, body, _format_rule(params={"case": "capitalized"}))

    assert report.summary.violations_total == 1
    assert report.violations[0].found == {"case": "uppercase"}


def test_heading_alignment_is_checked(docx_builder: DocxPackageBuilder) -> None:
    """Выравнивание заголовка сравнивается с effective_props.alignment."""
    body = _heading("1 Раздел по левому краю", align="left") + TEXT

    report = _check(docx_builder, body, _format_rule(params={"alignment": "center"}))

    assert report.summary.violations_total == 1
    assert report.violations[0].expected == {"alignment": "center"}
    assert report.violations[0].found == {"alignment": "left"}


def test_heading_rules_ignore_body_paragraphs(docx_builder: DocxPackageBuilder) -> None:
    """Обычные абзацы не проверяются правилами заголовков."""
    body = _heading("1 Раздел") + TEXT + "<w:p><w:r><w:t>Абзац с точкой.</w:t></w:r></w:p>"

    report = _check(docx_builder, body, _format_rule(params={"alignment": "center"}))

    assert report.summary.violations_total == 0
    assert report.summary.objects_checked == 1


def test_alignment_by_role_allows_left_chapters_and_centers_intro(
    docx_builder: DocxPackageBuilder,
) -> None:
    """Калибровка МПГУ (#28): главы и подразделы слева, введение — по центру.

    Регрессия ложных срабатываний: в работах МПГУ главы и подразделы
    выровнены по левому краю (с абзацным отступом), а введение, заключение и
    титулы — по центру. Правило с alignment_by_role принимает оба варианта
    для main_chapter/sub_section и по-прежнему требует центр для остальных
    ролей: правое подразделение и введение слева остаются нарушениями.
    """
    body = (
        _heading("ВВЕДЕНИЕ", 1, "center")
        + TEXT
        + _heading("1 Раздел", 1, "left")
        + TEXT
        + _heading("1.1 Подраздел", 2, "left")
        + TEXT
        + _heading("1.2 Подраздел", 2, "right")
        + TEXT
        + _heading("ЗАКЛЮЧЕНИЕ", 1, "left")
        + TEXT
    )
    rule = _format_rule(
        params={
            "alignment": "center",
            "alignment_by_role": {
                "main_chapter": ["left", "both", "center"],
                "sub_section": ["left", "both", "center"],
            },
        }
    )

    report = _check(docx_builder, body, rule)

    assert report.summary.violations_total == 2
    found = {v.location.snippet: v.found["alignment"] for v in report.violations}
    assert found == {"1.2 Подраздел": "right", "ЗАКЛЮЧЕНИЕ": "left"}
    expected = {v.location.snippet: v.expected["alignment"] for v in report.violations}
    assert expected["1.2 Подраздел"] == ["left", "both", "center"]
    assert expected["ЗАКЛЮЧЕНИЕ"] == "center"


def test_alignment_by_role_rejects_unknown_role() -> None:
    """Словарь ролей валидируется схемой: опечатка в роли не проходит молча."""
    import pytest
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        RuleSet.model_validate(
            {
                "ruleset_id": "headings",
                "ruleset_version": "1.0.0",
                "rules": [
                    _format_rule(
                        params={"alignment_by_role": {"main_chaptr": ["left"]}}
                    )
                ],
            }
        )


def _pdf_heading_document(alignment: str, lines: int) -> ParsedDocxDocument:
    """Синтетический PDF-only документ с одним заголовком-главой."""
    return ParsedDocxDocument(
        parse_mode="pdf_only",
        meta=DocumentMeta(filename="vkr.pdf", file_sha256="0" * 64),
        settings=GlobalSettings(),
        theme=ThemeData(),
        page_count=PageCountInfo(
            total_pages=3, method="geometric_estimation", confidence="medium"
        ),
        blocks=[
            ParagraphBlock(
                block_id="p1",
                section_idx=0,
                container_type="body",
                page_start_est=3,
                page_end_est=3,
                text_raw="1 Проектирование интерфейсов",
                text_visible="1 Проектирование интерфейсов",
                heading_info=HeadingMetadata(
                    detection_confidence="structural_keyword_match",
                    heading_kind="structural_unnumbered",
                    level=1,
                    clean_title_text="Проектирование интерфейсов",
                ),
                pdf_total_lines_count=lines,
                effective_props=ParagraphPropertiesEffective(
                    alignment=alignment,  # type: ignore[arg-type]
                    alignment_source="pdf_estimate",
                ),
            )
        ],
        document_tree=[
            DocumentTreeNode(
                node_id="n1",
                title="1 Проектирование интерфейсов",
                level=1,
                semantic_role="main_chapter",
                page_start_est=3,
                page_end_est=3,
                heading_block_id="p1",
                direct_block_ids=["p1"],
            )
        ],
    )


def test_pdf_single_line_heading_estimated_right_matches_allowed_both() -> None:
    """PDF: однострочный заголовок, выключенный по ширине, оценён как right.

    Парсер помечает однострочную последнюю строку выключенного абзаца с
    красной строкой как «right». Если роль допускает «both», это не нарушение;
    для многострочного заголовка и для роли без «both» оценка остаётся в силе.
    """
    ruleset = RuleSet.model_validate(
        {
            "ruleset_id": "headings",
            "ruleset_version": "1.0.0",
            "rules": [
                _format_rule(
                    params={
                        "alignment": "center",
                        "alignment_by_role": {
                            "main_chapter": ["left", "both", "center"]
                        },
                    }
                )
            ],
        }
    )
    engine = RuleEngine(ruleset)

    single = engine.check(_pdf_heading_document("right", 1))
    multi = engine.check(_pdf_heading_document("right", 3))
    strict = RuleEngine(
        RuleSet.model_validate(
            {
                "ruleset_id": "headings",
                "ruleset_version": "1.0.0",
                "rules": [_format_rule(params={"alignment": "center"})],
            }
        )
    ).check(_pdf_heading_document("right", 1))

    assert single.summary.violations_total == 0
    assert multi.summary.violations_total == 1
    assert multi.violations[0].found == {"alignment": "right"}
    assert strict.summary.violations_total == 1


def test_mpgu_profile_declares_calibrated_heading_and_caption_alignment() -> None:
    """Профиль МПГУ фиксирует калибровку #28 и #52 в данных правил."""
    from rule_engine import load_profile_ruleset

    ruleset = load_profile_ruleset("mpgu")

    heading = ruleset.get_rule("heading_alignment")
    caption = ruleset.get_rule("caption_format_tables")
    assert heading is not None and caption is not None
    assert heading.params.alignment == "center"
    assert heading.params.alignment_by_role["main_chapter"] == [
        "left",
        "both",
        "center",
    ]
    assert heading.params.alignment_by_role["sub_section"] == [
        "left",
        "both",
        "center",
    ]
    assert "appendix" in heading.target.exclude_roles
    assert caption.params.alignment == "center"
    assert caption.params.capitalize_first_letter is True
