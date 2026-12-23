"""Тесты достоверности (evidence) и типов находок (kind) в rule_engine.

Проверяют матрицу ``docs/FINDING_TIERS.md``: полноту таблицы
``EVIDENCE_BY_RULE`` для базового набора и всех профилей, переключение
режимов разбора, правило ``kind_for``, допуски ``TOLERANCE_GROUPS``,
``not_assessed`` для правил разрывов страниц в ``pdf_only`` и заполнение
``evidence``/``kind`` движком на реальном прогоне.
"""
from __future__ import annotations

from collections import Counter
from typing import get_args

import pytest

from parser.core.mode import PARSE_MODES
from parser.core.schema import (
    DocumentCapabilities,
    DocumentMeta,
    GlobalSettings,
    PageCountInfo,
    ParagraphBlock,
    ParagraphPropertiesEffective,
    ParsedDocxDocument,
    ThemeData,
)
from rule_engine import RuleEngine, load_default_ruleset, load_profile_ruleset
from rule_engine.rules import RuleCode
from rule_engine.verification import (
    EVIDENCE_BY_RULE,
    TOLERANCE_GROUPS,
    UnknownRuleEvidenceError,
    evidence_for,
    kind_for,
    unchecked_text,
    violation_confidence,
    violation_kind,
)

PROFILES = ("mpgu", "urfu", "urgpu")


def _known_rule_ids() -> set[str]:
    """Идентификаторы правил базового набора и всех профилей."""
    rules = list(load_default_ruleset().rules)
    for profile in PROFILES:
        rules.extend(load_profile_ruleset(profile).rules)
    return {rule.rule_id for rule in rules}


def _paragraph(
    block_id: str,
    text: str,
    *,
    page: int = 1,
    indent_first_line_mm: float = 0.0,
) -> ParagraphBlock:
    return ParagraphBlock(
        block_id=block_id,
        section_idx=0,
        page_start_est=page,
        page_end_est=page,
        text_raw=text,
        text_visible=text,
        is_empty_or_whitespace=not text.strip(),
        effective_props=ParagraphPropertiesEffective(
            alignment="left",
            alignment_source="direct",
            indent_first_line_mm=indent_first_line_mm,
            indent_first_line_source="pdf_estimate",
            indent_left_mm=0.0,
        ),
    )


def _pdf_document() -> ParsedDocxDocument:
    """Минимальный pdf_only документ: геометрия есть, стилей DOCX нет."""
    return ParsedDocxDocument(
        parse_mode="pdf_only",
        capabilities=DocumentCapabilities(
            styles_parsed=False,
            pdf_layout_coordinates=True,
        ),
        page_count=PageCountInfo(total_pages=3, method="pdf_exact", confidence="high"),
        meta=DocumentMeta(filename="tiers.pdf", file_sha256="0" * 64),
        settings=GlobalSettings(),
        theme=ThemeData(),
        blocks=[
            _paragraph("p_1", "Основной текст без красной строки."),
            _paragraph("p_2", "Второй абзац основного текста.", indent_first_line_mm=12.5),
        ],
    )


def _assessment(report, rule_id: str):
    for assessment in report.assessments:
        if assessment.rule_id == rule_id:
            return assessment
    raise AssertionError(f"В отчете нет оценки правила {rule_id!r}")


# ---------------------------------------------------------------------------
# Полнота таблицы достоверности
# ---------------------------------------------------------------------------


def test_urgpu_profile_has_67_rules_and_table_covers_all() -> None:
    urgpu = load_profile_ruleset("urgpu")
    assert len(urgpu.rules) == 67
    # alignment_table_cells намеренно отключено в профиле как непроверяемое по методичке.
    assert {rule.rule_id for rule in urgpu.rules} <= _known_rule_ids()

    for rule in urgpu.rules:
        for mode in PARSE_MODES:
            assert (rule.rule_id, mode) in EVIDENCE_BY_RULE, (
                f"нет записи о достоверности {rule.rule_id!r} в режиме {mode!r}"
            )


def test_evidence_table_covers_base_rules_in_every_mode() -> None:
    for rule in load_default_ruleset().rules:
        for mode in PARSE_MODES:
            assert (rule.rule_id, mode) in EVIDENCE_BY_RULE


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("docx_only", {"exact": 66, "measured": 2, "none": 0}),
        ("pdf_only", {"exact": 17, "measured": 39, "none": 12}),
        ("docx_pdf", {"exact": 67, "measured": 1, "none": 0}),
    ],
)
def test_evidence_counts_match_matrix(mode: str, expected: dict[str, int]) -> None:
    counts = Counter(
        EVIDENCE_BY_RULE[(rule_id, mode)] for rule_id in _known_rule_ids()
    )
    actual = {level: counts.get(level, 0) for level in ("exact", "measured", "none")}
    assert actual == expected


