"""Тесты модельно-независимых хэшей содержимого методичек и модельно-специфичных кэшей."""
import json

import pytest

from methodic_parser import (
    Chunk,
    ExtractedRule,
    OllamaClient,
    _clean_pdf_pages,
    _correct_obvious_rule_type,
    chunk_by_headings,
    compute_cache_key,
    compute_content_hash,
    deduplicate_rules,
    extract_text_from_docx,
    load_cached_rules,
    MethodicParser,
    normalize_for_hash,
    post_process_rules,
    _text_without_page_markers,
)
from rule_types import RULE_TYPES_BY_CODE


def test_content_hash_normalizes_unicode_and_whitespace():
    composed = "Требования к ВКР.\r\n  Поля — 30 мм."
    normalized = "Требования к ВКР. Поля — 30 мм."
    assert normalize_for_hash(composed) == normalized
    assert compute_content_hash(composed) == compute_content_hash(normalized)
    assert compute_content_hash("ё") == compute_content_hash("е\u0308")


def test_content_hash_preserves_case():
    assert compute_content_hash("ВКР") != compute_content_hash("вкр")


def test_pdf_page_markers_do_not_change_content_hash():
    plain_text = "Требование к оформлению.\nПоля страницы — 30 мм."
    paged_text = (
        "[[PAGE:1]]\nТребование к оформлению.\n\n"
        "[[PAGE:2]]\nПоля страницы — 30 мм."
    )

    assert compute_content_hash(_text_without_page_markers(paged_text)) == (
        compute_content_hash(plain_text)
    )


def test_docx_extraction_includes_table_requirements(tmp_path):
    from docx import Document

    document = Document()
    document.add_paragraph("Общие требования", style="Heading 1")
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "Шрифт основного текста"
    table.cell(0, 1).text = "14 пт"
    path = tmp_path / "guideline.docx"
    document.save(path)

    text = extract_text_from_docx(str(path))

    assert "# Общие требования" in text
    assert "Шрифт основного текста | 14 пт" in text


def test_empty_extraction_fails_instead_of_creating_empty_ruleset(monkeypatch):
    monkeypatch.setattr("methodic_parser.extract_text", lambda _path: "")
    parser = MethodicParser(dry_run=True)

    try:
        parser.parse("scanned.pdf")
    except ValueError as exc:
        assert "OCR" in str(exc)
    else:
        raise AssertionError("An empty extracted document must fail explicitly")


def test_cache_key_is_model_specific_but_content_hash_is_not():
    content_hash = compute_content_hash("Текст методички")

    assert content_hash == compute_content_hash("Текст методички")
    assert compute_cache_key(content_hash, "qwen2.5:3b") != compute_cache_key(
        content_hash, "qwen2.5:14b"
    )
    assert compute_cache_key(
        content_hash, "qwen2.5:3b", max_chunk_chars=8000
    ) != compute_cache_key(content_hash, "qwen2.5:3b", max_chunk_chars=10000)


def test_partial_cache_is_never_reused(tmp_path):
    cache_key = "partial-result"
    cache_file = tmp_path / f"{cache_key}.json"
    cache_file.write_text(json.dumps({
        "metadata": {"name": "Методичка"},
        "rules": [],
        "extraction": {"status": "partial"},
    }), encoding="utf-8")

    assert load_cached_rules(tmp_path, cache_key) is None


def test_ollama_chat_rejects_truncated_completion(monkeypatch):
    client = OllamaClient.__new__(OllamaClient)
    client.model = "qwen-test"
    client.request_timeout_sec = 1
    client.num_ctx = 8192
    client.num_predict = 4000
    client.temperature = 0.1

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return json.dumps({
                "done_reason": "length",
                "message": {"content": '{"rules": ['},
            }).encode("utf-8")

    monkeypatch.setattr(
        "methodic_parser.urllib.request.urlopen",
        lambda *_args, **_kwargs: FakeResponse(),
    )

    with pytest.raises(RuntimeError, match="обрезан ограничением длины"):
        client._chat("prompt")


