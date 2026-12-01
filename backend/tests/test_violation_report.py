from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Iterable, Sequence

from parser.core.schema import (
    CommentArtifact,
    DocumentAnomalies,
    DocumentMeta,
    FigureNumberingIssue,
    GlobalSettings,
    NumberedCaptionEntity,
    ParagraphBlock,
    ParsedDocxDocument,
    ThemeData,
    TrackChangeArtifact,
    VisualObject,
)
from rule_engine.findings import (
    DocumentRef,
    RuleAssessment,
    RuleCheckReport,
    Violation as RuleViolation,
    ViolationLocation as RuleViolationLocation,
    build_summary,
)
from rule_engine.verification import unchecked_hint
from violation_reports import (
    ReportCategory,
    ReportSeverity,
    Violation,
    ViolationReport,
    build_violation_report,
)


def _sample_parser_result() -> ParsedDocxDocument:
    """создаёт тестовые данные парсера с примерами нарушений"""
    paragraph = ParagraphBlock(
        block_id="p-12",
        section_idx=0,
        page_start_est=4,
        page_end_est=4,
        text_raw="Проверочный фрагмент.",
        text_visible="Проверочный фрагмент.",
    )
    return ParsedDocxDocument(
        meta=DocumentMeta(filename="sample-thesis.docx", file_sha256="test-hash"),
        settings=GlobalSettings(),
        theme=ThemeData(),
        blocks=[paragraph],
        anomalies=DocumentAnomalies(
            unaccepted_track_changes=[
                TrackChangeArtifact(
                    artifact_type="insertion",
                    author="Test author",
                    block_id="p-12",
                    page_est=4,
                    text_snippet="новая фраза",
                )
            ],
            leftover_comments=[
                CommentArtifact(
                    comment_id="comment-1",
                    block_id="p-12",
                    page_est=4,
                    commented_text="Проверочный фрагмент.",
                    comment_body="Проверить формулировку",
                )
            ],
            hidden_text_block_ids=["p-12"],
        ),
    )


def _assessment(
    rule_id: str,
    code: str,
    status: str,
    *,
    expected_text: str = "требование методички",
    observed_text: str = "фактическое оформление",
    confidence: str = "medium",
) -> RuleAssessment:
    """создаёт оценку правила с заданным статусом"""
    return RuleAssessment(
        rule_id=rule_id,
        code=code,
        status=status,
        expected_text=expected_text,
        observed_text=observed_text,
        confidence=confidence,
    )


def _rule_violation(
    rule_id: str,
    code: str,
    *,
    address: str = "p-12",
    block_id: str | None = "p-12",
    section_idx: int | None = None,
    page_start_est: int | None = 4,
    page_end_est: int | None = None,
    snippet: str = "Проверочный фрагмент.",
    message: str = "Требование оформления не выполнено",
    expected_text: str = "требование методички",
    found_text: str = "фактическое оформление",
    found: dict[str, int] | None = None,
    occurrences: int = 1,
    severity: str = "error",
    evidence: str = "exact",
) -> RuleViolation:
    """создаёт нарушение движка с адресом для проверки отчёта"""
    return RuleViolation(
        violation_id=f"{rule_id}:{address}",
        rule_id=rule_id,
        code=code,
        severity=severity,
        evidence=evidence,
        message=message,
        location=RuleViolationLocation(
            block_id=block_id,
            section_idx=section_idx,
            page_start_est=page_start_est,
            page_end_est=page_end_est,
            snippet=snippet,
        ),
        expected={},
        found=found or {},
        expected_text=expected_text,
        found_text=found_text,
        occurrences=occurrences,
    )


def _rule_report(
    violations: Sequence[RuleViolation] = (),
    assessments: Iterable[RuleAssessment] = (),
) -> RuleCheckReport:
    """собирает отчёт движка для передачи в адаптер отчёта"""
    violation_list = list(violations)
    return RuleCheckReport(
        ruleset_id="test-ruleset",
        ruleset_version="1.0.0",
        parser_schema_version="3.0.0",
        document=DocumentRef(
            filename="sample-thesis.docx",
            file_sha256="test-hash",
        ),
        summary=build_summary(violation_list, rules_applied=0, objects_checked=0),
        violations=violation_list,
        assessments=list(assessments),
        passed=not any(item.kind == "error" for item in violation_list),
    )


def _violations_by_id(report: ViolationReport) -> dict[str, Violation]:
    """индексирует нарушения отчёта по их идентификаторам"""
    return {
        violation.id: violation
        for group in report.groups
        for violation in group.violations
    }


def _rule_engine_violations(report: ViolationReport) -> list[Violation]:
    """возвращает записи отчёта, созданные по нарушениям движка"""
    return [
        violation
        for group in report.groups
        for violation in group.violations
        if violation.source == "rule_engine"
    ]


