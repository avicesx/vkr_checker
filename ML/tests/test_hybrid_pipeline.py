import json

from hybrid_pipeline import LLMChecker, RuleBasedChecker, load_ruleset_file
from models import (
    Rule,
    RuleSet,
    RuleSetMetadata,
    RuleSetStatus,
    RuleStatus,
    Severity,
    VerificationMethod,
)


def _ruleset(*rules: Rule) -> RuleSet:
    return RuleSet(
        metadata=RuleSetMetadata(
            name="Методичка кафедры",
            version="2025",
            status=RuleSetStatus.ACTIVE,
        ),
        rules=list(rules),
    )


def test_llm_checker_uses_only_selected_rules_and_source():
    rule = Rule(
        name="INTRO_GOAL",
        display_name="Цель исследования",
        description="Во введении должна быть сформулирована цель.",
        rule_type_code="introduction_content",
        params={"required_elements": ["цель"]},
        quote="Во введении указывается цель исследования.",
        quote_location="с. 5, раздел «Введение»",
        status=RuleStatus.CONFIRMED,
        strictness=Severity.WARNING,
        verification_method=VerificationMethod.LLM_RECOMMENDATION,
        scope="structure",
    )
    checker = LLMChecker(
        {
            "paragraphs": [
                {"index": 1, "text": "ВВЕДЕНИЕ", "heading_level": 1},
                {"index": 2, "text": "В работе описана актуальность темы.", "heading_level": None},
                {"index": 3, "text": "ЗАКЛЮЧЕНИЕ", "heading_level": 1},
            ]
        },
        _ruleset(rule),
        use_llm=False,
    )

    class FakeOllama:
        def chat(self, **kwargs):
            user_prompt = kwargs["messages"][1]["content"]
            assert "Во введении указывается цель исследования." in user_prompt
            assert "Методичка кафедры" in user_prompt
            assert "объект исследования" not in user_prompt.lower()
            return {
                "message": {
                    "content": json.dumps([{
                        "rule_id": "INTRO_GOAL",
                        "location": "Абзац 2",
                        "found": "В работе описана актуальность темы.",
                        "expected": "Цель исследования",
                        "message": "Явная формулировка цели не найдена.",
                        "severity": "error",
                    }], ensure_ascii=False)
                }
            }

    checker.use_llm = True
    checker.ollama = FakeOllama()
    violations = checker.check_all()

    assert len(violations) == 1
    assert violations[0].rule_code == "INTRO_GOAL"
    assert violations[0].severity == Severity.WARNING.value
    assert "Правило ещё не подтверждено" not in violations[0].comment


def test_checkers_reject_unconfirmed_rules_and_inactive_rulesets():
    draft_rule = Rule(
        name="INTRO_GOAL",
        rule_type_code="introduction_content",
        status=RuleStatus.DRAFT,
        verification_method=VerificationMethod.LLM_RECOMMENDATION,
    )
    confirmed_rule = Rule(
        name="INTRO_GOAL",
        rule_type_code="introduction_content",
        status=RuleStatus.CONFIRMED,
        verification_method=VerificationMethod.LLM_RECOMMENDATION,
    )
    active_with_draft = _ruleset(draft_rule)
    inactive_with_confirmed = _ruleset(confirmed_rule)
    inactive_with_confirmed.metadata.status = RuleSetStatus.DRAFT
    cases = (
        (active_with_draft, "неподтверждённых правил"),
        (inactive_with_confirmed, "не активен"),
    )

    for ruleset, expected_message in cases:
        checkers = (
            RuleBasedChecker({}, ruleset),
            LLMChecker({}, ruleset, use_llm=False),
        )
        for checker in checkers:
            try:
                checker.check_all()
            except ValueError as exc:
                assert expected_message in str(exc)
            else:
                raise AssertionError("Unapproved RuleSets must not be checked")


def test_rule_checker_does_not_apply_unselected_defaults():
    checker = RuleBasedChecker(
        {
            "sections": [{"page_width_cm": 21.0, "page_height_cm": 29.7}],
            "paragraphs": [
                {"index": 1, "text": "1. Заголовок", "heading_level": 1},
                {"index": 2, "text": "- элемент списка", "style_name": "List Paragraph"},
            ],
        },
        _ruleset(),
    )

    assert checker.check_all() == []


def _new_schema_doc():
    """Минимальный документ в схеме backend-парсера 3.x (blocks/...)."""
    return {
        "schema_version": "3.0.0",
        "sections": [{
            "page_width_mm": 210.0, "page_height_mm": 297.0,
            "margins": {"left_mm": 25.0, "right_mm": 15.0, "top_mm": 20.0, "bottom_mm": 20.0},
        }],
        "blocks": [
            {
                "block_id": "p_1", "block_type": "paragraph", "container_type": "body",
                "style_name_ui": "Normal",
                "text_visible": "Основной текст работы.",
                "effective_props": {
                    "alignment": "both", "line_spacing_value": 1.0,
                    "indent_first_line_mm": 0.0,
                },
                "runs": [{
                    "text": "Основной текст работы.",
                    "effective_props": {"font_ascii": "Arial", "size_pt": 12.0},
                }],
            },
            {
                "block_id": "p_2", "block_type": "paragraph", "container_type": "body",
                "style_name_ui": "heading 1",
                "text_visible": "Введение",
                "heading_info": {"is_heading": True, "level": 1},
                "effective_props": {"alignment": "left", "line_spacing_value": 1.0},
                "runs": [{"text": "Введение", "effective_props": {}}],
            },
        ],
        "cross_ref_index": {"figures": []},
    }


