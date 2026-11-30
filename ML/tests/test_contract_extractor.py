# -*- coding: utf-8 -*-
"""
Тесты контрактного экстрактора (contract_extractor.py) без вызова Ollama.

Проверяют: валидацию кандидатов, маршрутизацию отказов в review_items,
сборку контрактных правил, обёртку результата и интеграцию с реестром.
"""
import json

import pytest
from pydantic import ValidationError

import contract_registry as reg
import contract_extractor as ce
from contract_models import validate_ruleset


class FakeClient(ce.ContractOllamaClient):
    """Клиент с заранее заготовленными ответами вместо Ollama."""

    def __init__(self, responses):
        self.model = "fake"
        self.request_timeout_sec = 180
        self.num_predict = 4000
        self._responses = list(responses)
        self.prompts = []
        self.calls = []

    def _chat(self, prompt, response_schema=None, num_predict=None, timeout_sec=None, temperature=None):
        self.prompts.append(prompt)
        self.calls.append({"num_predict": num_predict, "timeout_sec": timeout_sec})
        if not self._responses:
            raise RuntimeError("Ответы фейкового клиента исчерпаны")
        response = self._responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def make_client():
    return FakeClient([])


MARGIN_CHUNK_TEXT = (
    "Общие требования\n\n"
    "Размеры полей: левое — 30 мм, правое — 15 мм, верхнее и нижнее — 20 мм.\n\n"
    "Шрифт: 14pt Times New Roman, 1,5 интервала."
)


def margin_candidate(**overrides):
    candidate = {
        "code": "margin",
        "message": "Поля страницы не соответствуют требованиям",
        "quote": "Размеры полей: левое — 30 мм, правое — 15 мм, верхнее и нижнее — 20 мм.",
        "params": {"left_mm": 30, "right_mm": 15, "top_mm": 20, "bottom_mm": 20},
    }
    candidate.update(overrides)
    return candidate


# ----------------------------------------------------------------------------
# Модель кандидата
# ----------------------------------------------------------------------------

def test_candidate_rejects_unknown_code():
    with pytest.raises(ValidationError):
        ce.ContractCandidate.model_validate(margin_candidate(code="shrift"))


def test_candidate_rejects_extra_field():
    with pytest.raises(ValidationError):
        ce.ContractCandidate.model_validate(margin_candidate(confidence=0.9))


def test_candidate_rejects_empty_quote():
    with pytest.raises(ValidationError):
        ce.ContractCandidate.model_validate(margin_candidate(quote="  "))


# ----------------------------------------------------------------------------
# Валидация кандидата и маршрутизация отказов
# ----------------------------------------------------------------------------

def _chunk(text=MARGIN_CHUNK_TEXT):
    return ce.Chunk(
        chunk_id=1, title="Общие требования", text=text,
        start_char=0, end_char=len(text),
    )


def test_valid_candidate_passes():
    client = make_client()
    candidate, rejection = client._validate_candidate(margin_candidate(), _chunk())
    assert rejection is None
    assert candidate is not None
    assert candidate.scope == "sections"  # область по умолчанию кода margin
    assert candidate.needs_human_review  # кандидат всегда ждёт подтверждения


def test_quote_not_found_goes_to_review():
    client = make_client()
    candidate, rejection = client._validate_candidate(
        margin_candidate(quote="Поля должны быть по вкусу автора."), _chunk()
    )
    assert candidate is None
    assert rejection["kind"] == "quote_unverified_candidate"


def test_extra_param_goes_to_review():
    client = make_client()
    candidate, rejection = client._validate_candidate(
        margin_candidate(params={"left_mm": 30, "shrift": "x"}), _chunk()
    )
    assert candidate is None
    assert rejection["kind"] == "params_invalid_candidate"
    assert "extra" in rejection["validation_error"]


def test_scope_not_allowed_goes_to_review():
    client = make_client()
    candidate, rejection = client._validate_candidate(
        margin_candidate(scope="toc"), _chunk()
    )
    assert candidate is None
    assert rejection["kind"] == "scope_rejected_candidate"


def test_self_check_question_goes_to_review():
    client = make_client()
    candidate, rejection = client._validate_candidate(
        margin_candidate(quote="Какие поля страницы установлены?"), _chunk(
            "Какие поля страницы установлены?"
        ),
    )
    assert candidate is None
    assert rejection["kind"] == "non_requirement_candidate"