def test_report_groups_test_findings_and_counts_severity() -> None:
    """группирует примеры нарушений по категории и критичности"""
    rule_report = _rule_report(
        [
            _rule_violation(
                "font_body_text",
                "font",
                expected_text="Times New Roman, 14 pt",
                found_text="Arial, 12 pt",
            )
        ],
        [
            _assessment("font_body_text", "font", "fail"),
            _assessment(
                "line_spacing",
                "line_spacing",
                "not_assessed",
                expected_text="1.5",
                observed_text="not enough lines",
                confidence="low",
            ),
            _assessment(
                "page_size_a4",
                "page_format",
                "pass",
                expected_text="A4",
                observed_text="A4",
                confidence="high",
            ),
        ],
    )
    report = build_violation_report(
        _sample_parser_result(),
        rule_report,
        generated_at=datetime(2026, 11, 6, tzinfo=timezone.utc),
    )

    assert report.document_name == "sample-thesis.docx"
    assert report.summary.total_violations == 4
    assert report.summary.high == 2
    assert report.summary.medium == 2
    assert report.summary.low == 0
    assert report.summary.critical == 0
    assert {group.category for group in report.groups} == {
        ReportCategory.REVIEW_ARTIFACTS,
        ReportCategory.DOCUMENT_INTEGRITY,
        ReportCategory.FORMATTING,
    }

    hidden_text = next(
        violation
        for group in report.groups
        for violation in group.violations
        if violation.id == "hidden-text:p-12"
    )
    assert hidden_text.severity == ReportSeverity.HIGH
    assert hidden_text.location.block_id == "p-12"
    assert hidden_text.location.page_start == 4
    assert hidden_text.location.text_excerpt == "Проверочный фрагмент."

    engine_violation = _violations_by_id(report)["font_body_text:p-12"]
    assert engine_violation.source == "rule_engine"
    assert engine_violation.category == ReportCategory.FORMATTING
    assert engine_violation.location.block_id == "p-12"
    assert engine_violation.location.page_start == 4
    assert "Ожидалось: Times New Roman, 14 pt" in engine_violation.description
    assert "Обнаружено: Arial, 12 pt" in engine_violation.description

    assert report.coverage.rules_assessed == 3
    assert report.coverage.passed == 1
    assert report.coverage.failed == 1
    assert report.coverage.not_assessed == 1
    assert [item.rule_id for item in report.coverage.not_assessed_rules] == [
        "line_spacing"
    ]


def test_report_serializes_to_json_and_renders_markdown() -> None:
    """проверяет JSON-представление отчёта и его вывод в Markdown"""
    report = build_violation_report(
        _sample_parser_result(),
        generated_at=datetime(2026, 11, 6, tzinfo=timezone.utc),
    )

    json_report = report.model_dump(mode="json")
    markdown_report = report.to_markdown()

    assert json_report["summary"]["total_violations"] == 3
    assert json_report["coverage"]["rules_assessed"] == 0
    assert json_report["groups"][0]["violations"][0]["location"]["page_start"] == 4
    assert "# Отчёт о нарушениях: sample-thesis.docx" in markdown_report
    assert "## Артефакты рецензирования" in markdown_report
    assert "#### Нарушение 1" in markdown_report
    assert "- Место: стр. 4" in markdown_report
    assert "- Описание:" in markdown_report
    assert "- Рекомендация:" in markdown_report
    assert "- Технически: замечание парсера" in markdown_report
    assert "- Покрытие правил: проверено — 0" in markdown_report


def test_empty_result_has_zero_summary_and_markdown_notice() -> None:
    """проверяет отчёт без нарушений, не создавая фиктивных групп"""
    document = _sample_parser_result()
    document.anomalies = DocumentAnomalies()

    report = build_violation_report(
        document,
        _rule_report(),
        generated_at=datetime(2026, 11, 6, tzinfo=timezone.utc),
    )

    assert report.summary.total_violations == 0
    assert report.groups == []
    assert report.coverage.rules_assessed == 0
    assert "Нарушений не найдено." in report.to_markdown()


def test_new_rule_families_fall_into_own_categories() -> None:
    """новые семейства правил попадают в свои категории отчёта"""
    document = _sample_parser_result()
    document.anomalies = DocumentAnomalies()

    rule_report = _rule_report(
        [
            _rule_violation("bibliography_link", "bibliography_link", address="b1"),
            _rule_violation("bibliography_cited", "bibliography_cited", address="b2"),
            _rule_violation(
                "bibliography_format", "bibliography_format", address="b3"
            ),
            _rule_violation("caption_numbering", "caption_numbering", address="c1"),
            _rule_violation("caption_format", "caption_format", address="c2"),
            _rule_violation("caption_reference", "caption_reference", address="c3"),
            _rule_violation("alignment", "alignment", address="a1"),
        ]
    )
    report = build_violation_report(
        document,
        rule_report,
        generated_at=datetime(2026, 11, 6, tzinfo=timezone.utc),
    )

    violations = _violations_by_id(report)
    assert violations["bibliography_link:b1"].category == ReportCategory.BIBLIOGRAPHY
    assert violations["bibliography_cited:b2"].category == ReportCategory.BIBLIOGRAPHY
    assert violations["bibliography_format:b3"].category == ReportCategory.BIBLIOGRAPHY
    assert violations["caption_numbering:c1"].category == ReportCategory.CAPTIONS
    assert violations["caption_format:c2"].category == ReportCategory.CAPTIONS
    assert violations["caption_reference:c3"].category == ReportCategory.CAPTIONS
    assert violations["alignment:a1"].category == ReportCategory.FORMATTING

    titles = {group.category: group.title for group in report.groups}
    assert titles[ReportCategory.BIBLIOGRAPHY] == "Список литературы и ссылки на источники"
    assert titles[ReportCategory.CAPTIONS] == "Подписи рисунков и таблиц"


def test_table_without_reference_adds_violation() -> None:
    """таблица без ссылки в основном тексте даёт нарушение отчёта"""
    document = _sample_parser_result()
    document.anomalies = DocumentAnomalies(unreferenced_table_ids=["tbl-2"])
    document.cross_ref_index.tables = [
        NumberedCaptionEntity(
            entity_id="tbl-2",
            entity_type="table",
            caption_block_id="p-12",
            page_est=7,
            prefix_word="Таблица",
            number_str="2",
            numbering_scheme="continuous_arabic",
            title_text="Результаты измерений",
        )
    ]

    report = build_violation_report(
        document,
        generated_at=datetime(2026, 11, 6, tzinfo=timezone.utc),
    )

    violation = _violations_by_id(report)["unreferenced-table:tbl-2"]
    assert violation.category == ReportCategory.STRUCTURE
    assert violation.severity == ReportSeverity.LOW
    assert violation.location.block_id == "p-12"
    assert violation.location.page_start == 7
    assert "таблицу" in violation.description


