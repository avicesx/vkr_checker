# -*- coding: utf-8 -*-
"""
Тесты адаптера контракт -> legacy (contract_to_legacy.py).

Адаптер — временный инструмент для локальной проверки ВКР до готовности
движка backend'а; тесты фиксируют покрытие и честность статистики.
"""
import json
from pathlib import Path

import pytest

import contract_to_legacy as c2l


CONTRACT_RULE = {
    "rule_id": "MARGIN_X1",
    "code": "margin",
    "message": "Поля не соответствуют",
    "quote": "левое — 30 мм",
    "params": {"left_mm": 30, "right_mm": 15, "top_mm": 20, "bottom_mm": 20},
    "target": {"scope": "sections"},
}


def test_margin_converts_with_all_sides():
    rule, reason = c2l.convert_rule(CONTRACT_RULE)
    assert reason == ""
    assert rule.rule_type_code == "margins"
    assert rule.params["left_mm"] == 30
    assert rule.params["tolerance_mm"] == 1.0


def test_margin_without_sides_is_skipped():
    rule, reason = c2l.convert_rule({**CONTRACT_RULE, "params": {}})
    assert rule is None
    assert "margin" in reason


def test_font_converts_family_and_size():
    rule, _ = c2l.convert_rule({**CONTRACT_RULE, "code": "font",
                                "params": {"family": "Times New Roman", "size_pt": 14}})
    assert rule.rule_type_code == "font_name"
    assert rule.params == {"font_name": "Times New Roman", "font_size_pt": 14}


def test_line_spacing_requires_ratio():
    rule, _ = c2l.convert_rule({**CONTRACT_RULE, "code": "line_spacing", "params": {"ratio": 1.5}})
    assert rule.params == {"line_spacing": 1.5}
    rule, reason = c2l.convert_rule({**CONTRACT_RULE, "code": "line_spacing", "params": {}})
    assert rule is None


def test_indent_converts_mm_to_cm():
    rule, _ = c2l.convert_rule({**CONTRACT_RULE, "code": "indent",
                                "params": {"first_line_mm": 12.5}})
    assert rule.rule_type_code == "paragraph_indent"
    assert rule.params["first_line_indent_cm"] == 1.25


def test_page_format_detects_a4():
    rule, _ = c2l.convert_rule({**CONTRACT_RULE, "code": "page_format",
                                "params": {"width_mm": 210, "height_mm": 297}})
    assert rule.params == {"format": "A4"}
    rule, _ = c2l.convert_rule({**CONTRACT_RULE, "code": "page_format",
                                "params": {"width_mm": 220, "height_mm": 310}})
    assert rule.params["page_width_cm"] == 22.0


def test_unsupported_codes_are_skipped_honestly():
    rule, reason = c2l.convert_rule({**CONTRACT_RULE, "code": "bibliography_format", "params": {}})
    assert rule is None
    assert "нет локального чекера" in reason


def test_ruleset_conversion_validates_as_legacy():
    extraction = {
        "ruleset": {
            "ruleset_id": "t",
            "ruleset_version": "1",
            "rules": [CONTRACT_RULE,
                      {**CONTRACT_RULE, "rule_id": "X", "code": "bibliography_format", "params": {}}],
        }
    }
    ruleset, coverage = c2l.convert_ruleset(extraction)
    assert coverage["contract_rules"] == 2
    assert coverage["converted"] == 1
    assert coverage["skipped"] == 1
    # Результат проходит валидацию legacy-модели и сериализуется.
    payload = ruleset.export_ruleset()
    assert len(payload["rules"]) == 1
    from models import RuleSet
    RuleSet.model_validate(payload)


def test_heading_format_uppercase_maps_to_level_1():
    rule, _ = c2l.convert_rule({**CONTRACT_RULE, "code": "heading_format",
                                "params": {"case": "uppercase", "alignment": "center",
                                           "trailing_dot": "forbid"}})
    assert rule.rule_type_code == "heading_level_1"
    assert rule.params["case"] == "uppercase"
    assert rule.params["ends_with_dot"] is False  # forbid == запрет точки


def test_heading_format_require_dot_maps_to_true():
    rule, _ = c2l.convert_rule({**CONTRACT_RULE, "code": "heading_format",
                                "params": {"case": "capitalized", "alignment": "left",
                                           "trailing_dot": "require"}})
    assert rule.rule_type_code == "heading_level_2"
    assert rule.params["ends_with_dot"] is True
