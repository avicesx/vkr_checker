# -*- coding: utf-8 -*-
"""
Тесты смысловой LLM-проверки (semantic_check.py) без вызова Ollama.
"""
import json

import pytest
from pydantic import ValidationError

import semantic_check as sc


class FakeSemanticClient:
    def __init__(self, responses):
        self._responses = list(responses)
        self.prompts = []

    def _chat(self, prompt, response_schema=None, num_predict=None,
              timeout_sec=None, temperature=None):
        self.prompts.append(prompt)
        if not self._responses:
            raise RuntimeError("Ответы исчерпаны")
        response = self._responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def _recommendations():
    return [
        {"requirement": "Во введении должна быть сформулирована цель исследования",
         "quote": "Во введении указываются цель и задачи."},
        {"requirement": "Заключение должно содержать выводы по каждой задаче",
         "quote": "Заключение содержит выводы."},
    ]


def _violation(requirement="Во введении должна быть сформулирована цель исследования",
               found="Актуальность темы обусловлена ростом объемов данных."):
    return {
        "requirement": requirement,
        "location": "Введение",
        "found": found,
        "expected": "явная формулировка цели",
        "message": "Цель не выделена.",
        "severity": "warning",
    }


def test_semantic_violation_schema():
    violation = sc.SemanticViolation.model_validate(_violation())
    assert violation.severity == "warning"
    with pytest.raises(ValidationError):
        sc.SemanticViolation.model_validate({**_violation(), "confidence": 0.9})


def test_document_text_marks_pages_and_headings():
    doc = {
        "blocks": [
            {"block_type": "paragraph", "text_visible": "Титульный текст",
             "page_start_est": 1},
            {"block_type": "paragraph", "text_visible": "ВВЕДЕНИЕ",
             "page_start_est": 2, "heading_info": {"is_heading": True, "level": 1}},
            {"block_type": "paragraph", "text_visible": "Цель работы — ...",
             "page_start_est": 2},
            {"block_type": "table", "text_visible": "пропущена"},
        ]
    }
    text = sc.document_text(doc)
    assert "[стр. 1]" in text and "[стр. 2]" in text
    assert "### ВВЕДЕНИЕ" in text
    assert "пропущена" not in text


def test_check_text_collects_and_dedups_violations():
    response = json.dumps({"violations": [_violation()]}, ensure_ascii=False)
    # два чанка, во втором то же нарушение — дедуп оставит одно
    client = FakeSemanticClient([response, response])
    checker = sc.SemanticChecker(_recommendations(), client=client, chunk_chars=300)
    long_text = "Абзац один. " * 40
    violations = checker.check_text(long_text)
    assert len(violations) == 1
    assert checker.llm_calls == 2
    assert "цель исследования" in client.prompts[0]


def test_empty_chunk_violations_accepted():
    empty = json.dumps({"violations": []}, ensure_ascii=False)
    client = FakeSemanticClient([empty])
    checker = sc.SemanticChecker(_recommendations(), client=client)
    assert checker.check_text("Короткий текст.") == []


def test_garbage_response_raises():
    client = FakeSemanticClient(["вообще не json"])
    checker = sc.SemanticChecker(_recommendations(), client=client)
    with pytest.raises(ValueError, match="JSON"):
        checker.check_text("Короткий текст.")


def test_load_recommendations_from_extraction_wrapper(tmp_path):
    wrapper = {
        "ruleset": {"ruleset_id": "t", "ruleset_version": "1", "rules": []},
        "extraction": {"review_items": [
            {"kind": "llm_recommendation_candidate",
             "candidate": {"requirement": "Цель", "quote": "цель"}},
            {"kind": "rule_candidate", "candidate": {"code": "margin"}},
        ]},
    }
    path = tmp_path / "ext.json"
    path.write_text(json.dumps(wrapper, ensure_ascii=False), encoding="utf-8")
    recommendations = sc._load_recommendations(path)
    assert len(recommendations) == 1
    assert recommendations[0]["requirement"] == "Цель"


def test_load_recommendations_empty_raises(tmp_path):
    path = tmp_path / "ext.json"
    path.write_text(json.dumps({"extraction": {"review_items": []}}, ensure_ascii=False),
                    encoding="utf-8")
    with pytest.raises(ValueError, match="нечего проверять"):
        sc._load_recommendations(path)


def test_length_error_retries_with_concise_prompt():
    length_error = RuntimeError(
        "Ответ Ollama обрезан ограничением длины генерации (done_reason=length)"
    )
    ok = json.dumps({"violations": [_violation()]}, ensure_ascii=False)
    client = FakeSemanticClient([length_error, ok])
    checker = sc.SemanticChecker(_recommendations(), client=client)
    violations = checker.check_text("Текст достаточной длины для одного чанка.")
    assert len(violations) == 1
    assert checker.llm_calls == 2
    assert "не более 10" in client.prompts[1]