def test_rule_checker_reads_new_parser_schema():
    from models import Rule
    ruleset = _ruleset(
        Rule(
            name="PAGE_MARGINS", rule_type_code="margins", status=RuleStatus.CONFIRMED,
            params={"left_mm": 30, "right_mm": 15, "top_mm": 20, "bottom_mm": 20},
            verification_method=VerificationMethod.CODE, strictness=Severity.ERROR,
        ),
        Rule(
            name="FONT_MAIN", rule_type_code="font_name", status=RuleStatus.CONFIRMED,
            params={"font_name": "Times New Roman", "font_size_pt": 14},
            verification_method=VerificationMethod.CODE, strictness=Severity.ERROR,
            scope="main_text",
        ),
        Rule(
            name="HEADING_LEVEL_1", rule_type_code="heading_level_1",
            status=RuleStatus.CONFIRMED,
            params={"case": "uppercase"},
            verification_method=VerificationMethod.CODE, strictness=Severity.ERROR,
        ),
        Rule(
            name="LINE_SPACING", rule_type_code="line_spacing", status=RuleStatus.CONFIRMED,
            params={"line_spacing": 1.5},
            verification_method=VerificationMethod.CODE, strictness=Severity.ERROR,
        ),
    )
    checker = RuleBasedChecker(_new_schema_doc(), ruleset)
    violations = checker.check_all()
    codes = {v.rule_code for v in violations}
    # Поле 25 мм вместо 30, шрифт Arial 12 вместо TNR 14, заголовок не в
    # верхнем регистре, интервал 1.0 вместо 1.5 — всё читается из новой схемы.
    assert "PAGE_MARGINS" in codes
    assert "FONT_MAIN" in codes
    assert "HEADING_LEVEL_1" in codes
    assert "LINE_SPACING" in codes


def test_llm_checker_does_not_add_generic_requirements_without_llm():
    checker = LLMChecker(
        {
            "paragraphs": [
                {"index": 1, "text": "ВВЕДЕНИЕ", "heading_level": 1},
                {"index": 2, "text": "Короткий текст.", "heading_level": None},
            ]
        },
        _ruleset(),
        use_llm=False,
    )

    assert checker.check_all() == []


def test_list_marker_check_uses_the_selected_methodic():
    rule = Rule(
        name="LIST_MARKER",
        rule_type_code="lists_format",
        params={"marker": "hyphen"},
        status="confirmed",
        strictness=Severity.ERROR,
        verification_method=VerificationMethod.CODE,
    )
    checker = RuleBasedChecker(
        {
            "paragraphs": [
                {"index": 1, "text": "- allowed marker", "style_name": "List Paragraph"},
                {"index": 2, "text": "– wrong marker", "style_name": "List Paragraph"},
            ]
        },
        _ruleset(rule),
    )

    violations = checker.check_all()

    assert len(violations) == 1
    assert violations[0].rule_code == "LIST_MARKER"
    assert violations[0].found == "маркер '–'"


def test_unverified_code_rules_are_reported():
    rule = Rule(
        name="PAGE_NUMBERING",
        rule_type_code="page_numbering",
        verification_method=VerificationMethod.CODE,
    )
    checker = RuleBasedChecker({}, _ruleset(rule))

    assert checker.unverified_code_rules() == [rule]


def test_load_ruleset_converts_legacy_extraction_json(tmp_path):
    rules_path = tmp_path / "extracted_rules.json"
    rules_path.write_text(json.dumps({
        "metadata": {
            "source_file": "guide.pdf",
            "model": "qwen-test",
        },
        "rules": [{
            "id": "FONT_NAME_MAIN",
            "rule_type_code": "font_name",
            "name": "Основной шрифт",
            "description": "Использовать Times New Roman.",
            "parameters": {"font_name": "Times New Roman"},
            "quote": "Шрифт Times New Roman.",
            "quote_location": "с. 3",
            "verification_method": "code",
            "strictness": "error",
        }],
    }, ensure_ascii=False), encoding="utf-8")

    ruleset = load_ruleset_file(rules_path)

    assert ruleset.metadata.name == "guide"
    assert ruleset.rules[0].name == "FONT_NAME_MAIN"
    assert ruleset.rules[0].display_name == "Основной шрифт"
    assert ruleset.rules[0].params == {"font_name": "Times New Roman"}
    assert ruleset.rules[0].status == "draft"


def test_load_ruleset_accepts_empty_legacy_extraction(tmp_path):
    rules_path = tmp_path / "empty_extraction.json"
    rules_path.write_text(json.dumps({
        "metadata": {"source_file": "guide.pdf", "rules_count": 0},
        "rules": [],
    }), encoding="utf-8")

    ruleset = load_ruleset_file(rules_path)

    assert ruleset.metadata.name == "guide"
    assert ruleset.rules == []


def test_llm_checker_surfaces_invalid_model_output():
    rule = Rule(
        name="INTRO_GOAL",
        rule_type_code="introduction_content",
        status=RuleStatus.CONFIRMED,
        verification_method=VerificationMethod.LLM_RECOMMENDATION,
        scope="structure",
    )
    checker = LLMChecker(
        {"paragraphs": [
            {"index": 1, "text": "ВВЕДЕНИЕ", "heading_level": 1},
            {"index": 2, "text": "Текст введения", "heading_level": None},
        ]},
        _ruleset(rule),
        use_llm=False,
    )

    class FakeOllama:
        def chat(self, **_kwargs):
            return {"message": {"content": "not json"}}

    checker.use_llm = True
    checker.ollama = FakeOllama()

    try:
        checker.check_all()
    except RuntimeError as exc:
        assert "корректный ответ" in str(exc)
    else:
        raise AssertionError("Invalid LLM output must be surfaced")