def test_params_normalized_to_explicit_keys():
    client = make_client()
    candidate, _ = client._validate_candidate(margin_candidate(), _chunk())
    # Умолчания (tolerance_mm и т.п.) не подставляются: их применит движок.
    assert candidate.params == {
        "left_mm": 30, "right_mm": 15, "top_mm": 20, "bottom_mm": 20,
    }


# ----------------------------------------------------------------------------
# Сборка контрактного правила
# ----------------------------------------------------------------------------

def test_build_contract_rule_validates_against_contract():
    client = make_client()
    candidate, _ = client._validate_candidate(margin_candidate(), _chunk())
    rule = ce.build_contract_rule(candidate)
    assert rule["code"] == "margin"
    assert rule["target"] == {"scope": "sections"}
    assert rule["rule_id"].startswith("MARGIN_")
    # Правило проходит полную контрактную валидацию.
    validate_ruleset({
        "ruleset_id": "t", "ruleset_version": "1", "rules": [rule],
    })


# ----------------------------------------------------------------------------
# Полный ответ LLM: rules + recommendations
# ----------------------------------------------------------------------------

def test_extract_candidates_splits_rules_and_recommendations():
    response = json.dumps({
        "rules": [margin_candidate()],
        "recommendations": [{
            "requirement": "Работа должна быть актуальной",
            "quote": "Шрифт: 14pt Times New Roman, 1,5 интервала.",
        }],
    }, ensure_ascii=False)
    client = FakeClient([response])
    candidates, review, retries, error = client.extract_candidates(
        _chunk(), "тест", max_retries=1
    )
    assert error == ""
    assert len(candidates) == 1
    kinds = [item["kind"] for item in review]
    assert "llm_recommendation_candidate" in kinds


def test_extract_candidates_retries_on_garbage():
    client = FakeClient(["не json вовсе", json.dumps({"rules": [], "recommendations": []})])
    candidates, review, retries, error = client.extract_candidates(
        _chunk(), "тест", max_retries=2
    )
    assert error == ""
    assert candidates == []
    assert retries == 1
    assert len(client.prompts) == 2
    assert "ОШИБКА В ПРЕДЫДУЩЕМ ОТВЕТЕ" in client.prompts[1]


def test_prompt_contains_all_codes():
    prompt = ce.build_extraction_prompt(_chunk(), "тест")
    for code in reg.CODES:
        assert f"- {code} —" in prompt
    assert "recommendations" in prompt


# ----------------------------------------------------------------------------
# Пайплайн целиком (с подменённым извлечением текста)
# ----------------------------------------------------------------------------

@pytest.fixture
def fake_methodic(monkeypatch):
    text = (
        "# Общие требования\n\n"
        "Размеры полей: левое — 30 мм, правое — 15 мм, верхнее и нижнее — 20 мм.\n\n"
        "# Шрифты\n\n"
        "Гарнитура шрифта — Times New Roman, размер — 14 пт."
    )
    monkeypatch.setattr(ce, "extract_text", lambda path: text)
    return text


def _llm_response_for_chunk(chunk_text):
    rules = []
    if "полей" in chunk_text:
        rules.append(margin_candidate())
    if "Гарнитура" in chunk_text:
        rules.append({
            "code": "font",
            "message": "Шрифт основного текста не соответствует требованиям",
            "quote": "Гарнитура шрифта — Times New Roman, размер — 14 пт.",
            "params": {"family": "Times New Roman", "size_pt": 14},
        })
    return json.dumps({"rules": rules, "recommendations": []}, ensure_ascii=False)


class EchoClient(FakeClient):
    """Отвечает в зависимости от текста чанка в промте."""

    def __init__(self):
        super().__init__([])

    def _chat(self, prompt, response_schema=None, num_predict=None, timeout_sec=None, temperature=None):
        self.prompts.append(prompt)
        self.calls.append({"num_predict": num_predict, "timeout_sec": timeout_sec})
        return _llm_response_for_chunk(prompt)


