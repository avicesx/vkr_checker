# -*- coding: utf-8 -*-
"""
Кросс-командная проверка контракта: реальные наборы правил движка
(backend/rule_engine/rules из репозитория vkr_checker) должны проходить
валидацию нашими Pydantic-моделями формата 2.2.0.

Фикстуры — копии файлов движка (vkr-rule-engine-test 5.3.0 и профили).
Если движок обновит формат или наборы, фикстуры нужно обновить вместе
с реестром (build_contract_registry.py) — расхождение в этом тесте
означает рассинхрон контракта между командами.
"""
import json
from pathlib import Path

import pytest

from contract_models import validate_ruleset

FIXTURES = Path(__file__).parent / "fixtures" / "engine_rulesets"

FILES = [
    ("vkr_test_rules.json", "vkr-rule-engine-test", None, 58),
    ("mpgu.json", "mpgu-vkr-profile", "vkr-rule-engine-test", 5),
    ("urfu.json", "urfu-vkr-profile", "vkr-rule-engine-test", 6),
    ("urgpu.json", "urgpu-vkr-profile", "vkr-rule-engine-test", 33),
]


@pytest.mark.parametrize("filename,ruleset_id,extends,rules_count", FILES)
def test_engine_ruleset_validates_against_contract_models(
    filename, ruleset_id, extends, rules_count
):
    data = json.loads((FIXTURES / filename).read_text(encoding="utf-8"))
    ruleset = validate_ruleset(data)
    assert ruleset.ruleset_id == ruleset_id
    assert ruleset.extends == extends
    assert len(ruleset.rules) == rules_count