def test_font_requirement_is_not_mistyped_as_figure_caption():
    rule = ExtractedRule.model_validate({
        "rule_type_code": "figure_caption",
        "category": "figures",
        "name": "Подпись к рисунку",
        "description": "Гарнитура шрифта — Times New Roman.",
        "quote": (
            "Гарнитура шрифта — Times New Roman для надписей на рисунке "
            "и подрисуночных подписях."
        ),
        "strictness": "warning",
        "verification_method": "llm_recommendation",
        "scope": "figures",
    })

    _correct_obvious_rule_type(rule)

    assert rule.rule_type_code == "font_name"
    assert rule.scope == "main_text"
    assert rule.target_element is None


def test_extraction_keeps_valid_rules_when_one_object_is_invalid(monkeypatch):
    client = OllamaClient.__new__(OllamaClient)
    client.model = "qwen-test"
    monkeypatch.setattr(
        client,
        "_chat",
        lambda _prompt: json.dumps({
            "rules": [
                {
                    "rule_type_code": "structure_required",
                    "category": "structure",
                    "name": "Структура документа",
                    "description": "ВКР должна включать введение и заключение.",
                    "parameters": {"required_sections": ["ВВЕДЕНИЕ"]},
                    "quote": "ВКР должна включать введение и заключение.",
                    "strictness": "warning",
                    "verification_method": "llm_recommendation",
                    "scope": "structure",
                },
                {
                    "rule_type_code": "unknown_type",
                    "category": "general",
                    "name": "Неверное правило",
                    "description": "Неверный тип",
                    "quote": "Текст",
                    "strictness": "warning",
                    "verification_method": "llm_recommendation",
                    "scope": "all",
                },
            ]
        }, ensure_ascii=False),
    )
    chunk = Chunk(
        chunk_id=1,
        title="Раздел",
        text="ВКР должна включать введение и заключение.",
        start_char=0,
        end_char=len("ВКР должна включать введение и заключение."),
    )

    rules, retries, error, review_candidates = client.extract_rules(
        chunk,
        "Методичка",
        max_retries=1,
    )

    assert retries == 0
    assert error == ""
    assert len(rules) == 1
    assert rules[0].rule_type_code == "structure_required"
    assert len(review_candidates) == 1
    assert review_candidates[0]["review_reason"] == "schema_validation_failed"


def test_extraction_marks_nonmatching_quote_for_review(monkeypatch):
    client = OllamaClient.__new__(OllamaClient)
    client.model = "qwen-test"
    monkeypatch.setattr(
        client,
        "_chat",
        lambda _prompt: json.dumps({
            "rules": [
                {
                    "rule_type_code": "page_numbering",
                    "category": "numbering",
                    "name": "Нумерация страниц",
                    "description": "Нумерация страниц документа",
                    "quote": "Страницы следует нумеровать вверху справа.",
                    "strictness": "warning",
                    "verification_method": "llm_recommendation",
                    "scope": "all",
                },
                {
                    "rule_type_code": "page_numbering",
                    "category": "numbering",
                    "name": "Нумерация страниц",
                    "description": "Страницы документа нумеруются внизу.",
                    "quote": "Страницы документа нумеруются внизу.",
                    "strictness": "warning",
                    "verification_method": "llm_recommendation",
                    "scope": "all",
                },
            ]
        }, ensure_ascii=False),
    )
    chunk_text = "Страницы документа нумеруются внизу."
    chunk = Chunk(1, "Нумерация", chunk_text, 0, len(chunk_text))

    rules, _retries, error, review_candidates = client.extract_rules(
        chunk,
        "Методичка",
        max_retries=1,
    )

    assert error == ""
    assert len(rules) == 1
    assert rules[0].quote == chunk_text
    assert rules[0].needs_human_review
    assert len(review_candidates) == 1
    assert review_candidates[0]["kind"] == "quote_unverified_candidate"
    assert review_candidates[0]["review_reason"] == "quote_not_found"
    assert review_candidates[0]["candidate"]["quote"] == (
        "Страницы следует нумеровать вверху справа."
    )


