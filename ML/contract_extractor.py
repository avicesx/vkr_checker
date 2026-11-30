from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Tuple

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

import contract_registry as reg
from contract_models import PARAMS_MODELS, RULE_MODELS, validate_ruleset
from guideline_registry import GuidelineVersionRegistry
from methodic_hashing import compute_content_hash
from methodic_parser import (
    Chunk,
    OllamaClient,
    _candidate_id,
    _is_latin_dominant,
    _is_self_check_question,
    _is_toc_or_page_marker,
    _page_for_quote,
    _page_number_in,
    _quote_matches_text,
    _registry_metadata,
    _split_into_bounded_spans,
    _text_without_page_markers,
    chunk_by_headings,
    extract_text,
    save_to_cache,
)

RESULT_SCHEMA_VERSION = "contract-2.2.0/1"

# МОДЕЛИ ОТВЕТА LLM

class ContractCandidate(BaseModel):
    """Кандидат в правило контрактного формата из ответа LLM."""

    model_config = ConfigDict(extra="forbid")

    code: str = Field(
        ...,
        description="Код вида проверки из реестра контракта",
        json_schema_extra={"enum": sorted(reg.CODES.keys())},
    )
    message: str = Field(..., description="Формулировка нарушения для отчёта (русский)")
    quote: str = Field(..., description="Дословная цитата из методички")
    params: Dict[str, Any] = Field(default_factory=dict)
    strictness: Optional[Literal["error", "warning", "info"]] = None
    scope: Optional[str] = Field(
        None,
        json_schema_extra={"enum": sorted(reg.SCOPES.keys())},
    )

    # Поля пост-обработки (заполняются парсером, не моделью)
    needs_human_review: bool = False
    review_reason: Optional[str] = None
    quote_location: Optional[str] = None
    source_chunk: Optional[int] = None
    source_title: Optional[str] = None
    source_section: Optional[str] = None
    run_confidence: Optional[float] = Field(
        None, ge=0.0, le=1.0,
        description="Доля прогонов LLM, давших это правило (оценка уверенности)",
    )

    @field_validator("code")
    @classmethod
    def code_must_be_known(cls, v: str) -> str:
        if v not in reg.CODES:
            raise ValueError(f"Неизвестный код: '{v}'")
        return v

    @field_validator("scope")
    @classmethod
    def scope_must_be_known(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and v not in reg.SCOPES:
            raise ValueError(f"Неизвестная область: '{v}'")
        return v

    @field_validator("message")
    @classmethod
    def message_must_not_be_empty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("message не может быть пустым")
        return v.strip()

    @field_validator("quote")
    @classmethod
    def quote_must_not_be_empty(cls, v: str) -> str:
        normalized = v.strip().lower()
        if not normalized:
            raise ValueError("Цитата из методички не может быть пустой")
        if normalized.startswith(("не указано", "нет данных", "not specified")):
            raise ValueError("Цитата является placeholder")
        if re.fullmatch(r"(текст[,.\s…]+)+", normalized):
            raise ValueError("Цитата — заглушка примера, а не требование")
        return v.strip()


class RecommendationCandidate(BaseModel):
    """Требование без подходящего кода (§7 контракта): не правило, а рекомендация."""

    model_config = ConfigDict(extra="forbid")

    requirement: str = Field(..., description="Суть требования (русский)")
    quote: str = Field(..., description="Дословная цитата из методички")
    suggested_code: Optional[str] = Field(
        None, description="Предложение нового кода в свободном виде"
    )

    @field_validator("quote")
    @classmethod
    def quote_must_not_be_empty(cls, v: str) -> str:
        normalized = v.strip().lower()
        if not normalized:
            raise ValueError("Цитата не может быть пустой")
        if re.fullmatch(r"(текст[,.\s…]+)+", normalized):
            raise ValueError("Цитата — заглушка примера, а не требование")
        return v.strip()


class ContractLLMResponse(BaseModel):
    """Обёртка ответа LLM: кандидаты в правила и требования без кода."""

    model_config = ConfigDict(extra="forbid")

    rules: List[ContractCandidate] = Field(default_factory=list)
    recommendations: List[RecommendationCandidate] = Field(default_factory=list)

# ПРОМТ

_TYPE_NAMES = {
    "bool": "boolean",
    "int": "integer",
    "float": "number",
    "str": "string",
    "dict_str_int": "object (строка -> целое)",
}


def _describe_type(spec: Dict[str, Any]) -> str:
    kind = spec["kind"]
    if kind == "literal":
        base = "|".join(spec["values"])
    elif kind == "list":
        item = spec["item"]
        if item["kind"] == "literal":
            base = "(" + "|".join(item["values"]) + ")[]"
        elif item["kind"] == "model":
            base = f"{item['name']}[]"
        else:
            base = "string[]"
    elif kind == "model":
        base = spec["name"]
    else:
        base = _TYPE_NAMES[kind]
    return base + ("|null" if spec.get("optional") else "")


def _describe_params(params: Dict[str, Dict[str, Any]]) -> str:
    parts = []
    for key, spec in params.items():
        marker = "!" if spec["required"] else ""
        parts.append(f"{key}{marker} ({_describe_type(spec['type'])})")
    return "; ".join(parts) if parts else "нет"


def build_codes_section() -> str:
    """Компактный реестр кодов с параметрами для промта (! — обязательный ключ)."""
    lines = [
        "ДОПУСТИМЫЕ КОДЫ ПРАВИЛ (code) — используй ТОЛЬКО их. "
        "Для каждого кода указаны область по умолчанию и параметры params "
        "(! — обязательный ключ; остальные опускай, если значение не следует из цитаты):"
    ]
    for code, info in reg.CODES.items():
        scopes = info["allowed_scopes"]
        scope_note = info["default_scope"]
        if len(scopes) > 1:
            scope_note += f" (допустимые: {', '.join(scopes)})"
        lines.append(
            f"- {code} — {info['title']}. Область: {scope_note}. "
            f"params: {_describe_params(reg.PARAMS[code])}"
        )
    lines.append("")
    lines.append("Вложенные объекты параметров:")
    for name, fields in reg.NESTED_MODELS.items():
        lines.append(f"- {name}: {_describe_params(fields)}")
    return "\n".join(lines)


CONTRACT_EXTRACTION_PROMPT = """Ты — эксперт по нормоконтролю выпускных квалификационных работ (ВКР).
Извлеки из фрагмента методички формальные требования и представь их кандидатами
в правила нормоконтроля по контракту версии 2.2.0.

{codes_section}

ПРАВИЛА РАБОТЫ

1. Извлекай только явные, проверяемые требования к оформлению или структуре
   сдаваемой ВКР. Определи смысл высказывания перед извлечением:
   - обязательство («должен», «необходимо», «следует») и запрет
     («не допускается») — извлекай;
   - рекомендация («рекомендуется», «желательно») — НЕ превращай в правило;
   - разрешение («допускается») — не выдавай за обязанность;
   - описание, пример, вопрос для самопроверки — не извлекай.
1.1. Перед ответом пройди по чек-листу объектов и проверь, нет ли во
   фрагменте требований к каждому: шрифт и абзацы основного текста, поля
   и формат страницы, нумерация страниц, заголовки и их нумерация,
   содержание (оглавление), рисунки и подписи, таблицы и подписи, формулы,
   перечисления, библиографические ссылки и список литературы, приложения,
   титульный лист, реферат, объём работы. Не пропускай раздел целиком:
   если во фрагменте есть раздел про таблицы — извлекай требования о таблицах.
2. Не извлекай как правила (§8 контракта): смысловые требования (актуальность,
   цель, стиль изложения), оригинальность, требования к бумажной версии
   (переплёт, экземпляры, подписи), условные конструкции, альтернативы без
   выбора («12 или 14 пт»), содержание разделов по существу.
3. Выбери код из списка выше по объекту и действию в цитате. Если подходящего
   кода нет — НЕ выдумывай код и не натягивай чужой: добавь требование в
   recommendations с дословной цитатой и, при желании, предложением кода.
3.1. В recommendations идут ТОЛЬКО реальные требования к работе студента.
   Туда НЕ идут и никуда не включаются:
   - описания самой методички и её устройства («ЭОР адресован студентам...»,
     «в первой главе рассказывается обо всех элементах отчета»,
     «особенностью издания является интерактивность заголовков»);
   - советы о работе с методичкой («рекомендуем воспользоваться
     оглавлением», «рекомендуется начать с самого важного»);
   - строки оглавления, заголовки разделов и глав без требования;
   - тексты примеров, заглушки («Текст, текст, текст…») и шаблоны;
   - фрагменты чужих документов, цитируемые внутри методички.
   Пример: фрагмент «ЭОР не предназначен для сплошного чтения. Особенностью
   издания является интерактивность заголовков» ->
   {{"rules": [], "recommendations": []}}.
Контекст: {section_context}
Страница: {page_number}
Методичка: {methodic_title}

Фрагмент методички:
\"\"\"
{chunk_text}
\"\"\"

Верни только JSON-объект: {{"rules": [...], "recommendations": [...]}}.
Если требований нет — верни {{"rules": [], "recommendations": []}}."""


COMPACT_EXTRACTION_PROMPT = """Ты — экстрактор требований нормоконтроля ВКР по контракту 2.2.0.
Из фрагмента методички извлекай проверяемые требования к работе студента.
Код выбирай из каталога: {codes_list}.
Заполняй params только ключами выбранного кода, значения — только из цитаты.
Цитата дословная. Описания методички, советы, оглавление и заглушки не
извлекай. Требование без кода — в recommendations.

Контекст: {section_context}
Методичка: {methodic_title}

Фрагмент методички:
\"\"\"
{chunk_text}
\"\"\"

Ответ: JSON-объект {{"rules": [...], "recommendations": [...]}}.
Если требований нет — верни {{"rules": [], "recommendations": []}}."""


_COMPACT_CODES_LIST = ", ".join(sorted(reg.CODES.keys()))


def build_extraction_prompt(
    chunk: Chunk, methodic_title: str, compact: bool = False
) -> str:
    """Полный промт с реестром params или компактный (для дообученной модели)."""
    if compact:
        return COMPACT_EXTRACTION_PROMPT.format(
            codes_list=_COMPACT_CODES_LIST,
            section_context=chunk.section_context or "Неизвестный раздел",
            methodic_title=methodic_title,
            chunk_text=chunk.text,
        )
    return CONTRACT_EXTRACTION_PROMPT.format(
        codes_section=build_codes_section(),
        section_context=chunk.section_context or "Неизвестный раздел",
        page_number=chunk.page_number or "Неизвестно",
        methodic_title=methodic_title,
        chunk_text=chunk.text,
    )

# КЭШ

def compute_contract_cache_key(
    content_hash: str,
    model: str,
    max_chunk_chars: int = 10000,
    max_retries: int = 1,
    compact_prompt: bool = False,
    confidence_runs: int = 1,
    confidence_threshold: float = 0.6,
    confidence_temperature: float = 0.3,
) -> str:
    """Ключ кэша контрактного извлечения: текст + модель + промт + версия формата."""
    prompt_spec = {
        "prompt": CONTRACT_EXTRACTION_PROMPT,
        "codes_section": build_codes_section(),
        "schema": ContractLLMResponse.model_json_schema(),
        "result_schema_version": RESULT_SCHEMA_VERSION,
        "max_chunk_chars": max_chunk_chars,
        "max_retries": max_retries,
        "confidence": {
            "runs": confidence_runs,
            "threshold": confidence_threshold,
            "temperature": confidence_temperature,
        },
        "compact_prompt": compact_prompt,
    }
    fingerprint = hashlib.sha256(
        json.dumps(prompt_spec, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    cache_spec = {
        "content_hash": content_hash,
        "model": model,
        "prompt_fingerprint": fingerprint,
    }
    return hashlib.sha256(
        json.dumps(cache_spec, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()


def load_cached_extraction(cache_dir: Path, cache_key: str) -> Optional[Dict]:
    """Загружает завершённое контрактное извлечение из кэша."""
    cache_file = cache_dir / f"{cache_key}.json"
    if not cache_file.exists():
        return None
    with open(cache_file, "r", encoding="utf-8") as f:
        cached = json.load(f)
    if not isinstance(cached.get("ruleset"), dict):
        return None
    try:
        validate_ruleset(cached["ruleset"])
    except ValidationError:
        return None
    extraction = cached.get("extraction")
    if not isinstance(extraction, dict) or extraction.get("status") != "completed":
        return None
    return cached


def _candidate_key(candidate: ContractCandidate) -> Tuple[str, str, str]:
    """Ключ кандидата для сравнения прогонов: код + параметры + цитата."""
    return (
        candidate.code,
        json.dumps(candidate.params, ensure_ascii=False, sort_keys=True),
        re.sub(r"\s+", " ", candidate.quote).strip().casefold(),
    )


def aggregate_run_candidates(
    run_candidates: List[List[ContractCandidate]],
    total_runs: int,
    threshold: float,
) -> List[ContractCandidate]:
    """
    Агрегация независимых прогонов LLM (оценка уверенности, неделя 7):
    кандидаты группируются по (код, params, цитата); уверенность группы —
    доля прогонов, её давших. Группы ниже порога помечаются
    «low_agreement» и обязательно попадают к человеку.
    """
    groups: Dict[Tuple[str, str, str], List[ContractCandidate]] = {}
    for candidates in run_candidates:
        for candidate in candidates:
            groups.setdefault(_candidate_key(candidate), []).append(candidate)

    aggregated: List[ContractCandidate] = []
    for group in groups.values():
        representative = group[0]
        confidence = len(group) / total_runs
        representative.run_confidence = round(confidence, 3)
        if confidence < threshold:
            _mark_for_review(
                representative,
                f"low_agreement:{len(group)}/{total_runs}",
            )
        aggregated.append(representative)
    return aggregated

# FALLBACK-РАЗБИЕНИЕ ЧАНКОВ

def split_chunk_fallback(chunk: Chunk) -> Optional[List[Chunk]]:
    """
    Дробит чанк пополам по границе абзацев, если он не обработался.
    Возвращает None, если дробить нечего (слишком короткий или односкладный).
    """
    text = chunk.text
    if len(text) < 2000:
        return None
    spans = _split_into_bounded_spans(text, max(1000, len(text) // 2))
    if len(spans) < 2:
        return None
    parts = []
    for part_index, (start, end) in enumerate(spans, 1):
        raw_part = text[start:end]
        leading = len(raw_part) - len(raw_part.lstrip())
        trailing = len(raw_part) - len(raw_part.rstrip())
        part_text = raw_part.strip()
        parts.append(Chunk(
            chunk_id=chunk.chunk_id,
            title=f"{chunk.title} (часть {part_index})",
            text=part_text,
            start_char=chunk.start_char + start + leading,
            end_char=chunk.start_char + end - trailing,
            level=chunk.level,
            section_context=chunk.section_context,
            page_number=_page_number_in(raw_part) or chunk.page_number,
        ))
    return parts

# ПОСТ-ОБРАБОТКА КАНДИДАТОВ

def _mark_for_review(candidate: ContractCandidate, reason: str) -> None:
    candidate.needs_human_review = True
    reasons = [item for item in (candidate.review_reason or "").split(";") if item]
    if reason not in reasons:
        reasons.append(reason)
    candidate.review_reason = ";".join(reasons)


def resolve_scope(candidate: ContractCandidate) -> Tuple[Optional[str], Optional[str]]:
    """Область правила: от модели или по умолчанию кода. Возвращает (scope, ошибка)."""
    scope = candidate.scope or reg.CODES[candidate.code]["default_scope"]
    if scope not in reg.CODES[candidate.code]["allowed_scopes"]:
        allowed = ", ".join(reg.CODES[candidate.code]["allowed_scopes"])
        return None, f"scope '{scope}' не применим к коду '{candidate.code}' ({allowed})"
    return scope, None


def build_contract_rule(candidate: ContractCandidate) -> Dict[str, Any]:
    """Собирает контрактное правило из кандидата и валидирует его целиком."""
    scope, scope_error = resolve_scope(candidate)
    if scope_error:
        raise ValueError(scope_error)
    rule = {
        "rule_id": _candidate_id(candidate.code, candidate.quote),
        "code": candidate.code,
        "message": candidate.message,
        "quote": candidate.quote,
        "params": candidate.params,
        "target": {"scope": scope},
    }
    if candidate.strictness:
        rule["strictness"] = candidate.strictness
    # Валидация гарантирует соответствие контракту; в набор уходит компактный
    # вариант без развёрнутых умолчаний — их применит движок при загрузке.
    RULE_MODELS[candidate.code].model_validate(rule)
    return rule


def deduplicate_candidates(
    candidates: List[ContractCandidate],
) -> List[ContractCandidate]:
    """Убирает точные дубли (код + область + параметры + цитата)."""
    seen: Dict[Tuple[str, str, str, str], ContractCandidate] = {}
    for candidate in candidates:
        key = (
            candidate.code,
            candidate.scope or "",
            json.dumps(candidate.params, ensure_ascii=False, sort_keys=True),
            re.sub(r"\s+", " ", candidate.quote).strip().casefold(),
        )
        if key not in seen:
            seen[key] = candidate
    return list(seen.values())

# LLM-КЛИЕНТ

class ContractOllamaClient(OllamaClient):
    """Ollama-клиент контрактного извлечения с Pydantic-валидацией ответа."""

    def extract_candidates(
        self,
        chunk: Chunk,
        methodic_title: str,
        max_retries: int = 1,
        temperature: Optional[float] = None,
        compact: bool = False,
    ) -> Tuple[List[ContractCandidate], List[Dict[str, Any]], int, str]:
        """
        Извлекает кандидатов из одного чанка.
        Возвращает (кандидаты, кандидаты на модерацию, число retry, ошибка).
        temperature переопределяет базовую для независимых прогонов.
        """
        prompt = build_extraction_prompt(chunk, methodic_title, compact=compact)
        response_schema = ContractLLMResponse.model_json_schema()
        last_error = ""
        retries_used = 0
        review_candidates: List[Dict[str, Any]] = []
        # Адаптивные лимиты: эскалируются при retry, чтобы патологические
        # чанки (длинные выдачи, медленная генерация) проходили без ручной
        # подкрутки флагов.
        current_num_predict = self.num_predict
        current_timeout = self.request_timeout_sec

        for attempt in range(max_retries):
            try:
                raw = self._chat(
                    prompt,
                    response_schema=response_schema,
                    num_predict=current_num_predict,
                    timeout_sec=current_timeout,
                    temperature=temperature,
                ).strip()
                start = raw.find("{")
                end = raw.rfind("}")
                if start == -1 or end == -1:
                    raise ValueError(
                        "JSON-объект не найден в ответе: "
                        + raw[:300].replace("\n", " ")
                    )
                data = json.loads(raw[start:end + 1])
                if not isinstance(data, dict):
                    raise ValueError("Ответ Ollama должен быть JSON-объектом")

                validated: List[ContractCandidate] = []
                for index, item in enumerate(data.get("rules") or []):
                    candidate, rejection = self._validate_candidate(item, chunk)
                    if candidate is not None:
                        validated.append(candidate)
                    if rejection is not None:
                        review_candidates.append(rejection)

                for item in data.get("recommendations") or []:
                    try:
                        recommendation = RecommendationCandidate.model_validate(item)
                    except ValidationError as exc:
                        review_candidates.append({
                            "kind": "schema_invalid_recommendation",
                            "needs_human_review": True,
                            "review_reason": "schema_validation_failed",
                            "candidate": item,
                            "validation_error": str(exc)[:500],
                        })
                        continue
                    if not _quote_matches_text(recommendation.quote, chunk.text):
                        review_candidates.append({
                            "kind": "quote_unverified_candidate",
                            "needs_human_review": True,
                            "review_reason": "quote_not_found",
                            "candidate": recommendation.model_dump(mode="json"),
                        })
                        continue
                    review_candidates.append({
                        "kind": "llm_recommendation_candidate",
                        "needs_human_review": True,
                        "review_reason": "no_matching_code",
                        "verification_method": "llm_recommendation",
                        "candidate": recommendation.model_dump(mode="json"),
                    })

                return validated, review_candidates, retries_used, ""

            except (ValidationError, ValueError, RuntimeError, TimeoutError) as exc:
                raw_preview = (raw if "raw" in locals() else "")[:300].replace("\n", " ")
                last_error = f"{str(exc)[:200]} | raw: {raw_preview}"
                retries_used += 1
                error_text = str(exc)
                if "length" in error_text or "обрезан" in error_text:
                    current_num_predict = min(current_num_predict * 2, 16000)
                elif isinstance(exc, TimeoutError) or "не получен за" in error_text:
                    current_timeout = min(int(current_timeout * 1.5), 600)
                if attempt < max_retries - 1:
                    prompt = self._build_retry_prompt(prompt, last_error)

        return [], review_candidates, retries_used, last_error

    def _validate_candidate(
        self,
        item: Any,
        chunk: Chunk,
    ) -> Tuple[Optional[ContractCandidate], Optional[Dict[str, Any]]]:
        """Проверяет одного кандидата. Возвращает (кандидат, отказ для модерации)."""
        if not isinstance(item, dict):
            return None, {
                "kind": "schema_invalid_rule",
                "needs_human_review": True,
                "review_reason": "schema_validation_failed",
                "candidate": item,
                "validation_error": "Ожидался JSON-объект правила",
            }
        try:
            candidate = ContractCandidate.model_validate(item)
        except ValidationError as exc:
            return None, {
                "kind": "schema_invalid_rule",
                "needs_human_review": True,
                "review_reason": "schema_validation_failed",
                "candidate": item,
                "validation_error": str(exc)[:500],
            }
        candidate.run_confidence = None  # уверенность считает агрегатор прогонов

        candidate.needs_human_review = True
        _mark_for_review(candidate, "candidate_requires_manual_confirmation")

        if not _quote_matches_text(candidate.quote, chunk.text):
            _mark_for_review(candidate, "quote_not_found")
            return None, {
                "kind": "quote_unverified_candidate",
                "needs_human_review": True,
                "review_reason": "quote_not_found",
                "candidate": candidate.model_dump(mode="json"),
            }
        if re.search(r"\.{2,}|…", candidate.quote):
            # Цитата подтверждена по фрагментам, но сокращена моделью —
            # дословность полного текста цитаты должен проверить человек.
            _mark_for_review(candidate, "quote_abbreviated_with_ellipsis")
        if _is_toc_or_page_marker(candidate.quote):
            _mark_for_review(candidate, "toc_or_page_marker")
            return None, {
                "kind": "toc_or_page_marker_candidate",
                "needs_human_review": True,
                "review_reason": "toc_or_page_marker",
                "candidate": candidate.model_dump(mode="json"),
            }
        if _is_self_check_question(candidate.quote):
            _mark_for_review(candidate, "self_check_question")
            return None, {
                "kind": "non_requirement_candidate",
                "needs_human_review": True,
                "review_reason": "self_check_question",
                "candidate": candidate.model_dump(mode="json"),
            }

        scope, scope_error = resolve_scope(candidate)
        if scope_error:
            _mark_for_review(candidate, "scope_not_allowed_for_code")
            return None, {
                "kind": "scope_rejected_candidate",
                "needs_human_review": True,
                "review_reason": scope_error,
                "candidate": candidate.model_dump(mode="json"),
            }
        candidate.scope = scope

        try:
            validated_params = PARAMS_MODELS[candidate.code].model_validate(
                candidate.params
            )
        except ValidationError as exc:
            _mark_for_review(candidate, "params_validation_failed")
            return None, {
                "kind": "params_invalid_candidate",
                "needs_human_review": True,
                "review_reason": "params_validation_failed",
                "candidate": candidate.model_dump(mode="json"),
                "validation_error": str(exc)[:500],
            }
        # В набор уходят только явно заданные ключи; умолчания подставит движок.
        candidate.params = validated_params.model_dump(
            mode="json", exclude_unset=True
        )
        if not candidate.params:
            # Правило без единственного явного параметра проверяет только
            # умолчания кода — модератору стоит посмотреть на него в первую очередь.
            _mark_for_review(candidate, "params_empty_only_defaults")

        quote_page = _page_for_quote(candidate.quote, chunk.text, chunk.page_number)
        if quote_page is not None:
            candidate.quote_location = f"Страница {quote_page}"
        if _is_latin_dominant(candidate.message):
            _mark_for_review(candidate, "message_not_russian")

        try:
            build_contract_rule(candidate)
        except (ValidationError, ValueError) as exc:
            _mark_for_review(candidate, "rule_assembly_failed")
            return None, {
                "kind": "rule_assembly_failed_candidate",
                "needs_human_review": True,
                "review_reason": "rule_assembly_failed",
                "candidate": candidate.model_dump(mode="json"),
                "validation_error": str(exc)[:500],
            }
        return candidate, None

    def _build_retry_prompt(self, original_prompt: str, error: str) -> str:
        length_hint = ""
        if "length" in error or "обрезан" in error:
            length_hint = (
                "\nПредыдущий ответ не поместился в лимит генерации: верни не более "
                "8 самых важных правил, с короткими цитатами, без пояснений."
            )
        return f"""{original_prompt}

# ОШИБКА В ПРЕДЫДУЩЕМ ОТВЕТЕ
Не удалось разобрать предыдущий ответ: {error}
Сгенерируй ответ заново, кратко и строго по JSON-схеме. Используй только коды
и ключи params из списка. Закончи JSON полностью; никакого текста до или после.{length_hint}"""

# ПАЙПЛАЙН

class ContractExtractor:
    """Пайплайн: методичка -> обёртка {ruleset (контракт 2.2.0), extraction}."""

    def __init__(
        self,
        model: str = "qwen2.5:7b",
        max_chunk_tokens: int = 2500,
        cache_dir: str = ".methodic_cache",
        dry_run: bool = False,
        max_retries: int = 1,
        request_timeout_sec: int = 180,
        num_ctx: int = 16384,
        num_predict: int = 4000,
        max_chunks: Optional[int] = None,
        delta_extraction: bool = True,
        confidence_runs: int = 1,
        confidence_threshold: float = 0.6,
        confidence_temperature: float = 0.3,
        compact_prompt: bool = False,
        no_cache: bool = False,
        registry_db: Optional[str] = None,
        department_key: Optional[str] = None,
        client: Optional[Any] = None,
    ):
        if registry_db and not department_key:
            raise ValueError("--department-key обязателен при использовании реестра")
        self.model = model
        self.max_chunk_chars = max_chunk_tokens * 4
        self.max_chunks = max_chunks
        self.delta_extraction = delta_extraction
        self.confidence_runs = max(1, confidence_runs)
        self.confidence_threshold = confidence_threshold
        self.confidence_temperature = confidence_temperature
        self.compact_prompt = compact_prompt
        self.cache_dir = Path(cache_dir)
        self.dry_run = dry_run
        self.max_retries = max_retries
        self.no_cache = no_cache
        self.registry = GuidelineVersionRegistry(registry_db) if registry_db else None
        self.department_key = department_key
        self.client = client
        if self.client is None and not dry_run:
            self.client = ContractOllamaClient(
                model,
                request_timeout_sec=request_timeout_sec,
                num_ctx=num_ctx,
                num_predict=num_predict,
            )
        self.chunk_splits = 0

    def _extract_with_fallback(
        self, chunk: Chunk, methodic_title: str, temperature: Optional[float] = None
    ) -> Tuple[List[ContractCandidate], List[Dict[str, Any]], int, str]:
        """
        Извлекает кандидатов из чанка; при полном отказе дробит чанк пополам
        и повторяет попытку на частях. Гарантирует прогресс на патологических
        чанках без ручной подкрутки лимитов.
        """
        candidates, review, retries, error = self.client.extract_candidates(
            chunk=chunk,
            methodic_title=methodic_title,
            max_retries=self.max_retries,
            temperature=temperature,
            compact=self.compact_prompt,
        )
        if not error:
            return candidates, review, retries, ""
        parts = split_chunk_fallback(chunk)
        if not parts:
            return candidates, review, retries, error
        print(f"      [INFO] Чанк не обработался ({error[:60]}...) — разбиваю на части")
        merged_candidates: List[ContractCandidate] = []
        merged_review: List[Dict[str, Any]] = []
        part_errors = []
        for part in parts:
            part_candidates, part_review, part_retries, part_error = (
                self.client.extract_candidates(
                    chunk=part,
                    methodic_title=methodic_title,
                    max_retries=self.max_retries,
                    temperature=temperature,
                )
            )
            retries += part_retries
            merged_candidates.extend(part_candidates)
            for item in part_review:
                item["source_title"] = part.title
                merged_review.append(item)
            if part_error:
                part_errors.append(f"{part.title}: {part_error[:150]}")
        if part_errors:
            return [], merged_review, retries, (
                f"{error[:150]} | fallback-части тоже не обработались: "
                + "; ".join(part_errors)[:300]
            )
        self.chunk_splits += 1
        return merged_candidates, merged_review, retries, ""

    def _extract_with_confidence(
        self, chunk: Chunk, methodic_title: str
    ) -> Tuple[Tuple[List[ContractCandidate], List[Dict[str, Any]], int, str], int]:
        """
        Один прогон или несколько независимых (оценка уверенности).
        Возвращает (результат извлечения, число сделанных прогонов).
        """
        if self.confidence_runs <= 1:
            result = self._extract_with_fallback(chunk, methodic_title)
            if result[3]:
                return result, 0  # неудачные прогоны не входят в знаменатель
            return result, 1

        run_candidates: List[List[ContractCandidate]] = []
        review_items: List[Dict[str, Any]] = []
        retries = 0
        errors: List[str] = []
        completed = 0
        for run_index in range(self.confidence_runs):
            temperature = (
                None if run_index == 0 else self.confidence_temperature
            )
            candidates, review, run_retries, error = self._extract_with_fallback(
                chunk, methodic_title, temperature=temperature
            )
            retries += run_retries
            review_items.extend(review)
            if error:
                errors.append(error)
            else:
                completed += 1
            # Неудачный прогон идёт в знаменатель как пустой результат:
            # нестабильный чанк должен занижать уверенность.
            run_candidates.append([] if error else candidates)

        if completed == 0:
            return ([], review_items, retries,
                    "; ".join(errors)[:300] or "все прогоны неудачны"), 0
        aggregated = aggregate_run_candidates(
            run_candidates, self.confidence_runs, self.confidence_threshold
        )
        return (aggregated, review_items, retries, ""), self.confidence_runs

    def _run_delta_extraction(
        self,
        previous: Dict[str, Any],
        new_text: str,
        decision,
        methodic_title: str,
        file_path: str,
        content_hash: str,
        cache_key: str,
        start_total: float,
    ) -> Optional[Dict[str, Any]]:
        """
        Дельта-извлечение новой редакции: перенос правил с подтверждёнными
        цитатами + LLM только по изменённым абзацам. Возвращает None, если
        дельта невозможна (тогда вызывающий код идёт полным прогоном).
        """
        previous_ruleset = previous["ruleset"]
        previous_rules = previous_ruleset.get("rules") or []

        transferred: List[Dict[str, Any]] = []
        stale: List[Dict[str, Any]] = []
        for rule in previous_rules:
            quote = rule.get("quote")
            if quote and _quote_matches_text(quote, new_text):
                transferred.append(rule)
            else:
                stale.append(rule)

        diff = self.registry.diff_with(decision.previous_guideline_id, new_text)

        new_candidates: List[ContractCandidate] = []
        review_items: List[Dict[str, Any]] = []
        llm_calls = 0
        llm_time = 0.0
        validation_retries = 0
        errors: List[str] = []

        if diff.needs_extraction:
            regions = [p for p in diff.regions_to_extract if p and p.strip()]
            changed_text = "\n\n".join(p.strip() for p in regions)
            spans = _split_into_bounded_spans(changed_text, self.max_chunk_chars)
            for span_index, (span_start, span_end) in enumerate(spans, 1):
                chunk = Chunk(
                    chunk_id=10000 + span_index,
                    title=f"Изменения редакции (фрагмент {span_index})",
                    text=changed_text[span_start:span_end].strip(),
                    start_char=span_start,
                    end_char=span_end,
                )
                start_chunk = time.time()
                candidates, chunk_review, retries, error = self._extract_with_fallback(
                    chunk, methodic_title
                )
                llm_calls += 1
                llm_time += time.time() - start_chunk
                validation_retries += retries
                if error:
                    errors.append(f"{chunk.title}: {error[:150]}")
                new_candidates.extend(candidates)
                review_items.extend(chunk_review)

        # Ключи перенесённых правил, чтобы не дублировать их новыми кандидатами.
        transferred_keys = {
            _rule_identity_key(rule) for rule in transferred
        }
        new_candidates = deduplicate_candidates(new_candidates)

        rules: List[Dict[str, Any]] = list(transferred)
        for candidate in new_candidates:
            try:
                rule = build_contract_rule(candidate)
            except (ValidationError, ValueError) as exc:
                review_items.append({
                    "kind": "rule_assembly_failed_candidate",
                    "needs_human_review": True,
                    "review_reason": "rule_assembly_failed",
                    "candidate": candidate.model_dump(mode="json"),
                    "validation_error": str(exc)[:500],
                })
                continue
            if _rule_identity_key(rule) in transferred_keys:
                continue
            rules.append(rule)

        for rule in stale:
            review_items.append({
                "kind": "stale_rule_from_previous_edition",
                "needs_human_review": True,
                "review_reason": "quote_not_found_in_new_edition",
                "candidate": rule,
            })

        ruleset = None
        if rules:
            ruleset = {
                "ruleset_id": previous_ruleset.get("ruleset_id") or _slugify(methodic_title),
                "ruleset_version": _bump_version(previous_ruleset.get("ruleset_version")),
                "description": (
                    f"Дельта-извлечение редакции методички «{methodic_title}» "
                    f"(основание: {previous_ruleset.get('ruleset_id')} "
                    f"{previous_ruleset.get('ruleset_version')}); требует "
                    "подтверждения нормоконтролёром"
                ),
                "rules": rules,
            }
            _ensure_unique_rule_ids(rules)
            validate_ruleset(ruleset)

        stats = _candidate_stats(new_candidates, review_items)
        result = {
            "ruleset": ruleset,
            "extraction": {
                "source_file": file_path,
                "content_hash": content_hash,
                "cache_key": cache_key,
                "format": RESULT_SCHEMA_VERSION,
                "text_length": len(new_text),
                "chunks_count": llm_calls,
                "rules_count": len(rules),
                "model": self.model,
                "processing_time_sec": round(time.time() - start_total, 2),
                "llm_calls": llm_calls,
                "llm_time_sec": round(llm_time, 2),
                "validation_retries": validation_retries,
                "chunk_splits": self.chunk_splits,
                "candidate_stats": stats,
                "review_items": review_items,
                "status": "partial" if errors else "completed",
                "failed_chunks": [{"title": "дельта", "error": e} for e in errors],
                "registry": _registry_metadata(decision),
                "delta": {
                    "previous_guideline_id": decision.previous_guideline_id,
                    "relation_type": decision.relation_type,
                    "similarity": decision.similarity,
                    "unchanged_paragraphs": diff.unchanged_count,
                    "added_paragraphs": len(diff.added),
                    "changed_paragraphs": len(diff.changed),
                    "removed_paragraphs": len(diff.removed),
                    "transferred_rules": len(transferred),
                    "stale_rules": [rule.get("rule_id", "") for rule in stale],
                },
            },
        }

        if result["extraction"]["status"] == "completed":
            save_to_cache(self.cache_dir, cache_key, result)
            if self.registry and ruleset:
                self.registry.save_ruleset(decision.guideline_id, result)
            print(f"   [OK] Дельта: перенесено {len(transferred)} правил, "
                  f"извлечено заново {len(rules) - len(transferred)}, "
                  f"устарело {len(stale)}")
        return result

    def parse(self, file_path: str) -> Dict[str, Any]:
        """Единственный режим вывода: номер чанка и время (stderr),
        имя сохранённого файла (из main). Всё служебное гасится."""
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            result = self._parse_body(file_path)
        return result

    def _parse_body(self, file_path: str) -> Dict[str, Any]:
        start_total = time.time()
        methodic_title = Path(file_path).stem

        print(f"\n[1/5] Извлечение текста из {file_path}...")
        text = extract_text(file_path)
        clean_text = _text_without_page_markers(text)
        if not clean_text.strip():
            raise ValueError(
                "Не удалось извлечь текст методички. Проверьте файл; "
                "сканированный PDF требует OCR и сейчас не поддерживается."
            )
        print(f"   Извлечено символов: {len(clean_text):,}")

        content_hash = compute_content_hash(clean_text)
        cache_key = compute_contract_cache_key(
            content_hash,
            self.model,
            max_chunk_chars=self.max_chunk_chars,
            max_retries=self.max_retries,
            confidence_runs=self.confidence_runs,
            confidence_threshold=self.confidence_threshold,
            confidence_temperature=self.confidence_temperature,
            compact_prompt=self.compact_prompt,
        )
        print(f"[2/5] content_hash методички: {content_hash}")

        registry_decision = None
        if self.registry and not self.dry_run:
            registry_decision = self.registry.register(
                title=methodic_title,
                raw_text=clean_text,
                department_key=self.department_key,
                source_file=file_path,
            )
            if (
                registry_decision.action == "exact_match"
                and registry_decision.ruleset
                and not self.no_cache
            ):
                reused = dict(registry_decision.ruleset)
                previous_extraction = reused.get("extraction") or {}
                reused["extraction"] = {
                    **previous_extraction,
                    "source_file": file_path,
                    "content_hash": content_hash,
                    "cache_key": cache_key,
                    "model": self.model,
                    "status": "reused",
                    "processing_time_sec": 0.0,
                    "llm_calls": 0,
                    "registry": _registry_metadata(registry_decision),
                }
                return reused

        if not self.no_cache:
            cached = load_cached_extraction(self.cache_dir, cache_key)
            if cached:
                rules_count = len(cached["ruleset"]["rules"])
                print(f"[3/5] [OK] Найден кэш. Загружено {rules_count} правил.")
                cached["extraction"]["source_file"] = file_path
                if registry_decision:
                    cached["extraction"]["registry"] = _registry_metadata(
                        registry_decision
                    )
                    self.registry.save_ruleset(
                        registry_decision.guideline_id, cached
                    )
                return cached

        print("[3/5] Кэш не найден. Запускаем полный пайплайн.")

        # Дельта-извлечение для новой редакции/выжимки: переносим правила,
        # чьи цитаты сохранились в тексте, и гоняем LLM только по изменённым
        # абзацам. Полное извлечение остаётся доступным через --no-delta.
        if (
            self.delta_extraction
            and self.registry
            and registry_decision
            and registry_decision.action in ("edition", "excerpt")
            and registry_decision.previous_guideline_id
        ):
            previous = self.registry.load_ruleset(
                registry_decision.previous_guideline_id
            )
            if previous and (previous.get("ruleset") or {}).get("rules"):
                print("[4/5] Новая редакция: дельта-извлечение по изменениям.")
                result = self._run_delta_extraction(
                    previous=previous,
                    new_text=clean_text,
                    decision=registry_decision,
                    methodic_title=methodic_title,
                    file_path=file_path,
                    content_hash=content_hash,
                    cache_key=cache_key,
                    start_total=start_total,
                )
                if result is not None:
                    return result
                print("   [WARN] Дельта-извлечение невозможно — полный прогон.")

        print("[4/5] Разбиение на смысловые чанки...")
        chunks = chunk_by_headings(text, self.max_chunk_chars)
        if self.max_chunks:
            chunks = chunks[: self.max_chunks]
            print(f"   Получено чанков: {len(chunks)} (ограничено --max-chunks)")
        else:
            print(f"   Получено чанков: {len(chunks)}")

        if self.dry_run:
            return {
                "ruleset": None,
                "extraction": {
                    "source_file": file_path,
                    "content_hash": content_hash,
                    "cache_key": cache_key,
                    "chunks_count": len(chunks),
                    "rules_count": 0,
                    "dry_run": True,
                    "status": "dry_run",
                },
                "chunks": [c.to_dict() for c in chunks],
            }

        print("[5/5] Извлечение правил через LLM...")
        all_candidates: List[ContractCandidate] = []
        review_items: List[Dict[str, Any]] = []
        failed_chunks: List[Dict[str, Any]] = []
        llm_calls = 0
        llm_time = 0.0
        validation_retries = 0
        self.chunk_splits = 0

        for i, chunk in enumerate(chunks, 1):
            print(f"   [{i}/{len(chunks)}] {chunk.title[:60]}...")
            start_chunk = time.time()
            (candidates, chunk_review, retries, error), runs_made = (
                self._extract_with_confidence(chunk, methodic_title)
            )
            chunk_time = time.time() - start_chunk
            print(f"[{i}/{len(chunks)}] {chunk_time:.1f}с", file=sys.stderr)
            llm_calls += runs_made
            llm_time += chunk_time
            validation_retries += retries

            if error:
                failed_chunks.append({
                    "chunk_id": chunk.chunk_id,
                    "title": chunk.title,
                    "error": error,
                    "needs_human_review": True,
                })
                print(f"      [WARN] Ошибка извлечения ({chunk_time:.1f}с)")
            else:
                print(
                    f"      [INFO] {len(candidates)} кандидатов, "
                    f"{len(chunk_review)} на модерацию ({chunk_time:.1f}с)"
                )

            for candidate in candidates:
                candidate.source_chunk = chunk.chunk_id
                candidate.source_title = chunk.title
                candidate.source_section = chunk.section_context
                all_candidates.append(candidate)
            for item in chunk_review:
                item.update({
                    "source_chunk": chunk.chunk_id,
                    "source_title": chunk.title,
                    "source_section": chunk.section_context,
                })
                review_items.append(item)

        all_candidates = deduplicate_candidates(all_candidates)

        # Рекомендации с разных прогонов дублируются (каждый прогон добавляет
        # свои) — схлопываем по (требование, цитата), правила уже дедуплицированы.
        seen_recommendations = set()
        unique_review_items: List[Dict[str, Any]] = []
        for item in review_items:
            if item.get("kind") == "llm_recommendation_candidate":
                candidate = item.get("candidate") or {}
                key = (
                    re.sub(r"\s+", " ", candidate.get("requirement") or "")
                    .strip().casefold(),
                    re.sub(r"\s+", " ", candidate.get("quote") or "")
                    .strip().casefold(),
                )
                if key in seen_recommendations:
                    continue
                seen_recommendations.add(key)
            unique_review_items.append(item)
        review_items = unique_review_items

        rules: List[Dict[str, Any]] = []
        for candidate in all_candidates:
            try:
                rules.append(build_contract_rule(candidate))
            except (ValidationError, ValueError) as exc:
                review_items.append({
                    "kind": "rule_assembly_failed_candidate",
                    "needs_human_review": True,
                    "review_reason": "rule_assembly_failed",
                    "candidate": candidate.model_dump(mode="json"),
                    "validation_error": str(exc)[:500],
                })
        review_items.extend(
            {
                "kind": "rule_candidate",
                "verification_method": "llm_recommendation",
                "candidate": candidate.model_dump(mode="json"),
                "source_chunk": candidate.source_chunk,
                "source_title": candidate.source_title,
                "source_section": candidate.source_section,
            }
            for candidate in all_candidates
        )

        ruleset = None
        if rules:
            ruleset = {
                "ruleset_id": _slugify(methodic_title),
                "ruleset_version": "0.1.0",
                "description": (
                    f"Черновик набора, извлечённый из методички «{methodic_title}» "
                    f"моделью {self.model}; требует подтверждения нормоконтролёром"
                ),
                "rules": rules,
            }
            _ensure_unique_rule_ids(rules)
            validate_ruleset(ruleset)

        stats = _candidate_stats(all_candidates, review_items)
        if self.confidence_runs > 1:
            stats["confidence"] = _confidence_stats(
                all_candidates, self.confidence_runs, self.confidence_threshold
            )
        result = {
            "ruleset": ruleset,
            "extraction": {
                "source_file": file_path,
                "content_hash": content_hash,
                "cache_key": cache_key,
                "format": RESULT_SCHEMA_VERSION,
                "text_length": len(clean_text),
                "chunks_count": len(chunks),
                "rules_count": len(rules),
                "model": self.model,
                "processing_time_sec": round(time.time() - start_total, 2),
                "llm_calls": llm_calls,
                "llm_time_sec": round(llm_time, 2),
                "validation_retries": validation_retries,
                "chunk_splits": self.chunk_splits,
                "candidate_stats": stats,
                "review_items": review_items,
                "status": "partial" if failed_chunks else "completed",
                "failed_chunks": failed_chunks,
                "registry": (
                    _registry_metadata(registry_decision) if registry_decision else None
                ),
            },
        }

        if result["extraction"]["status"] == "completed" and not self.max_chunks:
            save_to_cache(self.cache_dir, cache_key, result)
            if self.registry and registry_decision and ruleset:
                self.registry.save_ruleset(registry_decision.guideline_id, result)
            print(f"\n   [OK] Результат сохранён в кэш")
        elif self.max_chunks:
            print("\n   [INFO] Прогон с --max-chunks: результат не кэшируется")
        else:
            print("\n   [WARN] Частичный результат не сохранён в кэш")
        return result


def _slugify(title: str) -> str:
    slug = re.sub(r"[^0-9A-Za-zА-Яа-яЁё]+", "-", title).strip("-").lower()
    return slug or "extracted-ruleset"


def _rule_identity_key(rule: Dict[str, Any]) -> Tuple[str, str, str]:
    """Ключ для дедупликации правил при слиянии перенесённых и новых."""
    return (
        rule.get("code", ""),
        json.dumps(rule.get("params") or {}, ensure_ascii=False, sort_keys=True),
        re.sub(r"\s+", " ", rule.get("quote") or "").strip().casefold(),
    )


def _bump_version(version: Any) -> str:
    """Минорный бамп семантической версии набора («0.1.0» -> «0.2.0»)."""
    text = str(version or "0.1.0")
    match = re.match(r"^(\d+)\.(\d+)\.(\d+)$", text)
    if not match:
        return f"{text}-delta"
    return f"{match.group(1)}.{int(match.group(2)) + 1}.{match.group(3)}"


def _ensure_unique_rule_ids(rules: List[Dict[str, Any]]) -> None:
    """Кандидаты с одной цитатой, но разными params дают один rule_id —
    добавляем суффикс от params, чтобы набор прошёл валидацию уникальности."""
    seen: Dict[str, int] = {}
    for rule in rules:
        rule_id = rule.get("rule_id", "")
        if rule_id not in seen:
            seen[rule_id] = 0
            continue
        seen[rule_id] += 1
        fingerprint = hashlib.sha256(
            json.dumps(rule.get("params") or {}, sort_keys=True).encode("utf-8")
        ).hexdigest()[:6].upper()
        rule["rule_id"] = f"{rule_id}_{fingerprint}"


def _candidate_stats(
    candidates: List[ContractCandidate],
    review_items: List[Dict[str, Any]],
) -> Dict[str, Any]:
    by_code: Dict[str, int] = {}
    for candidate in candidates:
        by_code[candidate.code] = by_code.get(candidate.code, 0) + 1
    kinds: Dict[str, int] = {}
    for item in review_items:
        kind = item.get("kind", "unknown")
        kinds[kind] = kinds.get(kind, 0) + 1
    return {
        "candidate_rules": len(candidates),
        "codes_with_candidates": len(by_code),
        "catalog_code_count": len(reg.CODES),
        "by_code": dict(sorted(by_code.items(), key=lambda kv: -kv[1])),
        "review_item_kinds": dict(sorted(kinds.items(), key=lambda kv: -kv[1])),
        "confirmed_rules": 0,
    }


def _confidence_stats(
    candidates: List[ContractCandidate],
    runs: int,
    threshold: float,
) -> Dict[str, Any]:
    """Сводка оценки уверенности для candidate_stats."""
    values = [c.run_confidence for c in candidates if c.run_confidence is not None]
    return {
        "runs": runs,
        "threshold": threshold,
        "scored_candidates": len(values),
        "mean_confidence": round(sum(values) / len(values), 3) if values else None,
        "below_threshold": sum(1 for v in values if v < threshold),
        "distribution": {
            "high (>=0.9)": sum(1 for v in values if v >= 0.9),
            "medium (0.6-0.9)": sum(1 for v in values if 0.6 <= v < 0.9),
            "low (<0.6)": sum(1 for v in values if v < 0.6),
        },
    }

# CLI

def main() -> int:
    parser = argparse.ArgumentParser(
        description="Извлечение правил нормоконтроля в формате контракта 2.2.0"
    )
    parser.add_argument("file", help="Путь к методичке (.docx или .pdf)")
    parser.add_argument("--model", default="qwen2.5:7b", help="Модель Ollama")
    parser.add_argument("--output", default="extracted_rules_contract.json",
                        help="Выходной JSON файл")
    parser.add_argument("--max-chunk-tokens", type=int, default=2500)
    parser.add_argument("--cache-dir", default=".methodic_cache")
    parser.add_argument("--dry-run", action="store_true",
                        help="Только чанкинг, без вызова LLM")
    parser.add_argument("--retry", type=int, default=2,
                        help="Макс. попыток на чанк с эскалацией лимитов (по умолчанию 2)")
    parser.add_argument("--timeout", type=int, default=180)
    parser.add_argument("--num-ctx", type=int, default=16384,
                        help="Контекстное окно модели (промт с чанком ~8,5k токенов)")
    parser.add_argument("--num-predict", type=int, default=4000,
                        help="Лимит токенов генерации на чанк")
    parser.add_argument("--compact-prompt", action="store_true",
                        help="Компактный промт (для дообученной модели)")
    parser.add_argument("--max-chunks", type=int, default=None,
                        help="Обработать только первые N чанков (бенчмарк, без кэша)")
    parser.add_argument("--no-delta", action="store_true",
                        help="Полное извлечение вместо дельта-извлечения для новой редакции")
    parser.add_argument("--confidence-runs", type=int, default=1,
                        help="Независимых прогонов LLM на чанк для оценки уверенности (1 — выкл.)")
    parser.add_argument("--confidence-threshold", type=float, default=0.6,
                        help="Порог доли совпавших прогонов; ниже — «требует проверки»")
    parser.add_argument("--confidence-temperature", type=float, default=0.3,
                        help="Температура дополнительных прогонов (первый — базовый)")
    parser.add_argument("--no-cache", action="store_true")
    parser.add_argument("--registry-db", help="SQLite-файл реестра методичек")
    parser.add_argument("--department-key", help="Идентификатор кафедры")

    args = parser.parse_args()
    if args.department_key and not args.registry_db:
        parser.error("--department-key требует --registry-db")
    if not Path(args.file).exists():
        print(f"[ERROR] Файл не найден: {args.file}")
        return 1


    try:
        extractor = ContractExtractor(
            model=args.model,
            max_chunk_tokens=args.max_chunk_tokens,
            cache_dir=args.cache_dir,
            dry_run=args.dry_run,
            max_retries=args.retry,
            request_timeout_sec=args.timeout,
            num_ctx=args.num_ctx,
            num_predict=args.num_predict,
            max_chunks=args.max_chunks,
            delta_extraction=not args.no_delta,
            confidence_runs=args.confidence_runs,
            confidence_threshold=args.confidence_threshold,
            confidence_temperature=args.confidence_temperature,
            compact_prompt=args.compact_prompt,
            no_cache=args.no_cache,
            registry_db=args.registry_db,
            department_key=args.department_key,
        )
    except RuntimeError as exc:
        print(f"[ERROR] {exc}")
        return 2

    result = extractor.parse(args.file)

    output_path = Path(args.output)
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)

    print(f"Сохранён: {output_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