def test_table_has_no_unknown_or_placeholder_entries() -> None:
    values = set(EVIDENCE_BY_RULE.values())
    assert values <= {"exact", "measured", "none"}
    assert "unknown" not in values
    for rule_id, _mode in EVIDENCE_BY_RULE:
        lowered = rule_id.lower()
        assert "unknown" not in lowered
        assert "todo" not in lowered
        assert "tbd" not in lowered


def test_code_fallback_covers_every_rule_code() -> None:
    for code in get_args(RuleCode):
        for mode in PARSE_MODES:
            assert (code, mode) in EVIDENCE_BY_RULE, (
                f"нет записи о достоверности кода {code!r} в режиме {mode!r}"
            )


# ---------------------------------------------------------------------------
# Поиск достоверности: правило, код, явная ошибка
# ---------------------------------------------------------------------------


def test_evidence_for_prefers_rule_and_falls_back_to_code() -> None:
    assert evidence_for("indent_first_line", "pdf_only") == "measured"
    assert evidence_for("heading_page_break", "pdf_only") == "none"
    # Произвольный rule_id тестовых правил разрешается по коду.
    assert evidence_for("custom_rule", "pdf_only", code="indent") == "measured"
    assert evidence_for("custom_rule", "docx_only", code="microtypography") == "exact"


def test_evidence_for_raises_for_unknown_rule() -> None:
    with pytest.raises(UnknownRuleEvidenceError):
        evidence_for("no_such_rule", "pdf_only")


@pytest.mark.parametrize(
    ("rule_id", "mode", "expected"),
    [
        ("indent_first_line", "docx_only", "exact"),
        ("indent_first_line", "pdf_only", "measured"),
        ("indent_first_line", "docx_pdf", "exact"),
        ("document_volume", "docx_only", "measured"),
        ("document_volume", "pdf_only", "exact"),
        ("document_volume", "docx_pdf", "exact"),
        ("page_number_position", "docx_only", "exact"),
        ("page_number_position", "pdf_only", "measured"),
        ("page_number_position", "docx_pdf", "measured"),
        ("heading_page_break", "docx_only", "exact"),
        ("heading_page_break", "pdf_only", "none"),
        ("heading_page_break_subsection", "docx_only", "measured"),
        ("heading_page_break_subsection", "pdf_only", "none"),
        ("heading_page_break_subsection", "docx_pdf", "exact"),
        ("table_layout_borders", "pdf_only", "measured"),
        ("microtypography_prose", "pdf_only", "none"),
        ("bibliography_format_article", "docx_pdf", "exact"),
    ],
)
def test_evidence_switches_with_parse_mode(
    rule_id: str, mode: str, expected: str
) -> None:
    assert evidence_for(rule_id, mode) == expected


# ---------------------------------------------------------------------------
# Тип находки и уверенность
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("severity", "evidence", "expected"),
    [
        ("error", "exact", "error"),
        ("error", "measured", "warning"),
        ("error", "none", "unchecked"),
        ("warning", "exact", "warning"),
        ("warning", "measured", "warning"),
        ("warning", "none", "unchecked"),
        ("info", "exact", "advice"),
        ("info", "none", "unchecked"),
    ],
)
def test_kind_for_table(severity: str, evidence: str, expected: str) -> None:
    assert kind_for(severity, evidence) == expected


def test_kind_for_measured_error_is_warning_and_info_is_advice() -> None:
    assert kind_for("error", "measured") == "warning"
    assert kind_for("info", "exact") == "advice"
    assert kind_for("error", "none") == "unchecked"
    assert violation_kind("error", "measured") == "warning"
    with pytest.raises(ValueError):
        violation_kind("error", "none")


def test_violation_confidence_depends_on_evidence_and_tolerance() -> None:
    assert violation_confidence("indent_first_line", "exact") == "high"
    assert violation_confidence("indent_first_line", "measured") == "medium"
    # Нет числового допуска — измерению доверяем меньше.
    assert violation_confidence("heading_page_break", "measured") == "low"


def test_tolerance_groups_match_matrix() -> None:
    assert TOLERANCE_GROUPS["font"].tolerance == 0.5
    assert TOLERANCE_GROUPS["indent_first_line"].tolerance == 2.5
    assert TOLERANCE_GROUPS["page_margins"].tolerance == 3.0
    assert TOLERANCE_GROUPS["page_margins"].secondary == 1.5
    assert TOLERANCE_GROUPS["tables"].tolerance == 1.0
    assert TOLERANCE_GROUPS["line_spacing"].tolerance == 0.25
    assert TOLERANCE_GROUPS["alignment"].secondary == 4.0
    assert TOLERANCE_GROUPS["volume"].tolerance == 60.0
    assert TOLERANCE_GROUPS["volume"].secondary == 90.0


# ---------------------------------------------------------------------------
# Тексты для типа unchecked
# ---------------------------------------------------------------------------