def test_unparameterized_code_rule_is_quarantined(monkeypatch):
    client = OllamaClient.__new__(OllamaClient)
    client.model = "qwen-test"
    quote = "Поля страницы задаются согласно требованиям стандарта."
    monkeypatch.setattr(
        client,
        "_chat",
        lambda _prompt: json.dumps({
            "rules": [{
                "rule_type_code": "margins",
                "category": RULE_TYPES_BY_CODE["margins"].category,
                "name": "Поля страницы",
                "description": "Требование к полям страницы",
                "quote": quote,
                "parameters": {},
                "strictness": "warning",
                "verification_method": "code",
                "scope": "all",
            }]
        }, ensure_ascii=False),
    )
    chunk = Chunk(1, "Поля", quote, 0, len(quote))

    rules, _retries, error, review_candidates = client.extract_rules(
        chunk,
        "Методичка",
        max_retries=1,
    )

    assert error == ""
    assert rules == []
    assert len(review_candidates) == 1
    assert review_candidates[0]["kind"] == "uncheckable_code_candidate"
    assert review_candidates[0]["review_reason"] == "missing_parameters"


def test_toc_entry_with_unicode_ellipsis_is_quarantined(monkeypatch):
    client = OllamaClient.__new__(OllamaClient)
    client.model = "qwen-test"
    quote = "1 ОЦЕНКА ЭФФЕКТИВНОСТИ РАБОТЫ ОБОРУДОВАНИЯ …………….6"
    monkeypatch.setattr(
        client,
        "_chat",
        lambda _prompt: json.dumps({
            "rules": [{
                "rule_type_code": "abstract_content",
                "category": RULE_TYPES_BY_CODE["abstract_content"].category,
                "name": "Содержание реферата",
                "description": quote,
                "quote": quote,
                "strictness": "info",
                "verification_method": "llm_recommendation",
                "scope": "all",
            }]
        }, ensure_ascii=False),
    )
    chunk = Chunk(1, "Оглавление", quote, 0, len(quote))

    rules, _retries, error, review_candidates = client.extract_rules(
        chunk,
        "Методичка",
        max_retries=1,
    )

    assert error == ""
    assert rules == []
    assert len(review_candidates) == 1
    assert review_candidates[0]["kind"] == "toc_or_page_marker_candidate"


def test_font_size_range_does_not_become_absolute_parameter(monkeypatch):
    client = OllamaClient.__new__(OllamaClient)
    client.model = "qwen-test"
    range_quote = (
        "Размер шрифта для данных в таблице может быть меньше на 1–2 пт, "
        "чем шрифт основного текста."
    )
    fixed_quote = "Размер шрифта основного текста — 14 пт."
    chunk_text = f"{range_quote} {fixed_quote}"
    monkeypatch.setattr(
        client,
        "_chat",
        lambda _prompt: json.dumps({
            "rules": [
                {
                    "rule_type_code": "font_size",
                    "category": RULE_TYPES_BY_CODE["font_size"].category,
                    "name": "Размер шрифта",
                    "description": "Размер шрифта для данных в таблице",
                    "quote": range_quote,
                    "parameters": {"font_size_pt": 2},
                    "strictness": "warning",
                    "verification_method": "code",
                    "scope": "all",
                },
                {
                    "rule_type_code": "font_size",
                    "category": RULE_TYPES_BY_CODE["font_size"].category,
                    "name": "Размер шрифта",
                    "description": "Размер шрифта основного текста",
                    "quote": fixed_quote,
                    "parameters": {"font_size_pt": 2},
                    "strictness": "warning",
                    "verification_method": "code",
                    "scope": "all",
                },
            ]
        }, ensure_ascii=False),
    )
    chunk = Chunk(1, "Шрифт", chunk_text, 0, len(chunk_text))

    rules, _retries, error, review_candidates = client.extract_rules(
        chunk,
        "Методичка",
        max_retries=1,
    )

    assert error == ""
    assert len(rules) == 1
    assert rules[0].parameters == {"font_size_pt": 14}
    assert rules[0].scope == "main_text"
    assert len(review_candidates) == 1
    assert review_candidates[0]["kind"] == "uncheckable_code_candidate"
    assert review_candidates[0]["candidate"]["parameters"] == {}
    assert review_candidates[0]["candidate"]["scope"] == "tables"