def test_table_numbering_duplicate_adds_violation() -> None:
    """дубль номера подписи таблицы даёт нарушение категории подписей"""
    document = _sample_parser_result()
    document.anomalies = DocumentAnomalies(
        figure_numbering_issues=[
            FigureNumberingIssue(
                issue_kind="duplicate",
                number_str="3",
                caption_block_id="p-12",
                previous_number_str="3",
                entity_type="table",
            ),
            FigureNumberingIssue(
                issue_kind="duplicate",
                number_str="5",
                previous_number_str="5",
            ),
        ]
    )

    report = build_violation_report(
        document,
        generated_at=datetime(2026, 11, 6, tzinfo=timezone.utc),
    )

    violations = _violations_by_id(report)
    table_violation = violations["table-numbering:duplicate:p-12"]
    assert table_violation.category == ReportCategory.CAPTIONS
    assert table_violation.severity == ReportSeverity.MEDIUM
    assert "подписи таблицы" in table_violation.description
    assert "подписей таблиц" in table_violation.recommendation

    figure_violation = violations["figure-numbering:duplicate:5"]
    assert figure_violation.category == ReportCategory.FIGURES
    assert "подписи рисунка" in figure_violation.description


def test_new_rule_ids_inherit_category_from_kind() -> None:
    """rule_id без отдельного маппинга получает категорию по code правила"""
    document = _sample_parser_result()
    document.anomalies = DocumentAnomalies()

    rule_report = _rule_report(
        [
            _rule_violation(
                "bibliography_page_number_outdated",
                "bibliography_format",
                address="b1",
            ),
            _rule_violation(
                "caption_alignment_left", "caption_format", address="c1"
            ),
            _rule_violation("table_cell_font_size", "font", address="t1"),
            _rule_violation("font_table_cells", "font", address="t2"),
        ]
    )
    report = build_violation_report(
        document,
        rule_report,
        generated_at=datetime(2026, 11, 6, tzinfo=timezone.utc),
    )

    violations = _violations_by_id(report)
    bibliography = violations["bibliography_page_number_outdated:b1"]
    caption = violations["caption_alignment_left:c1"]
    table = violations["table_cell_font_size:t1"]
    font = violations["font_table_cells:t2"]

    assert bibliography.category == ReportCategory.BIBLIOGRAPHY
    assert caption.category == ReportCategory.CAPTIONS
    assert table.category == ReportCategory.FORMATTING
    assert font.category == ReportCategory.FORMATTING
    for violation in (bibliography, caption, table, font):
        assert "Не выполнено требование оформления" not in violation.description
        assert violation.recommendation


def test_every_engine_violation_becomes_one_addressed_entry() -> None:
    """ZERO LOSS: каждое нарушение движка — отдельная запись отчёта с адресом"""
    document = _sample_parser_result()
    engine_violations = [
        _rule_violation("font_body_text", "font", address="p-12"),
        _rule_violation(
            "indent_first_line",
            "indent",
            address="p-13",
            block_id="p-13",
            page_start_est=5,
            snippet="Второй абзац.",
        ),
        _rule_violation(
            "page_margins",
            "margin",
            address="section:0",
            block_id=None,
            section_idx=0,
            page_start_est=None,
            snippet="",
        ),
        _rule_violation(
            "heading_numbering",
            "heading_numbering",
            address="section:7",
            block_id=None,
            page_start_est=7,
            page_end_est=8,
            snippet="",
        ),
        _rule_violation(
            "bibliography_cited",
            "bibliography_cited",
            address="entry:3",
            block_id=None,
            page_start_est=11,
            snippet="Иванов И. И. ...",
        ),
    ]
    rule_report = _rule_report(engine_violations)
    report = build_violation_report(
        document,
        rule_report,
        generated_at=datetime(2026, 11, 6, tzinfo=timezone.utc),
    )

    entries = _rule_engine_violations(report)
    assert len(entries) == len(engine_violations) == 5
    assert report.summary.total_violations == 3 + 5

    by_id = _violations_by_id(report)
    for source in engine_violations:
        entry = by_id[source.violation_id]
        assert entry.source == "rule_engine"
        assert entry.description
        assert entry.recommendation

    first = by_id["font_body_text:p-12"]
    assert first.location.block_id == "p-12"
    assert first.location.page_start == 4
    assert first.location.scope == "block"

    indent = by_id["indent_first_line:p-13"]
    assert indent.location.block_id == "p-13"
    assert indent.location.page_start == 5
    assert indent.location.text_excerpt == "Второй абзац."

    margins = by_id["page_margins:section:0"]
    assert margins.location.scope == "section"
    assert margins.location.section_idx == 0
    assert margins.location.page_start is None

    heading = by_id["heading_numbering:section:7"]
    assert heading.location.scope == "page"
    assert heading.location.page_start == 7
    assert heading.location.page_end == 8

    bibliography = by_id["bibliography_cited:entry:3"]
    assert bibliography.location.page_start == 11
    assert bibliography.location.text_excerpt == "Иванов И. И. ..."

    markdown_report = report.to_markdown()
    assert "правило `font_body_text`, блок `p-12`" in markdown_report
    assert "стр. 5, «Второй абзац.»" in markdown_report
    assert "раздел документа" in markdown_report
    assert "- Покрытие правил: проверено — 0" in markdown_report