def test_pipeline_produces_valid_contract_ruleset(fake_methodic, tmp_path):
    extractor = ce.ContractExtractor(
        client=EchoClient(), cache_dir=str(tmp_path), no_cache=True,
    )
    result = extractor.parse("методичка_тест.pdf")

    assert result["extraction"]["status"] == "completed"
    assert result["extraction"]["rules_count"] == 2
    ruleset = validate_ruleset(result["ruleset"])
    codes = {rule.code for rule in ruleset.rules}
    assert codes == {"margin", "font"}
    # Обёртка сериализуется и валидируется повторно.
    payload = json.loads(json.dumps(result, ensure_ascii=False))
    validate_ruleset(payload["ruleset"])


def test_pipeline_deduplicates_candidates(fake_methodic, tmp_path):
    class DoublingClient(EchoClient):
        def _chat(self, prompt, response_schema=None, num_predict=None, timeout_sec=None, temperature=None):
            data = json.loads(_llm_response_for_chunk(prompt))
            data["rules"] = data["rules"] * 2
            self.calls.append({"num_predict": num_predict})
            return json.dumps(data, ensure_ascii=False)

    extractor = ce.ContractExtractor(
        client=DoublingClient(), cache_dir=str(tmp_path), no_cache=True,
    )
    result = extractor.parse("методичка_тест.pdf")
    assert result["extraction"]["rules_count"] == 2


def test_pipeline_uses_registry_on_exact_match(fake_methodic, tmp_path):
    registry_db = str(tmp_path / "registry.sqlite")
    extractor = ce.ContractExtractor(
        client=EchoClient(), cache_dir=str(tmp_path / "cache"),
        registry_db=registry_db, department_key="psychology",
    )
    first = extractor.parse("методичка_тест.pdf")
    assert first["extraction"]["registry"]["action"] == "new_document"

    second = extractor.parse("методичка_тест.pdf")
    assert second["extraction"]["registry"]["action"] == "exact_match"
    assert second["extraction"]["status"] == "reused"
    validate_ruleset(second["ruleset"])


def test_cache_key_depends_on_contract_format():
    legacy = ce.compute_contract_cache_key("hash", "model-a")
    other_model = ce.compute_contract_cache_key("hash", "model-b")
    assert legacy != other_model
    assert legacy == ce.compute_contract_cache_key("hash", "model-a")


# ----------------------------------------------------------------------------
# Адаптивность: эскалация лимитов и fallback-разбиение чанков
# ----------------------------------------------------------------------------

def test_length_error_escalates_num_predict():
    length_error = RuntimeError(
        "Ответ Ollama обрезан ограничением длины генерации (done_reason=length)"
    )
    ok = json.dumps({"rules": [], "recommendations": []}, ensure_ascii=False)
    client = FakeClient([length_error, ok])
    _, _, retries, error = client.extract_candidates(_chunk(), "тест", max_retries=2)
    assert error == ""
    assert retries == 1
    assert client.calls[0]["num_predict"] == 4000
    assert client.calls[1]["num_predict"] == 8000


def test_timeout_error_escalates_timeout():
    timeout_error = TimeoutError("Ответ Ollama не получен за 180 секунд")
    ok = json.dumps({"rules": [], "recommendations": []}, ensure_ascii=False)
    client = FakeClient([timeout_error, ok])
    _, _, retries, error = client.extract_candidates(_chunk(), "тест", max_retries=2)
    assert error == ""
    assert retries == 1
    assert client.calls[0]["timeout_sec"] == 180
    assert client.calls[1]["timeout_sec"] == 270


# ----------------------------------------------------------------------------
# Дельта-извлечение для новой редакции методички
# ----------------------------------------------------------------------------

_FILLER = "\n\n".join(
    f"Пояснительный абзац номер {i} без формальных требований." for i in range(1, 16)
)

TEXT_V1 = (
    "# Общие требования\n\n"
    "Размеры полей: левое — 30 мм, правое — 15 мм, верхнее и нижнее — 20 мм.\n\n"
    + _FILLER +
    "\n\n# Шрифты\n\n"
    "Гарнитура шрифта — Times New Roman, размер — 14 пт.\n\n"
    "Междустрочный интервал – 1,5."
)