def test_obvious_rule_type_conflicts_are_corrected_or_quarantined(monkeypatch):
    client = OllamaClient.__new__(OllamaClient)
    client.model = "qwen-test"
    quote_to_wrong_type = [
        (
            "Таблицу располагают непосредственно после текста, в котором она впервые упоминается.",
            "page_numbering",
        ),
        (
            "На все таблицы в отчете должны быть ссылки.",
            "figure_reference",
        ),
        (
            "Заголовки второго уровня следует начинать с абзацного отступа.",
            "paragraph_indent",
        ),
        (
            "Изучение литературы по теме исследования и ее систематизация.",
            "abstract_content",
        ),
        (
            "Начать с настройки параметров файла ВКР.",
            "structure_required",
        ),
    ]
    rules_data = []
    for quote, wrong_type in quote_to_wrong_type:
        category = RULE_TYPES_BY_CODE[wrong_type].category
        rules_data.append({
            "rule_type_code": wrong_type,
            "category": getattr(category, "value", category),
            "name": RULE_TYPES_BY_CODE[wrong_type].name,
            "description": quote,
            "quote": quote,
            "strictness": "info",
            "verification_method": (
                "code"
                if wrong_type in ("page_numbering", "figure_reference")
                else "llm_recommendation"
            ),
            "scope": "all",
        })
    chunk_text = "\n".join(quote for quote, _ in quote_to_wrong_type)
    monkeypatch.setattr(
        client,
        "_chat",
        lambda _prompt: json.dumps({"rules": rules_data}, ensure_ascii=False),
    )
    chunk = Chunk(
        1,
        "Требования",
        chunk_text,
        0,
        len(chunk_text),
        section_context="Раздел о требованиях к ВКР",
    )

    rules, _retries, error, review_candidates = client.extract_rules(
        chunk,
        "Методичка",
        max_retries=1,
    )

    assert error == ""
    assert [rule.rule_type_code for rule in rules] == [
        "table_placement",
        "table_reference",
        "heading_level_2",
    ]
    assert [rule.verification_method for rule in rules] == [
        "llm_recommendation",
        "llm_recommendation",
        "llm_recommendation",
    ]
    assert all(rule.needs_human_review for rule in rules)
    assert {candidate["kind"] for candidate in review_candidates} == {
        "rule_type_unverified_candidate"
    }
    assert all(
        candidate["review_reason"] == "rule_type_not_supported_by_quote"
        for candidate in review_candidates
    )