def test_repeated_rule_violations_are_grouped_without_losing_addresses() -> None:
    """ZERO LOSS: группа хранит все адреса, а summary считает исходные находки"""
    document = _sample_parser_result()
    document.anomalies = DocumentAnomalies()
    engine_violations = [
        _rule_violation(
            "alignment_table_cells",
            "alignment",
            address=f"tbl_{table:04d}_r0_c{cell}_p0",
            block_id=f"tbl_{table:04d}_r0_c{cell}_p0",
            page_start_est=5 + table,
            snippet=f"Ячейка {table}-{cell}",
        )
        for table in (1, 2)
        for cell in range(6)
    ]
    report = build_violation_report(
        document,
        _rule_report(engine_violations),
        generated_at=datetime(2026, 11, 6, tzinfo=timezone.utc),
    )

    entries = _rule_engine_violations(report)
    assert len(entries) == 1
    grouped = entries[0]
    assert grouped.id == "group:alignment_table_cells"
    assert grouped.rule_id == "alignment_table_cells"
    assert grouped.count == 12
    assert len(grouped.locations) == 12
    assert grouped.location.block_id == "tbl_0001_r0_c0_p0"
    assert {item.block_id for item in grouped.locations} == {
        violation.location.block_id for violation in engine_violations
    }
    assert report.summary.total_violations == 12

    payload = report.model_dump(mode="json")
    grouped_payload = next(
        item
        for group in payload["groups"]
        for item in group["violations"]
        if item["id"] == "group:alignment_table_cells"
    )
    assert len(grouped_payload["locations"]) == 12
    assert grouped_payload["locations"][0]["page_start"] == 6
    assert grouped_payload["count"] == 12

    markdown_report = report.to_markdown()
    assert markdown_report.count("#### Нарушение 1") == 1
    assert "12 нарушений (таблицы 1–2)" in markdown_report
    assert "стр. 6, «Ячейка 1-0»" in markdown_report
    assert "и ещё 2" in markdown_report
    assert (
        "- Технически: правило `alignment_table_cells`, блоки "
        "`tbl_0001_r0_c0_p0`, `tbl_0001_r0_c1_p0`"
    ) in markdown_report


def test_grouped_microtypography_keeps_subtype_totals_and_span_examples() -> None:
    """группа микротипографики хранит суммы подтипов и примеры из span-фрагментов"""
    document = _sample_parser_result()
    document.anomalies = DocumentAnomalies()
    engine_violations = [
        _rule_violation(
            "microtypography_prose",
            "microtypography",
            address="p-1",
            block_id="p-1",
            page_start_est=2,
            snippet="Начало абзаца один",
            found_text="неверные кавычки: 2 (фрагмент кавычек)",
            found={"wrong_quotes": 2},
            occurrences=2,
        ),
        _rule_violation(
            "microtypography_prose",
            "microtypography",
            address="p-2",
            block_id="p-2",
            page_start_est=2,
            snippet="Начало абзаца два",
            found_text="дефис вместо тире: 3 (фрагмент тире)",
            found={"wrong_dashes": 3},
            occurrences=3,
        ),
        _rule_violation(
            "microtypography_prose",
            "microtypography",
            address="p-3",
            block_id="p-3",
            page_start_est=3,
            snippet="Начало абзаца три",
            found_text="лишние пробелы: 1 (фрагмент пробелов)",
            found={"multiple_spaces": 1},
            occurrences=1,
        ),
        _rule_violation(
            "microtypography_prose",
            "microtypography",
            address="p-4",
            block_id="p-4",
            page_start_est=4,
            snippet="Начало абзаца четыре",
            found_text="дефис вместо тире: 1 (ещё тире)",
            found={"wrong_dashes": 1},
            occurrences=1,
        ),
    ]
    report = build_violation_report(
        document,
        _rule_report(engine_violations),
        generated_at=datetime(2026, 11, 6, tzinfo=timezone.utc),
    )

    entries = _rule_engine_violations(report)
    assert len(entries) == 1
    grouped = entries[0]
    assert grouped.id == "group:microtypography_prose"
    assert grouped.count == 4
    assert grouped.occurrences == 7
    assert grouped.found == {
        "wrong_quotes": 2,
        "wrong_dashes": 4,
        "multiple_spaces": 1,
    }
    assert len(grouped.locations) == 4
    assert grouped.location.text_excerpt == "фрагмент кавычек"
    assert {item.text_excerpt for item in grouped.locations} == {
        "фрагмент кавычек",
        "фрагмент тире",
        "фрагмент пробелов",
        "ещё тире",
    }
    assert "кавычки 2, тире 4, лишние пробелы 1" in grouped.description
    assert "Всего однотипных нарушений: 4." in grouped.description

    payload = report.model_dump(mode="json")
    grouped_payload = next(
        item
        for group in payload["groups"]
        for item in group["violations"]
        if item["id"] == "group:microtypography_prose"
    )
    assert grouped_payload["found"] == {
        "wrong_quotes": 2,
        "wrong_dashes": 4,
        "multiple_spaces": 1,
    }
    assert grouped_payload["occurrences"] == 7

    markdown_report = report.to_markdown()
    assert (
        "4 нарушения "
        "(кавычки 2, тире 4, лишние пробелы 1)"
    ) in markdown_report
    assert "стр. 2, «фрагмент кавычек»" in markdown_report
    assert "стр. 2, «фрагмент тире»" in markdown_report
    assert "стр. 3, «фрагмент пробелов»" in markdown_report
    assert "… и ещё 1" in markdown_report
    assert "Начало абзаца" not in markdown_report
    assert report.summary.total_violations == 4