def test_unchecked_text_explains_format_limit() -> None:
    text = unchecked_text("microtypography_prose", "pdf_only")
    assert text.startswith("Не проверено автоматически:")
    assert "PDF" in text
    assert "вручную" in text


def test_unchecked_text_explains_missing_objects() -> None:
    text = unchecked_text("toc", "pdf_only", reason="no_objects")
    assert text.startswith("Не проверено автоматически:")
    assert "оглавление" in text

    text = unchecked_text("caption_numbering_figures", "pdf_only", reason="no_objects")
    assert "подписи" in text


def test_unchecked_text_rejects_unknown_rule_and_wrong_reason() -> None:
    with pytest.raises(UnknownRuleEvidenceError):
        unchecked_text("no_such_rule", "pdf_only")
    with pytest.raises(ValueError):
        unchecked_text("toc", "pdf_only", reason="format_limit")


# ---------------------------------------------------------------------------
# Движок: evidence/kind в отчете
# ---------------------------------------------------------------------------


def test_engine_fills_evidence_and_kind_on_pdf_document() -> None:
    report = RuleEngine(load_profile_ruleset("urgpu")).check(_pdf_document())

    assert report.violations, "ожидалось хотя бы одно измеренное нарушение (indent)"
    assert all(v.evidence in {"exact", "measured"} for v in report.violations)
    assert all(
        v.kind in {"error", "warning", "advice"} for v in report.violations
    )

    indent = [v for v in report.violations if v.rule_id == "indent_first_line"]
    assert indent, "в pdf_only красная строка должна измеряться"
    assert all(v.evidence == "measured" for v in indent)
    assert all(v.kind == "warning" for v in indent)
    assert all(v.confidence == "medium" for v in indent)

    for assessment in report.assessments:
        assert assessment.evidence in {"exact", "measured", "none"}
        if assessment.evidence == "none":
            assert assessment.status == "not_assessed"
        if assessment.status == "not_assessed":
            assert assessment.evidence == "none"

    payload = report.model_dump()
    assert payload["violations"]
    for item in payload["violations"]:
        assert item["evidence"] in {"exact", "measured"}
        assert item["kind"] in {"error", "warning", "advice"}
        assert item["confidence"] in {"high", "medium", "low"}
    for item in payload["assessments"]:
        assert item["evidence"] in {"exact", "measured", "none"}


def test_engine_pdf_page_break_rules_are_not_assessed() -> None:
    report = RuleEngine(load_profile_ruleset("urgpu")).check(_pdf_document())

    for rule_id in ("heading_page_break", "heading_page_break_subsection"):
        assessment = _assessment(report, rule_id)
        assert assessment.status == "not_assessed"
        assert assessment.evidence == "none"
        assert assessment.details["reason"] == "pdf_page_break_not_preserved"
        assert "PDF не сохраняет" in assessment.observed_text
        assert "вручную" in assessment.note

    assert not [v for v in report.violations if v.rule_id.startswith("heading_page_break")]


def test_engine_pdf_none_rules_are_not_assessed() -> None:
    report = RuleEngine(load_profile_ruleset("urgpu")).check(_pdf_document())

    for rule in load_profile_ruleset("urgpu").rules:
        if evidence_for(rule.rule_id, "pdf_only", code=rule.code) != "none":
            continue
        assessment = _assessment(report, rule.rule_id)
        assert assessment.status == "not_assessed", (
            f"{rule.rule_id}: при evidence=none статус должен быть not_assessed, "
            f"получен {assessment.status!r}"
        )
        assert assessment.evidence == "none"


def test_pdf_indent_skips_continuation_of_split_paragraph() -> None:
    """Блок-продолжение после запятой не считается новым абзацем.

    PDF-парсер режет прозу по страницам, и продолжение фразы становится
    отдельным блоком с нулевым отступом. Требовать от него красную строку
    нельзя, иначе на каждой границе страницы появляется ложное нарушение.
    """
    document = ParsedDocxDocument(
        parse_mode="pdf_only",
        capabilities=DocumentCapabilities(
            styles_parsed=False,
            pdf_layout_coordinates=True,
        ),
        page_count=PageCountInfo(total_pages=1, method="pdf_exact", confidence="high"),
        meta=DocumentMeta(filename="continuation.pdf", file_sha256="0" * 64),
        settings=GlobalSettings(),
        theme=ThemeData(),
        blocks=[
            _paragraph(
                "p_keep",
                "Абзац заканчивается перечислением (low-code,",
                indent_first_line_mm=12.5,
            ),
            _paragraph("p_cont", "Groovy, REST API) продолжает фразу."),
            _paragraph("p_next", "Новый абзац без красной строки."),
        ],
    )

    report = RuleEngine(load_profile_ruleset("urgpu")).check(document)
    flagged = {
        violation.location.block_id
        for violation in report.violations
        if violation.rule_id == "indent_first_line" and violation.location
    }
    assert "p_cont" not in flagged
    assert "p_next" in flagged