def test_figure_table_and_toc_types_are_corrected_and_questions_rejected(monkeypatch):
    client = OllamaClient.__new__(OllamaClient)
    client.model = "qwen-test"
    samples = [
        (
            "Все иллюстрации в тексте должны быть нумерованы арабскими цифрами.",
            "figure_reference",
        ),
        (
            "Слово «Рисунок», его номер и наименование располагают под рисунком.",
            "figure_reference",
        ),
        (
            "Таблицы ограничивают линиями.",
            "table_numbering",
        ),
        (
            "Содержание включает введение, заключение и список источников.",
            "paragraph_indent",
        ),
        (
            "Логика построения текста — от общего к частному.",
            "scientific_style",
        ),
        (
            "В третьей главе рассмотрены правила оформления библиографических ссылок.",
            "structure_required",
        ),
        (
            "13. Можно ли переносить таблицу на другую страницу?",
            "table_numbering",
        ),
    ]
    rules_data = []
    for quote, wrong_type in samples:
        category = RULE_TYPES_BY_CODE[wrong_type].category
        rules_data.append({
            "rule_type_code": wrong_type,
            "category": getattr(category, "value", category),
            "name": RULE_TYPES_BY_CODE[wrong_type].name,
            "description": quote,
            "quote": quote,
            "strictness": "info",
            "verification_method": (
                "code"
                if wrong_type in ("figure_reference", "table_numbering")
                else "llm_recommendation"
            ),
            "scope": "all",
        })
    chunk_text = "\n".join(quote for quote, _ in samples)
    monkeypatch.setattr(
        client,
        "_chat",
        lambda _prompt: json.dumps({"rules": rules_data}, ensure_ascii=False),
    )
    chunk = Chunk(1, "Требования", chunk_text, 0, len(chunk_text))

    rules, _retries, error, review_candidates = client.extract_rules(
        chunk,
        "Методичка",
        max_retries=1,
    )

    assert error == ""
    assert [rule.rule_type_code for rule in rules] == [
        "figure_numbering",
        "figure_caption",
        "table_format",
        "toc_format",
    ]
    assert all(rule.verification_method == "llm_recommendation" for rule in rules)
    assert [candidate["kind"] for candidate in review_candidates] == [
        "rule_type_unverified_candidate",
        "rule_type_unverified_candidate",
        "non_requirement_candidate",
    ]


def test_category_mismatch_is_normalized_for_manual_review():
    rule = ExtractedRule.model_validate({
        "id": "HEADING_LEVEL_1",
        "rule_type_code": "heading_level_1",
        "category": "structure",
        "name": "Заголовки",
        "description": "Требование к заголовкам",
        "parameters": {"case": "uppercase"},
        "quote": "Заголовки оформляются прописными буквами.",
        "confidence": 1.0,
        "strictness": "error",
        "verification_method": "code",
        "scope": "headings",
    })

    assert rule.category == "headings"
    assert rule.needs_human_review
    assert rule.review_reason.startswith("category_normalized")


def test_missing_category_is_derived_without_review():
    rule = ExtractedRule.model_validate({
        "id": "INTRODUCTION",
        "rule_type_code": "introduction_content",
        "name": "Требования к введению",
        "description": "Во введении указываются цель и задачи исследования.",
        "parameters": {},
        "quote": "Во введении указываются цель и задачи исследования.",
        "confidence": 0.9,
        "strictness": "warning",
        "verification_method": "llm_recommendation",
        "scope": "structure",
    })

    assert rule.category == RULE_TYPES_BY_CODE["introduction_content"].category
    assert not rule.needs_human_review


def test_semantic_rule_can_have_empty_parameters():
    rule = ExtractedRule.model_validate({
        "id": "INTRODUCTION",
        "rule_type_code": "introduction_content",
        "name": "Требования к введению",
        "description": "Во введении указываются цель и задачи исследования.",
        "parameters": {},
        "quote": "Во введении указываются цель и задачи исследования.",
        "confidence": 0.9,
        "strictness": "warning",
        "verification_method": "llm_recommendation",
        "scope": "structure",
    })

    stats = post_process_rules([rule])

    assert not rule.needs_human_review
    assert not rule.review_reason
    assert stats["rules_without_parameters"] == 0