def test_delta_extraction_transfers_rules_and_extracts_changes(monkeypatch, tmp_path):
    registry_db = str(tmp_path / "registry.sqlite")
    monkeypatch.setattr(ce, "extract_text", lambda p: TEXT_V1)
    first = ce.ContractExtractor(
        client=EchoClient(), cache_dir=str(tmp_path / "cache"),
        registry_db=registry_db, department_key="dep",
    )
    r1 = first.parse("методичка.pdf")
    assert r1["extraction"]["registry"]["action"] == "new_document"
    assert r1["extraction"]["rules_count"] == 2  # margin + font

    # Редакция 2: меняется только абзац про интервал (1,5 -> 2,0).
    text_v2 = TEXT_V1.replace("Междустрочный интервал – 1,5.",
                              "Междустрочный интервал – 2,0.")
    monkeypatch.setattr(ce, "extract_text", lambda p: text_v2)

    class DeltaClient(FakeClient):
        """Отвечает только на изменённый фрагмент с новым значением."""

        def __init__(self):
            super().__init__([])
            self.seen_fragments = []

        def _chat(self, prompt, response_schema=None, num_predict=None, timeout_sec=None, temperature=None):
            self.calls.append({"num_predict": num_predict})
            assert "2,0" in prompt, "LLM получил неизменённый текст"
            assert "30 мм" not in prompt, "LLM получил неизменённый текст"
            return json.dumps({
                "rules": [{
                    "code": "line_spacing",
                    "message": "Межстрочный интервал не соответствует",
                    "quote": "Междустрочный интервал – 2,0.",
                    "params": {"ratio": 2.0},
                }],
                "recommendations": [],
            }, ensure_ascii=False)

    second = ce.ContractExtractor(
        client=DeltaClient(), cache_dir=str(tmp_path / "cache"),
        registry_db=registry_db, department_key="dep",
    )
    r2 = second.parse("методичка.pdf")

    assert r2["extraction"]["registry"]["action"] == "edition"
    delta = r2["extraction"]["delta"]
    assert delta["transferred_rules"] == 2
    assert delta["stale_rules"] == []
    assert delta["changed_paragraphs"] == 1
    rules = {rule["code"]: rule for rule in r2["ruleset"]["rules"]}
    assert set(rules) == {"margin", "font", "line_spacing"}
    assert rules["line_spacing"]["params"]["ratio"] == 2.0
    # Версия набора поднялась, идентификатор сохранился.
    assert r2["ruleset"]["ruleset_version"] != r1["ruleset"]["ruleset_version"]
    assert r2["ruleset"]["ruleset_id"] == r1["ruleset"]["ruleset_id"]
    validate_ruleset(r2["ruleset"])


def test_delta_marks_stale_rules(monkeypatch, tmp_path):
    registry_db = str(tmp_path / "registry.sqlite")
    monkeypatch.setattr(ce, "extract_text", lambda p: TEXT_V1)
    first = ce.ContractExtractor(
        client=EchoClient(), cache_dir=str(tmp_path / "cache"),
        registry_db=registry_db, department_key="dep",
    )
    first.parse("методичка.pdf")

    # Редакция 2: абзац про поля удалён вовсе.
    text_v2 = TEXT_V1.replace(
        "Размеры полей: левое — 30 мм, правое — 15 мм, верхнее и нижнее — 20 мм.\n\n",
        "",
    )
    monkeypatch.setattr(ce, "extract_text", lambda p: text_v2)

    class EmptyClient(FakeClient):
        def __init__(self):
            super().__init__([])

        def _chat(self, prompt, response_schema=None, num_predict=None, timeout_sec=None, temperature=None):
            self.calls.append({})
            return json.dumps({"rules": [], "recommendations": []}, ensure_ascii=False)

    second = ce.ContractExtractor(
        client=EmptyClient(), cache_dir=str(tmp_path / "cache"),
        registry_db=registry_db, department_key="dep",
    )
    r2 = second.parse("методичка.pdf")
    delta = r2["extraction"]["delta"]
    assert delta["transferred_rules"] == 1  # font
    assert len(delta["stale_rules"]) == 1  # margin
    stale_items = [
        item for item in r2["extraction"]["review_items"]
        if item["kind"] == "stale_rule_from_previous_edition"
    ]
    assert len(stale_items) == 1
    assert stale_items[0]["candidate"]["code"] == "margin"