def test_small_groups_stay_as_separate_entries() -> None:
    """правила с числом находок меньше четырёх печатаются по одной записи"""
    document = _sample_parser_result()
    document.anomalies = DocumentAnomalies()
    engine_violations = [
        _rule_violation(
            "indent_first_line",
            "indent",
            address=f"p-{index}",
            block_id=f"p-{index}",
            page_start_est=index + 1,
            snippet=f"Абзац {index}",
        )
        for index in range(3)
    ]
    report = build_violation_report(
        document,
        _rule_report(engine_violations),
        generated_at=datetime(2026, 11, 6, tzinfo=timezone.utc),
    )

    entries = _rule_engine_violations(report)
    assert len(entries) == 3
    assert all(entry.count == 1 for entry in entries)
    assert all(entry.locations == [] for entry in entries)
    assert {entry.id for entry in entries} == {
        violation.violation_id for violation in engine_violations
    }
    assert report.summary.total_violations == 3
    markdown = report.to_markdown()
    assert markdown.count("#### Нарушение ") == 3
    assert markdown.count("правило `indent_first_line`") == 3
    assert "блок `p-0`" in markdown


def test_grouping_keeps_summary_equal_to_engine_and_parser_totals() -> None:
    """группировка не меняет summary: engine-находки и аномалии парсера сходятся"""
    document = _sample_parser_result()
    engine_violations = [
        _rule_violation(
            "font_body_text",
            "font",
            address=f"p-{index}",
            block_id=f"p-{index}",
            page_start_est=index + 1,
            snippet=f"Абзац {index}",
        )
        for index in range(6)
    ] + [
        _rule_violation(
            "bibliography_cited",
            "bibliography_cited",
            address="entry:3",
            block_id=None,
            page_start_est=11,
            snippet="Иванов И. И. ...",
        )
    ]
    report = build_violation_report(
        document,
        _rule_report(engine_violations),
        generated_at=datetime(2026, 11, 6, tzinfo=timezone.utc),
    )

    engine_entries = _rule_engine_violations(report)
    assert len(engine_entries) == 2
    assert sum(entry.count for entry in engine_entries) == len(engine_violations)
    assert report.summary.total_violations == 3 + len(engine_violations)

    font_group = next(
        entry for entry in engine_entries if entry.rule_id == "font_body_text"
    )
    assert font_group.count == 6
    assert len(font_group.locations) == 6
    markdown = report.to_markdown()
    assert "6 нарушений" in markdown
    assert "правило `font_body_text`" in markdown


def _pdf_document() -> ParsedDocxDocument:
    """создаёт PDF-документ без аномалий парсера для проверки тиров"""
    document = _sample_parser_result()
    document.anomalies = DocumentAnomalies()
    document.parse_mode = "pdf_only"
    return document


def _tiered_report() -> ViolationReport:
    """собирает отчёт с ошибкой, предупреждением, советом и двумя unchecked"""
    violations = [
        _rule_violation("font_body_text", "font", evidence="exact"),
        _rule_violation(
            "indent_first_line",
            "indent",
            address="p-13",
            page_start_est=5,
            evidence="measured",
        ),
        _rule_violation(
            "page_number_position",
            "page_number_position",
            address="page:1",
            block_id="p-12",
            page_start_est=1,
            severity="info",
            evidence="exact",
        ),
    ]
    assessments = [
        _assessment("font_body_text", "font", "pass"),
        _assessment("widow_control_body", "widow_control", "not_assessed"),
        _assessment("table_layout_borders", "table_layout", "not_assessed"),
    ]
    return build_violation_report(
        _pdf_document(),
        _rule_report(violations, assessments),
        generated_at=datetime(2026, 11, 6, tzinfo=timezone.utc),
    )


def test_coverage_has_four_finding_kinds_and_unchecked_breakdown() -> None:
    """покрытие считает ошибки, предупреждения, советы и непроверенное отдельно"""
    report = _tiered_report()
    coverage = report.coverage

    assert coverage.errors == 1
    assert coverage.warnings == 1
    assert coverage.advice == 1
    assert coverage.unchecked == 2
    assert coverage.errors + coverage.warnings + coverage.advice == (
        report.summary.total_violations
    )
    assert coverage.parse_mode == "pdf_only"

    reasons = {rule.rule_id: rule.reason_kind for rule in coverage.unchecked_rules}
    assert reasons == {
        "widow_control_body": "format_limit",
        "table_layout_borders": "no_objects",
    }


def test_unchecked_rules_use_human_reasons_and_stay_out_of_violations() -> None:
    """непроверенные правила не попадают в нарушения и получают человеческую причину"""
    report = _tiered_report()
    coverage = report.coverage

    unchecked_ids = {rule.rule_id for rule in coverage.unchecked_rules}
    violation_ids = {
        violation.rule_id
        for group in report.groups
        for violation in group.violations
    }
    assert unchecked_ids.isdisjoint(violation_ids)

    widow = next(
        rule for rule in coverage.unchecked_rules if rule.rule_id == "widow_control_body"
    )
    assert widow.reason == unchecked_hint("widow_control_body", "pdf_only").manual_check
    assert "PDF" in widow.reason
    assert not widow.reason.startswith("Не проверено автоматически:")

    table = next(
        rule for rule in coverage.unchecked_rules if rule.rule_id == "table_layout_borders"
    )
    assert table.reason
    assert "Не проверено" not in table.reason


