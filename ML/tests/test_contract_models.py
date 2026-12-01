# -*- coding: utf-8 -*-
"""
Приёмочные тесты формата правил (контракт 2.2.0).

Проверяют три вещи:
1. `contract_registry.py` не расходится с RULES_CONTRACT.md (drift-гард).
2. Все JSON-примеры правил и наборов, встроенные в контракт, валидны.
3. Сценарии отказа из §6 контракта отвергаются с ожидаемым типом ошибки pydantic.
"""
import json
import re
from pathlib import Path

import pytest
from pydantic import ValidationError

import build_contract_registry as gen
import contract_registry as reg
from contract_models import RULE_MODELS, RuleSet, validate_ruleset

CONTRACT_PATH = Path(__file__).resolve().parents[2] / "RULES_CONTRACT.md"


# ----------------------------------------------------------------------------
# 1. Синхронизация реестра с документом
# ----------------------------------------------------------------------------

def test_registry_matches_contract():
    parsed = gen.parse_contract(CONTRACT_PATH)
    for name in ("codes", "params", "nested_models", "scopes", "roles", "contexts"):
        assert getattr(reg, name.upper()) == parsed[name], (
            f"{name.upper()} расходится с RULES_CONTRACT.md — "
            "перегенерируйте: python build_contract_registry.py"
        )


def test_registry_counts():
    assert len(reg.CODES) == 49
    assert sum(len(v) for v in reg.PARAMS.values()) == 215
    assert sum(
        1 for params in reg.PARAMS.values() for p in params.values() if p["required"]
    ) == 5
    assert len(reg.SCOPES) == 13
    assert len(reg.ROLES) == 12
    assert len(reg.DEFAULT_EXCLUDED_CONTEXTS) == 7


def test_every_code_has_rule_and_params_model():
    assert set(RULE_MODELS) == set(reg.CODES)
    assert set(reg.PARAMS) == set(reg.CODES)


# ----------------------------------------------------------------------------
# 2. Примеры из контракта
# ----------------------------------------------------------------------------

def _contract_rule_examples():
    text = CONTRACT_PATH.read_text(encoding="utf-8")
    pattern = re.compile(r"<!-- rule: (\w+) -->\s*```json\s*(\{.*?\})\s*```", re.S)
    return [(m.group(1), m.group(2)) for m in pattern.finditer(text)]


def _contract_ruleset_examples():
    text = CONTRACT_PATH.read_text(encoding="utf-8")
    pattern = re.compile(r"<!-- example: (\w+) -->\s*```json\s*(\{.*?\})\s*```", re.S)
    return [
        (m.group(1), m.group(2))
        for m in pattern.finditer(text)
        if '"ruleset_id"' in m.group(2)
    ]


@pytest.mark.parametrize("code,payload", _contract_rule_examples())
def test_contract_rule_example_validates(code, payload):
    RULE_MODELS[code].model_validate(json.loads(payload))


@pytest.mark.parametrize("name,payload", _contract_ruleset_examples())
def test_contract_ruleset_example_validates(name, payload):
    ruleset = validate_ruleset(json.loads(payload))
    assert ruleset.ruleset_id


def test_contract_rule_examples_cover_all_codes():
    assert {code for code, _ in _contract_rule_examples()} == set(reg.CODES)


# ----------------------------------------------------------------------------
# 3. Сценарии отказа из §6
# ----------------------------------------------------------------------------

def _ruleset_with(rule: dict) -> dict:
    return {"ruleset_id": "t", "ruleset_version": "1", "rules": [rule]}


FONT_RULE = {"rule_id": "r", "code": "font", "message": "m", "params": {}}