def test_english_display_text_is_replaced_with_russian_catalog_text():
    rule = ExtractedRule.model_validate({
        "id": "PAGE_MARGINS",
        "rule_type_code": "margins",
        "category": "document_settings",
        "name": "Field Size",
        "description": "Size of the fields: left 30 mm, right 15 mm.",
        "parameters": {},
        "quote": "Размеры полей: левое — 30 мм, правое — 15 мм.",
        "confidence": 0.9,
        "strictness": "error",
        "verification_method": "code",
        "scope": "all",
    })

    post_process_rules([rule])

    assert rule.name == "Поля страницы"
    assert rule.description == RULE_TYPES_BY_CODE["margins"].description
    assert "human_name_replaced_with_russian_catalog_label" in rule.review_reason
    assert "english_description_replaced_with_catalog_text" in rule.review_reason
    assert "missing_parameters" in rule.review_reason


def test_extraction_uses_page_marker_when_quote_location_is_missing(monkeypatch):
    client = OllamaClient.__new__(OllamaClient)
    client.model = "qwen-test"
    monkeypatch.setattr(
        client,
        "_chat",
        lambda _prompt: json.dumps({
            "rules": [{
                "rule_type_code": "page_numbering",
                "category": "numbering",
                "name": "Поля страницы",
                "description": "Размеры полей страницы",
                "parameters": {},
                "quote": "Размеры полей: левое — 30 мм, правое — 15 мм, верхнее и нижнее — 20 мм.",
                "strictness": "error",
                "verification_method": "code",
                "scope": "all",
            }]
        }, ensure_ascii=False),
    )
    chunk_text = (
        "[[PAGE:7]]\nОглавление\n\n"
        "[[PAGE:8]]\nРазмеры полей: левое — 30 мм, правое — 15 мм,\n"
        "верхнее и ниж-\nнее — 20 мм."
    )
    chunk = Chunk(1, "Поля", chunk_text, 0, len(chunk_text), page_number=7)

    rules, retries, error, _review_candidates = client.extract_rules(
        chunk,
        "Методичка",
        max_retries=1,
    )

    assert retries == 0
    assert error == ""
    assert rules[0].rule_type_code == "margins"
    assert rules[0].parameters == {
        "left_mm": 30,
        "right_mm": 15,
        "top_mm": 20,
        "bottom_mm": 20,
    }
    assert rules[0].id.startswith("MARGINS_")
    assert rules[0].name == "Поля страницы"
    assert rules[0].category == "document_settings"
    assert rules[0].confidence is None
    assert rules[0].needs_human_review
    assert rules[0].quote_location == "Страница 8"


def test_placeholder_quote_is_rejected():
    try:
        ExtractedRule.model_validate({
            "id": "NUMBERING",
            "rule_type_code": "page_numbering",
            "category": "numbering",
            "name": "Нумерация",
            "description": "Нумерация не указана",
            "parameters": {},
            "quote": "Не указано",
            "confidence": 0.8,
            "strictness": "error",
            "verification_method": "code",
            "scope": "main_text",
        })
    except Exception:
        pass
    else:
        raise AssertionError("Placeholder quote must be rejected")


def test_code_rule_without_parameters_requires_review():
    rule = ExtractedRule.model_validate({
        "id": "PAGE_MARGINS",
        "rule_type_code": "margins",
        "category": "document_settings",
        "name": "Поля страницы",
        "description": "Требование к полям",
        "parameters": {},
        "quote": "Поля страницы не заданы",
        "confidence": 0.9,
        "strictness": "error",
        "verification_method": "code",
        "scope": "all",
    })

    post_process_rules([rule])

    assert rule.needs_human_review
    assert rule.review_reason == "missing_parameters"