def test_markdown_has_four_kind_sections_and_pdf_guidance() -> None:
    """markdown содержит четыре раздела и подсказки по PDF и пустым объектам"""
    markdown = _tiered_report().to_markdown()

    headings = [
        "## Нарушения",
        "## Предупреждения",
        "## Советы",
        "## Не проверено",
    ]
    positions = [markdown.index(heading) for heading in headings]
    assert positions == sorted(positions)
    assert markdown.count("## Нарушения") == 1

    assert "- Всего нарушений: 3 — движок правил: 3, замечания парсера: 0" in markdown
    assert "- Типы замечаний: ошибки — 1, предупреждения — 1, советы — 1" in markdown
    assert "- Не проверено автоматически: 2 правила (2 вида требований)" in markdown
    assert "Не оценены:" not in markdown
    assert (
        "В PDF нельзя проверить следующие пункты — загрузите DOCX для полной "
        "проверки или проверьте вручную: 1) висячие строки."
    ) in markdown
    assert (
        "В документе нет объектов для проверки — проверьте вручную: "
        "1) рамки таблиц."
    ) in markdown
    assert "1) висячие строки" in markdown
    assert "1) рамки таблиц" in markdown


def test_markdown_unchecked_guidance_lists_each_point_once() -> None:
    """подсказки «не проверено» не перечисляют одни и те же пункты дважды"""
    markdown = _tiered_report().to_markdown()
    lines = markdown.splitlines()

    format_line = next(
        line for line in lines if line.startswith("В PDF нельзя проверить")
    )
    table_line = next(
        line
        for line in lines
        if line.startswith("В документе нет объектов для проверки")
    )

    assert format_line.count("висячие строки") == 1
    assert table_line.count("рамки таблиц") == 1
    assert "В PDF нельзя проверить: висячие строки" not in markdown
    assert "В документе нет объектов для проверки: рамки таблиц" not in markdown


def _unchecked_report(document: ParsedDocxDocument, rule_ids: list[str]) -> ViolationReport:
    """собирает отчёт, где все правила получили статус not_assessed"""
    codes = {
        "microtypography_prose": "microtypography",
        "heading_page_break": "heading_page_break",
        "bibliography_format_electronic": "bibliography_format",
        "inline_reference_format_author": "inline_reference_format",
        "font_table_cells": "font",
        "font_table_min": "font",
        "font": "font",
        "page_number_position": "page_number_position",
        "source_label": "source_label",
    }
    return build_violation_report(
        document,
        _rule_report(
            [],
            [
                _assessment(rule_id, codes[rule_id], "not_assessed")
                for rule_id in rule_ids
            ],
        ),
        generated_at=datetime(2026, 11, 6, tzinfo=timezone.utc),
    )


RAW_RULE_TOKEN = re.compile(
    r"(?<![A-Za-zА-Яа-яЁё0-9_])[a-z][a-z0-9]*(?:_[a-z0-9]+)+"
    r"(?![A-Za-zА-Яа-яЁё0-9_])"
)


def test_unchecked_list_uses_human_labels_instead_of_rule_ids() -> None:
    """в готовом списке «не проверено» нет технических кодов правил"""
    rule_ids = [
        "microtypography_prose",
        "heading_page_break",
        "bibliography_format_electronic",
        "inline_reference_format_author",
        "font_table_cells",
    ]
    pdf_report = _unchecked_report(_pdf_document(), rule_ids)
    docx_rule_ids = [
        "page_number_position",
        "source_label",
        "bibliography_format_electronic",
        "inline_reference_format_author",
        "font_table_cells",
    ]
    docx_report = _unchecked_report(_sample_parser_result(), docx_rule_ids)

    for report in (pdf_report, docx_report):
        markdown = report.to_markdown()
        guidance = [
            line
            for line in markdown.splitlines()
            if line.startswith(
                (
                    "В PDF нельзя проверить",
                    "В выбранном формате нельзя проверить",
                    "В документе нет объектов для проверки",
                )
            )
        ]
        assert guidance
        for line in guidance:
            assert RAW_RULE_TOKEN.search(line) is None, line

    assert "оформление библиографии" in pdf_report.to_markdown()
    assert "внутритекстовые ссылки" in pdf_report.to_markdown()


def test_unchecked_header_counts_rules_and_distinct_kinds() -> None:
    """шапка называет число правил и число видов требований без противоречия"""
    report = _unchecked_report(
        _sample_parser_result(),
        ["font_table_cells", "font_table_min"],
    )

    markdown = report.to_markdown()
    assert (
        "- Не проверено автоматически: 2 правила (1 вид требований)" in markdown
    )
    assert "Не проверено автоматически: 2 правила (1 вид требований)." in markdown
    assert "1) шрифт в таблицах." in markdown
    assert "Не оценены:" not in markdown

    fallback = _unchecked_report(_sample_parser_result(), ["font"]).to_markdown()
    detail = next(
        line
        for line in fallback.splitlines()
        if line.startswith("- правило `font`")
    )
    assert detail.startswith("- правило `font` — ")
    assert "объекты для этого требования не найдены" in detail
    assert "Подробно:" not in fallback
    assert fallback.count("- правило `font`") == 1


