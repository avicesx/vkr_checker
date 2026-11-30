"""Тесты точного переиспользования методичек и классификации версий по кафедрам."""
from __future__ import annotations

from pathlib import Path

from guideline_registry import GuidelineVersionRegistry
from methodic_parser import Chunk, ExtractedRule, MethodicParser
from models import (
    GenerationMethod,
    Rule,
    RuleOrigin,
    RuleSet,
    RuleSetMetadata,
    RuleSetStatus,
    RuleStatus,
    TrustLevel,
    VerificationMethod,
)


def build_rule_set_v1() -> RuleSet:
    """Минимальный legacy-набор для проверок реестра (бывший export_schema)."""
    return RuleSet(
        metadata=RuleSetMetadata(
            name="Правила нормоконтроля ВКР v1",
            version="1.0",
            generation_method=GenerationMethod.MANUAL,
            status=RuleSetStatus.ACTIVE,
            trust_level=TrustLevel.ADMIN_VERIFIED,
        ),
        rules=[
            Rule(
                name="PAGE_MARGINS",
                rule_type_code="margins",
                params={"left_mm": 30},
                status=RuleStatus.CONFIRMED,
                origin=RuleOrigin.MANUAL,
                verification_method=VerificationMethod.CODE,
            )
        ],
    )


def _text(paragraphs: list[str]) -> str:
    return "\n\n".join(paragraphs)


def test_exact_content_reuses_ruleset_across_departments(tmp_path: Path):
    registry = GuidelineVersionRegistry(tmp_path / "guidelines.sqlite")
    text = _text(["Поля страницы: левое поле 30 мм.", "Основной шрифт — 14 пт."])
    first = registry.register("Методичка A", text, "department-a")
    expected_ruleset = build_rule_set_v1()
    registry.save_ruleset(first.guideline_id, expected_ruleset)

    match = registry.register("Копия методички", text, "department-b")

    assert first.action == "new_document"
    assert match.action == "exact_match"
    assert match.guideline_id == first.guideline_id
    assert match.ruleset["metadata"]["name"] == expected_ruleset.metadata.name


def test_registry_classifies_editions_and_excerpts(tmp_path: Path):
    registry = GuidelineVersionRegistry(tmp_path / "guidelines.sqlite")
    paragraphs = [f"Пункт {index}: исходное требование." for index in range(20)]
    first = registry.register("Исходная", _text(paragraphs), "department")
    changed = paragraphs.copy()
    changed[8] = "Пункт 8: обновленное требование."
    edition = registry.register("Редакция", _text(changed), "department")
    excerpt = registry.register("Выжимка", _text(paragraphs[:10]), "department")

    assert edition.action == "edition"
    assert edition.relation_type == "edition"
    assert edition.previous_guideline_id == first.guideline_id
    assert edition.similarity >= 0.85
    assert excerpt.action == "excerpt"
    assert excerpt.relation_type == "excerpt"


def test_unrelated_methodic_is_not_linked_as_a_version(tmp_path: Path):
    registry = GuidelineVersionRegistry(tmp_path / "guidelines.sqlite")
    registry.register("Первая", _text(["Требование к полям.", "Требование к шрифту."]), "department")

    unrelated = registry.register(
        "Другая",
        _text(["Правила проведения исследования.", "Описание процедуры анализа."]),
        "department",
    )
    other_department = registry.register(
        "Та же методичка в другой кафедре",
        _text(["Требование к полям.", "Требование к шрифту изменено."]),
        "other-department",
    )

    assert unrelated.action == "new_document"
    assert unrelated.previous_guideline_id is None
    assert other_department.action == "new_document"
    assert other_department.previous_guideline_id is None


def test_methodic_parser_reuses_registry_ruleset_without_calling_model(
    tmp_path: Path,
    monkeypatch,
):
    extracted = ExtractedRule.model_validate({
        "id": "PAGE_MARGINS",
        "rule_type_code": "margins",
        "category": "document_settings",
        "name": "Поля страницы",
        "description": "Размеры полей",
        "parameters": {"left_mm": 30},
        "quote": "Левое поле — 30 мм.",
        "quote_location": "Раздел 1",
        "confidence": 0.95,
        "strictness": "error",
        "verification_method": "code",
        "scope": "all",
        "target_element": "page",
    })
    model_calls = []

    class FakeClient:
        def extract_rules(self, **_kwargs):
            model_calls.append(True)
            return [extracted], 0, "", [{
                "kind": "schema_invalid_rule",
                "needs_human_review": True,
                "review_reason": "schema_validation_failed",
                "candidate": {"rule_type_code": "unknown"},
            }]

    monkeypatch.setattr(
        "methodic_parser.OllamaClient",
        lambda _model, **_kwargs: FakeClient(),
    )
    monkeypatch.setattr("methodic_parser.extract_text", lambda _path: "Поля страницы.")
    monkeypatch.setattr(
        "methodic_parser.chunk_by_headings",
        lambda *_args: [Chunk(1, "Общие требования", "Поля страницы.", 0, 15)],
    )
    database_path = tmp_path / "guidelines.sqlite"
    registry_args = {
        "registry_db": str(database_path),
        "department_key": "department",
        "model": "qwen-test",
    }

    first = MethodicParser(
        **registry_args,
        no_cache=True,
        cache_dir=str(tmp_path / "first-cache"),
    ).parse("first.pdf")
    second = MethodicParser(
        **registry_args,
        cache_dir=str(tmp_path / "second-cache"),
    ).parse("second.pdf")

    assert first["metadata"]["name"] == "first"
    assert second["metadata"]["name"] == "first"
    assert second["extraction"]["status"] == "reused"
    assert second["extraction"]["registry"]["action"] == "exact_match"
    assert second["extraction"]["rules_count"] == 1
    assert second["extraction"]["llm_time_sec"] == 0
    assert second["extraction"]["schema_review_candidates"] == 1
    assert second["extraction"]["review_items"][0]["review_reason"] == (
        "schema_validation_failed"
    )
    assert len(model_calls) == 1


def test_diff_guideline_texts():
    from guideline_registry import diff_guideline_texts

    diff = diff_guideline_texts(
        "Абзац один.\n\nАбзац два.\n\nАбзац три.",
        "Абзац один.\n\nАбзац два изменён.\n\nАбзац три.\n\nАбзац четыре.",
    )
    assert diff.unchanged_count == 2
    assert diff.added == ["Абзац четыре."]
    assert diff.removed == []
    assert len(diff.changed) == 1
    assert diff.changed[0][1] == "Абзац два изменён."
    assert diff.needs_extraction
    assert diff.regions_to_extract == ["Абзац четыре.", "Абзац два изменён."]


def test_diff_guideline_texts_removal():
    from guideline_registry import diff_guideline_texts

    diff = diff_guideline_texts("А.\n\nБ.", "А.")
    assert diff.unchanged_count == 1
    assert diff.removed == ["Б."]
    assert not diff.needs_extraction