def test_post_process_keeps_candidates_but_flags_nonverifiable_rules():
    missing_params = ExtractedRule.model_validate({
        "id": "NUMBERING",
        "rule_type_code": "page_numbering",
        "category": "numbering",
        "name": "Нумерация",
        "description": "Нумерация страниц",
        "parameters": {},
        "quote": "Нумерация в отчете",
        "confidence": 1.0,
        "strictness": "error",
        "verification_method": "code",
        "scope": "all",
    })
    toc_quote = ExtractedRule.model_validate({
        "id": "TABLES",
        "rule_type_code": "table_numbering",
        "category": "tables",
        "name": "Таблицы",
        "description": "Раздел таблиц",
        "parameters": {"continuous": True},
        "quote": "Таблицы ................................................................ 52",
        "confidence": 1.0,
        "strictness": "error",
        "verification_method": "code",
        "scope": "tables",
    })

    rules = [missing_params, toc_quote]
    post_process_rules(rules)

    assert len(rules) == 2
    assert missing_params.needs_human_review
    assert missing_params.review_reason == "missing_parameters"
    assert toc_quote.needs_human_review
    assert toc_quote.review_reason == "toc_or_page_marker"


def test_candidate_statistics_do_not_claim_catalog_coverage():
    rule = ExtractedRule.model_validate({
        "id": "PAGE_MARGINS",
        "rule_type_code": "margins",
        "category": "document_settings",
        "name": "Поля страницы",
        "description": "Размеры полей",
        "parameters": {"left_mm": 30},
        "quote": "Левое поле составляет 30 мм.",
        "confidence": 0.9,
        "strictness": "error",
        "verification_method": "code",
        "scope": "all",
    })

    stats = post_process_rules([rule])

    assert stats["candidate_rules"] == 1
    assert stats["candidate_type_count"] == 1
    assert stats["confirmed_rules"] == 0
    assert stats["rules_without_parameters"] == 0
    assert stats["review_reasons"].get("missing_parameters", 0) == 0
    assert "coverage_percent" not in stats
    assert set(stats["by_type"]) == {"margins"}


def test_chunking_keeps_preamble_and_respects_size_limit_with_offsets():
    text = (
        "Вводное требование из начала документа.\n\n"
        "# 1 Общие требования\n"
        "Первый абзац с правилом.\n\n"
        "Очень длинный абзац " + ("содержит важный текст " * 8)
    )

    chunks = chunk_by_headings(text, max_chunk_chars=60)

    assert chunks[0].title == "Вводная часть"
    assert "Вводное требование" in chunks[0].text
    assert all(len(chunk.text) <= 60 for chunk in chunks)
    assert all(
        text[chunk.start_char:chunk.end_char] == chunk.text
        for chunk in chunks
    )
    chunk_content = "".join(chunk.text for chunk in chunks)
    assert "Вводное требование" in chunk_content
    assert "важный текст" in chunk_content


def test_pdf_page_cleaning_removes_repeated_marginalia_and_keeps_page_markers():
    text = _clean_pdf_pages([
        "Название методички\nПравило первой страницы.\n1\n",
        "Название методички\nПравило второй страницы.\n2\n",
        "Название методички\nПравило третьей страницы.\n3\n",
    ])

    assert "Название методички" not in text
    assert "\n1\n" not in text
    assert "[[PAGE:1]]" in text
    assert "[[PAGE:2]]" in text
    assert "Правило третьей страницы." in text


def test_deduplication_uses_evidence_and_parameters_not_model_id():
    def rule(rule_type, parameters, quote, rule_id="SAME_ID"):
        return ExtractedRule.model_validate({
            "id": rule_id,
            "rule_type_code": rule_type,
            "category": "document_settings",
            "name": rule_id,
            "description": "Правило",
            "parameters": parameters,
            "quote": quote,
            "confidence": 0.8,
            "strictness": "error",
            "verification_method": "code",
            "scope": "main_text",
        })

    rules = [
        rule("font_size", {"font_size_pt": 14}, "Шрифт 14 пт.", "MODEL_ID_A"),
        rule("font_size", {"font_size_pt": 14}, "Шрифт 14 пт.", "MODEL_ID_B"),
        rule("font_size", {"font_size_pt": 12}, "В таблицах 12 пт."),
    ]

    deduplicated = deduplicate_rules(rules)

    assert len(deduplicated) == 2
    assert {item.parameters["font_size_pt"] for item in deduplicated} == {12, 14}