def test_unknown_unchecked_rule_reports_matrix_gap_explicitly() -> None:
    """правило вне матрицы получает явную причину, а не штатное объяснение"""
    unknown = RuleAssessment.model_construct(
        rule_id="mystery_rule",
        code="mystery_code",
        status="not_assessed",
        expected_text="требование методички",
        observed_text="фактическое оформление",
        confidence="medium",
        evidence="none",
        details={},
        note=None,
    )
    report = build_violation_report(
        _sample_parser_result(),
        _rule_report([], [unknown]),
        generated_at=datetime(2026, 11, 6, tzinfo=timezone.utc),
    )
    rule = report.coverage.unchecked_rules[0]

    assert rule.reason_kind == "no_objects"
    assert rule.reason == (
        "причина не описана в матрице достоверности — проверьте требование "
        "вручную"
    )
    assert "mystery" not in rule.reason
    assert "причина не описана в матрице достоверности" in report.to_markdown()


def test_header_totals_reconcile_engine_and_parser_findings() -> None:
    """итог в шапке объясняет разницу между движком правил и парсером"""
    report = build_violation_report(
        _sample_parser_result(),
        _rule_report(
            [_rule_violation("font_body_text", "font", severity="error")],
            [_assessment("font_body_text", "font", "fail")],
        ),
        generated_at=datetime(2026, 11, 6, tzinfo=timezone.utc),
    )
    coverage = report.coverage

    assert report.summary.total_violations == 4
    assert coverage.rule_findings == 1
    assert coverage.parser_findings == 3
    assert coverage.errors + coverage.warnings + coverage.advice == (
        coverage.rule_findings
    )
    assert (
        coverage.rule_findings + coverage.parser_findings
        == report.summary.total_violations
    )

    markdown = report.to_markdown()
    assert "- Всего нарушений: 4 — движок правил: 1, замечания парсера: 3" in markdown
    assert "- Типы замечаний: ошибки — 1, предупреждения — 0, советы — 0" in markdown


def test_coverage_keeps_legacy_fields_and_schema_version() -> None:
    """схема 2.2 сохраняет старые поля покрытия для обратной совместимости"""
    report = _tiered_report()
    payload = report.model_dump(mode="json")

    assert payload["schema_version"] == "2.2"
    assert payload["coverage"]["pagination_source"] in {
        "pdf_exact",
        "docx_native_breaks",
        "geometric_fallback",
        "unknown",
    }
    legacy = payload["coverage"]
    for field in ("failed", "not_assessed", "not_assessed_rules"):
        assert field in legacy
    for field in ("errors", "warnings", "advice", "unchecked", "unchecked_rules"):
        assert field in legacy
    for field in ("rule_findings", "parser_findings"):
        assert field in legacy

    coverage = report.coverage
    assert coverage.rules_assessed == 3
    assert coverage.passed == 1
    assert coverage.failed == 0
    assert coverage.not_assessed == coverage.unchecked == 2
    assert {rule.rule_id for rule in coverage.not_assessed_rules} == {
        "widow_control_body",
        "table_layout_borders",
    }


def test_report_keeps_pagination_source_from_document() -> None:
    """источник пагинации попадает в покрытие: от него зависит точность страниц"""
    for expected in ("pdf_exact", "docx_native_breaks", "geometric_fallback"):
        document = _sample_parser_result()
        document.meta.pagination_source = expected
        report = build_violation_report(
            document,
            _rule_report([], []),
            generated_at=datetime(2026, 11, 6, tzinfo=timezone.utc),
        )

        assert report.coverage.pagination_source == expected


def test_paragraph_page_break_recommendation_is_opposite_to_section() -> None:
    """у кода heading_page_break два обратных правила: рекомендация зависит от правила"""
    document = _sample_parser_result()
    document.anomalies = DocumentAnomalies()
    section = _rule_violation(
        "heading_page_break",
        "heading_page_break",
        address="p-12",
        block_id="p-12",
        message="Раздел должен начинаться с новой страницы",
        expected_text="раздел должен начинаться с новой страницы",
        found_text="раздел начинается на текущей странице",
    )
    paragraph = _rule_violation(
        "heading_page_break_subsection",
        "heading_page_break",
        address="p-12",
        block_id="p-12",
        message="Параграф начинается с новой страницы, хотя не должен",
        expected_text="параграф не должен начинаться с новой страницы",
        found_text="параграф начинается на странице 19",
    )
    report = build_violation_report(
        document,
        _rule_report(
            [section, paragraph],
            [
                _assessment("heading_page_break", "heading_page_break", "fail"),
                _assessment(
                    "heading_page_break_subsection", "heading_page_break", "fail"
                ),
            ],
        ),
        generated_at=datetime(2026, 11, 6, tzinfo=timezone.utc),
    )
    violations = _violations_by_id(report)

    assert (
        violations["heading_page_break:p-12"].recommendation
        == "Начинайте структурный раздел с новой страницы."
    )
    assert (
        violations["heading_page_break_subsection:p-12"].recommendation
        == "Не начинайте параграф с новой страницы."
    )


def test_rule_violation_carries_requirement_text_and_parse_mode() -> None:
    """отчёт переносит текст требования и режим разбора в модель"""
    document = _sample_parser_result()
    document.anomalies = DocumentAnomalies()
    rule_violation = _rule_violation(
        "font_body_text",
        "font",
        address="p-12",
        block_id="p-12",
        expected_text="шрифт 14 pt",
        found_text="шрифт 12 pt",
    )
    rule_violation.quote = "Основной текст — Times New Roman, 14 pt"
    report = build_violation_report(
        document,
        _rule_report(
            [rule_violation],
            [_assessment("font_body_text", "font", "fail")],
        ),
        generated_at=datetime(2026, 11, 6, tzinfo=timezone.utc),
    )
    violation = _violations_by_id(report)["font_body_text:p-12"]

    assert violation.code == "font"
    assert violation.expected_text == "шрифт 14 pt"
    assert violation.found_text == "шрифт 12 pt"
    assert violation.quote == "Основной текст — Times New Roman, 14 pt"
    assert report.parse_mode == "docx_only"
    assert report.coverage.parse_mode == "docx_only"
    assert report.model_dump(mode="json")["parse_mode"] == "docx_only"