def test_non_length_error_propagates():
    client = FakeSemanticClient([RuntimeError("Ollama недоступна")])
    checker = sc.SemanticChecker(_recommendations(), client=client)
    with pytest.raises(RuntimeError, match="недоступна"):
        checker.check_text("Текст.")


def test_timeout_error_retries_with_longer_timeout():
    timeout_error = TimeoutError("Ответ Ollama не получен за 600 секунд")
    ok = json.dumps({"violations": [_violation()]}, ensure_ascii=False)

    class TimeoutClient(FakeSemanticClient):
        def __init__(self, responses):
            super().__init__(responses)
            self.timeouts = []

        def _chat(self, prompt, response_schema=None, num_predict=None,
                  timeout_sec=None, temperature=None):
            self.timeouts.append(timeout_sec)
            return super()._chat(prompt, response_schema, num_predict,
                                 timeout_sec, temperature)

    client = TimeoutClient([timeout_error, ok])
    checker = sc.SemanticChecker(_recommendations(), client=client,
                                 request_timeout_sec=600)
    violations = checker.check_text("Текст для одного чанка.")
    assert len(violations) == 1
    assert client.timeouts[0] is None or client.timeouts[0] == 600
    assert client.timeouts[1] == 900  # 600 * 1.5


def test_requirement_numbers_resolved_to_text():
    response = json.dumps(
        {"violations": [{**_violation(), "requirement": "2"}]}, ensure_ascii=False
    )
    client = FakeSemanticClient([response])
    checker = sc.SemanticChecker(_recommendations(), client=client)
    violations = checker.check_text("Текст для одного чанка.")
    assert violations[0].requirement == (
        "Заключение должно содержать выводы по каждой задаче"
    )


# ----------------------------------------------------------------------------
# Триаж рекомендаций: мусор отбрасывается, сомнительное — на ручную фильтрацию
# ----------------------------------------------------------------------------

def test_triage_drops_methodichka_self_description():
    recs = [
        {"requirement": "Поля страницы должны быть 30 мм", "quote": "левое — 30 мм"},
        {"requirement": "ЭОР не предназначен для сплошного чтения",
         "quote": "Особенностью издания является интерактивность заголовков"},
        {"requirement": "Методические рекомендации адресованы всем студентам вуза",
         "quote": "адресованы студентам"},
    ]
    accepted, manual, junk = sc.triage_recommendations(recs)
    assert len(accepted) == 1 and accepted[0]["requirement"].startswith("Поля")
    assert len(junk) == 2 and not manual


def test_triage_drops_placeholders_and_toc():
    recs = [
        {"requirement": "Текст, текст, текст…", "quote": "Текст, текст, текст…"},
        {"requirement": "ЗАКЛЮЧЕНИЕ .................. 40", "quote": "ЗАКЛЮЧЕНИЕ ... 40"},
        {"requirement": "В тексте отчета на все приложения должны быть даны ссылки",
         "quote": "На все приложения должны быть даны ссылки"},
    ]
    accepted, manual, junk = sc.triage_recommendations(recs)
    assert len(junk) == 2 and len(accepted) == 1 and not manual


def test_triage_sends_permissions_to_manual():
    recs = [
        {"requirement": "Допускается использование знака звездочки (*)", "quote": "звездочка"},
        {"requirement": "Наименование таблицы следует помещать над таблицей слева",
         "quote": "над таблицей слева"},
    ]
    accepted, manual, junk = sc.triage_recommendations(recs)
    assert len(manual) == 1 and len(accepted) == 1 and not junk


def test_placeholder_quote_rejected_by_candidate_models():
    from contract_extractor import ContractCandidate, RecommendationCandidate
    import pydantic
    with pytest.raises(pydantic.ValidationError):
        ContractCandidate.model_validate({
            "code": "margin", "message": "m",
            "quote": "Текст, текст, текст…", "params": {},
        })
    with pytest.raises(pydantic.ValidationError):
        RecommendationCandidate.model_validate({
            "requirement": "требование", "quote": "Текст, текст, текст…",
        })


def test_requirements_batched_to_fit_context():
    recs = [
        {"requirement": f"Требование номер {i}", "quote": f"цитата {i}"}
        for i in range(1, 6)
    ]
    empty = json.dumps({"violations": []}, ensure_ascii=False)
    client = FakeSemanticClient([empty] * 10)
    checker = sc.SemanticChecker(recs, client=client, chunk_chars=10_000,
                                 req_batch=2)
    # текст из одного чанка, 5 рекомендаций, батч 2 -> 3 вызова
    checker.check_text("Один абзац достаточной длины для одного чанка текста.")
    assert checker.llm_calls == 3
    first_prompt = client.prompts[0]
    assert "1. Требование номер 1" in first_prompt
    assert "3. Требование номер 3" not in first_prompt