REFUSAL_SCENARIOS = [
    ("unknown_code",
     _ruleset_with({"rule_id": "r", "code": "shrift", "message": "m", "params": {}}),
     "union_tag_invalid"),
    ("extra_param",
     _ruleset_with({**FONT_RULE, "params": {"shrift": "x"}}),
     "extra_forbidden"),
    ("wrong_type",
     _ruleset_with({**FONT_RULE, "params": {"size_pt": "крупный"}}),
     "float_parsing"),
    ("missing_rule_id",
     _ruleset_with({"code": "font", "message": "m", "params": {}}),
     "missing"),
    ("missing_params",
     _ruleset_with({"rule_id": "r", "code": "font", "message": "m"}),
     "missing"),
    ("missing_message",
     _ruleset_with({"rule_id": "r", "code": "font", "params": {}}),
     "missing"),
    ("blank_rule_id",
     _ruleset_with({**FONT_RULE, "rule_id": "   "}),
     "value_error"),
    ("empty_message",
     _ruleset_with({**FONT_RULE, "message": "   "}),
     "value_error"),
    ("bad_scope_for_code",
     _ruleset_with({**FONT_RULE, "target": {"scope": "toc"}}),
     "value_error"),
    ("bad_scope_literal",
     _ruleset_with({**FONT_RULE, "target": {"scope": "nowhere"}}),
     "literal_error"),
    ("exclude_roles_bad_scope",
     _ruleset_with({**FONT_RULE, "target": {"scope": "body_text", "exclude_roles": ["appendix"]}}),
     "value_error"),
    ("bad_strictness",
     _ruleset_with({**FONT_RULE, "strictness": "fatal"}),
     "literal_error"),
    ("unknown_field",
     _ruleset_with({**FONT_RULE, "name": "x"}),
     "extra_forbidden"),
    ("unknown_ruleset_field",
     {**_ruleset_with(FONT_RULE), "title": "x"},
     "extra_forbidden"),
    ("target_extra",
     _ruleset_with({**FONT_RULE, "target": {"scope": "body_text", "zone": "top"}}),
     "extra_forbidden"),
    ("missing_zone",
     _ruleset_with({"rule_id": "r", "code": "page_number_position", "message": "m", "params": {}}),
     "missing"),
    ("empty_level_markers",
     _ruleset_with({"rule_id": "r", "code": "list_format", "message": "m",
                    "params": {"level_markers": []}}),
     "too_short"),
    ("empty_rules",
     {"ruleset_id": "t", "ruleset_version": "1", "rules": []},
     "too_short"),
    ("duplicate_rule_id",
     {"ruleset_id": "t", "ruleset_version": "1", "rules": [
         FONT_RULE, {**FONT_RULE, "code": "margin"}]},
     "value_error"),
    ("empty_ruleset_id",
     {**_ruleset_with(FONT_RULE), "ruleset_id": "  "},
     "value_error"),
    ("bad_orientation",
     _ruleset_with({"rule_id": "r", "code": "page_format", "message": "m",
                    "params": {"orientation": "diagonal"}}),
     "literal_error"),
    ("params_null",
     _ruleset_with({**FONT_RULE, "params": None}),
     "model_type"),
    ("ruleset_version_number",
     {**_ruleset_with(FONT_RULE), "ruleset_version": 1},
     "string_type"),
    ("heading_page_break_both_empty",
     _ruleset_with({"rule_id": "r", "code": "heading_page_break", "message": "m",
                    "params": {"roles": [], "forbid_new_page_roles": []}}),
     "value_error"),
    ("heading_page_break_roles_intersection",
     _ruleset_with({"rule_id": "r", "code": "heading_page_break", "message": "m",
                    "params": {"roles": ["main_chapter"],
                               "forbid_new_page_roles": ["main_chapter"]}}),
     "value_error"),
]


@pytest.mark.parametrize(
    "name,data,error_type", REFUSAL_SCENARIOS, ids=[s[0] for s in REFUSAL_SCENARIOS]
)
def test_refusal_scenario(name, data, error_type):
    with pytest.raises(ValidationError) as exc_info:
        validate_ruleset(data)
    assert error_type in {err["type"] for err in exc_info.value.errors()}


# ----------------------------------------------------------------------------
# 4. Значения по умолчанию и экспорт
# ----------------------------------------------------------------------------

def test_defaults_applied():
    ruleset = validate_ruleset(_ruleset_with(FONT_RULE))
    rule = ruleset.rules[0]
    assert rule.target.scope == "body_text"  # область по умолчанию кода font
    assert rule.strictness == "error"
    assert rule.params.size_tolerance_pt == 0.5
    assert rule.params.normalize_family is True
    assert rule.target.exclude_contexts == reg.DEFAULT_EXCLUDED_CONTEXTS


def test_default_scope_comes_from_code():
    ruleset = validate_ruleset(_ruleset_with(
        {"rule_id": "r", "code": "margin", "message": "m", "params": {}}
    ))
    assert ruleset.rules[0].target.scope == "sections"


def test_export_roundtrip():
    data = _ruleset_with(
        {"rule_id": "r", "code": "margin", "message": "m",
         "params": {"left_mm": 30, "right_mm": 15}}
    )
    ruleset = validate_ruleset(data)
    exported = ruleset.export_ruleset()
    assert exported["rules"][0]["params"]["left_mm"] == 30
    # Экспортированный набор снова валидируется.
    assert isinstance(validate_ruleset(exported), RuleSet)