def test_groups_are_split_by_kind() -> None:
    """группы отчёта разделены по типу замечания, а не смешаны"""
    report = _tiered_report()
    by_kind: dict[str, set[str]] = {}
    for group in report.groups:
        by_kind.setdefault(group.kind, set()).add(group.category)

    assert set(by_kind) == {"error", "warning", "advice"}
    assert len(report.groups) == 3


def test_visible_finding_text_hides_technical_ids() -> None:
    """заголовки и «Место» говорят по-человечески, коды уходят в «Технически»"""
    document = _sample_parser_result()
    document.anomalies = DocumentAnomalies()
    violations = [
        _rule_violation(
            "indent_first_line",
            "indent",
            address="p-12",
            block_id="p-12",
            page_start_est=4,
            snippet="Первый абзац.",
        ),
        _rule_violation(
            "indent_first_line",
            "indent",
            address="p-13",
            block_id="p-13",
            page_start_est=5,
            snippet="Второй абзац.",
        ),
        _rule_violation(
            "font_body_text",
            "font",
            address="p-14",
            block_id="p-14",
            page_start_est=6,
            evidence="measured",
        ),
    ]
    report = build_violation_report(
        document,
        _rule_report(violations),
        generated_at=datetime(2026, 11, 6, tzinfo=timezone.utc),
    )
    markdown = report.to_markdown()
    lines = markdown.splitlines()

    headings = [line for line in lines if line.startswith("#### Нарушение")]
    assert headings == [
        "#### Нарушение 1",
        "#### Нарушение 2",
        "#### Нарушение 1",
    ]

    header = markdown.split("## Нарушения")[0]
    assert RAW_RULE_TOKEN.search(header) is None, header
    for line in lines:
        if line.startswith(
            ("#### ", "- Место:", "- Описание:", "- Рекомендация:", "- Критичность:")
        ):
            assert RAW_RULE_TOKEN.search(line) is None, line
        if line.startswith("- Место:"):
            assert "блок" not in line and "`" not in line

    technical = [line for line in lines if line.startswith("- Технически:")]
    assert len(technical) == 3
    assert technical[0] == "- Технически: правило `indent_first_line`, блок `p-12`"
    assert technical[1] == "- Технически: правило `indent_first_line`, блок `p-13`"
    assert technical[2] == "- Технически: правило `font_body_text`, блок `p-14`"


def test_visual_objects_get_human_labels_and_technical_ids() -> None:
    """видимые места называют объект по-человечески, vis_id остаётся в «Технически»"""
    document = _sample_parser_result()
    document.anomalies = DocumentAnomalies(
        uncaptioned_visual_ids=["vis_0001", "vis_0002", "vis_0003", "vis_0004"]
    )
    document.visuals = {
        "vis_0001": VisualObject(
            visual_id="vis_0001",
            parent_block_id="p-12",
            section_idx=0,
            page_est=4,
            visual_kind="raster_image",
            placement="inline",
            width_mm=90.0,
            height_mm=60.0,
        ),
        "vis_0002": VisualObject(
            visual_id="vis_0002",
            parent_block_id="p-13",
            section_idx=0,
            page_est=5,
            visual_kind="chart",
            placement="inline",
            width_mm=90.0,
            height_mm=60.0,
        ),
        "vis_0003": VisualObject(
            visual_id="vis_0003",
            parent_block_id="p-14",
            section_idx=1,
            page_est=6,
            visual_kind="ole_object",
            placement="inline",
            width_mm=90.0,
            height_mm=60.0,
        ),
        "vis_0004": VisualObject(
            visual_id="vis_0004",
            parent_block_id="p-15",
            section_idx=1,
            page_est=7,
            visual_kind="chart",
            placement="inline",
            width_mm=90.0,
            height_mm=60.0,
        ),
    }
    document.cross_ref_index.figures.append(
        NumberedCaptionEntity(
            entity_id="figure:3",
            entity_type="figure",
            target_object_id="vis_0002",
            caption_block_id="p-13",
            page_est=5,
            prefix_word="Рисунок",
            number_str="3",
            numbering_scheme="continuous_arabic",
            title_text="Схема процесса",
        )
    )

    markdown = build_violation_report(document).to_markdown()
    lines = markdown.splitlines()

    location_lines = [line for line in lines if line.startswith("- Место:")]
    assert location_lines == [
        "- Место: стр. 4, «рисунок без подписи»",
        "- Место: стр. 5, «рисунок 3»",
        "- Место: стр. 6, «объект без подписи»",
        "- Место: стр. 7, «диаграмма без подписи»",
    ]
    for line in lines:
        if line.startswith(("#### ", "- Место:", "- Описание:", "- Рекомендация:")):
            assert RAW_RULE_TOKEN.search(line) is None, line
            assert "vis_" not in line, line

    technical = [line for line in lines if line.startswith("- Технически:")]
    assert technical == [
        (
            "- Технически: замечание парсера `uncaptioned-visual`, "
            "блок `p-12`, объект `vis_0001`"
        ),
        (
            "- Технически: замечание парсера `uncaptioned-visual`, "
            "блок `p-13`, объект `vis_0002`"
        ),
        (
            "- Технически: замечание парсера `uncaptioned-visual`, "
            "блок `p-14`, объект `vis_0003`"
        ),
        (
            "- Технически: замечание парсера `uncaptioned-visual`, "
            "блок `p-15`, объект `vis_0004`"
        ),
    ]