def test_pipeline_splits_unprocessable_chunk(monkeypatch, tmp_path):
    para = ("Требования к полям и шрифтам документа оформления ВКР. " * 300)
    text = f"# Большой раздел\n\n{para}\n\n{para}"
    monkeypatch.setattr(ce, "extract_text", lambda path: text)

    class SplitFailClient(FakeClient):
        def __init__(self):
            super().__init__([])

        def _chat(self, prompt, response_schema=None, num_predict=None, timeout_sec=None, temperature=None):
            self.calls.append({"num_predict": num_predict})
            if len(prompt) > 40000:
                raise RuntimeError(
                    "Ответ Ollama обрезан ограничением длины генерации (done_reason=length)"
                )
            return json.dumps({
                "rules": [{
                    "code": "margin",
                    "message": "Поля не соответствуют требованиям",
                    "quote": "Требования к полям и шрифтам документа оформления ВКР.",
                    "params": {"left_mm": 30},
                }],
                "recommendations": [],
            }, ensure_ascii=False)

    extractor = ce.ContractExtractor(
        client=SplitFailClient(), cache_dir=str(tmp_path), no_cache=True,
        max_chunk_tokens=9000,
    )
    result = extractor.parse("тест.pdf")
    assert result["extraction"]["status"] == "completed"
    assert result["extraction"]["chunk_splits"] == 1
    # Обе половины извлекли одно и то же правило — дедупликация оставила одно.
    assert result["extraction"]["rules_count"] == 1
    validate_ruleset(result["ruleset"])


# ----------------------------------------------------------------------------
# Оценка уверенности: несколько независимых прогонов (неделя 7)
# ----------------------------------------------------------------------------

def _spacing_candidate(ratio):
    return ce.ContractCandidate(
        code="line_spacing",
        message="Интервал не соответствует",
        quote="Междустрочный интервал – 1,5.",
        params={"ratio": ratio},
    )


def test_aggregate_counts_confidence_and_flags_low_agreement():
    runs = [
        [_spacing_candidate(1.5)],
        [_spacing_candidate(1.5)],
        [_spacing_candidate(2.0)],
    ]
    aggregated = ce.aggregate_run_candidates(runs, total_runs=3, threshold=0.6)
    by_ratio = {c.params["ratio"]: c for c in aggregated}
    assert by_ratio[1.5].run_confidence == round(2 / 3, 3)
    assert "low_agreement" not in (by_ratio[1.5].review_reason or "")
    assert by_ratio[2.0].run_confidence == round(1 / 3, 3)
    assert "low_agreement:1/3" in (by_ratio[2.0].review_reason or "")


def test_aggregate_unanimous_runs_get_full_confidence():
    runs = [[_spacing_candidate(1.5)]] * 3
    aggregated = ce.aggregate_run_candidates(runs, total_runs=3, threshold=0.6)
    assert len(aggregated) == 1
    assert aggregated[0].run_confidence == 1.0


def test_pipeline_multi_run_collects_confidence_stats(monkeypatch, tmp_path):
    monkeypatch.setattr(ce, "extract_text", lambda p: TEXT_V1)

    class AlternatingClient(FakeClient):
        """Прогоны расходятся: 2 из 3 дают ratio 1.5, один — 2.0."""

        def __init__(self):
            super().__init__([])
            self.temperatures = []

        def _chat(self, prompt, response_schema=None, num_predict=None,
                  timeout_sec=None, temperature=None):
            self.temperatures.append(temperature)
            ratio = 1.5 if len(self.calls) % 3 != 2 else 2.0
            self.calls.append({"temperature": temperature})
            return json.dumps({
                "rules": [{
                    "code": "line_spacing",
                    "message": "Интервал не соответствует",
                    "quote": "Междустрочный интервал – 1,5.",
                    "params": {"ratio": ratio},
                }],
                "recommendations": [],
            }, ensure_ascii=False)

    extractor = ce.ContractExtractor(
        client=AlternatingClient(), cache_dir=str(tmp_path), no_cache=True,
        confidence_runs=3,
    )
    result = extractor.parse("методичка.pdf")
    stats = result["extraction"]["candidate_stats"]["confidence"]
    assert stats["runs"] == 3
    assert stats["scored_candidates"] == 2  # ratio 1.5 (2/3) и ratio 2.0 (1/3)
    assert stats["below_threshold"] == 1
    assert extractor.client.temperatures[0] is None  # первый прогон — базовый
    assert extractor.client.temperatures[1] == 0.3  # дальше — повышенная
    validate_ruleset(result["ruleset"])
