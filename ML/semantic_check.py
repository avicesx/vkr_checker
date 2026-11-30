from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field, ValidationError

sys.path.insert(0, str(Path(__file__).parent))

from methodic_parser import (  # noqa: E402
    OllamaClient,
    _is_self_check_question,
    _is_toc_or_page_marker,
    _split_into_bounded_spans,
)

SEVERITY_VALUES = ("error", "warning", "info")


class SemanticViolation(BaseModel):
    """Нарушение смыслового требования, найденное LLM."""

    model_config = ConfigDict(extra="forbid")

    requirement: str = Field(..., description="Суть нарушенного требования")
    location: str = Field(..., description="Где в документе найдено")
    found: str = Field(..., description="Что найдено (цитата фрагмента)")
    expected: str = Field(..., description="Что ожидалось")
    message: str = Field(..., description="Пояснение для отчёта")
    severity: str = Field("warning", json_schema_extra={"enum": list(SEVERITY_VALUES)})


class SemanticResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    violations: List[SemanticViolation] = Field(default_factory=list)


SEMANTIC_PROMPT = """Ты — модуль смысловой проверки ВКР. Проверь фрагмент работы
на соответствие требованиям методички. Для каждого требования реши, есть ли
в фрагменте явное нарушение: требуемое содержание отсутствует, противоречит
тексту или сформулировано формально (перечисление без раскрытия). Не выдумывай
нарушения: если фрагмента недостаточно для вывода — не включай требование.

Требования (с основанием из методички):
{requirements}

Фрагмент ВКР:
\"\"\"
{chunk_text}
\"\"\"

Поле requirement заполняй ТЕКСТОМ требования из списка выше, дословно,
а не его номером. Верни JSON {{"violations": [...]}}. Поля нарушения:
requirement (текст требования), location (раздел/место), found (дословная
цитата фрагмента, где это видно), expected (что требовалось), message
(пояснение одним предложением), severity (error/warning/info). Пустой
массив, если нарушений нет. Никакого текста до или после JSON."""


def _load_recommendations(rules_path: Path) -> List[Dict[str, str]]:
    """Рекомендации из обёртки экстрактора (или готовый список).

    Дедупликация по (требование, цитата): union-файлы, собранные до исправления
    дедупа в экстракторе, содержат рекомендации каждого прогона отдельно.
    """
    data = json.loads(rules_path.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        items = (data.get("extraction") or {}).get("review_items") or []
        recommendations = [
            item["candidate"] for item in items
            if item.get("kind") == "llm_recommendation_candidate"
            and isinstance(item.get("candidate"), dict)
        ]
    else:
        recommendations = list(data)
    seen = set()
    unique = []
    for rec in recommendations:
        key = (
            re.sub(r"\s+", " ", rec.get("requirement") or "").strip().casefold(),
            re.sub(r"\s+", " ", rec.get("quote") or "").strip().casefold(),
        )
        if key in seen:
            continue
        seen.add(key)
        unique.append(rec)
    if not unique:
        raise ValueError(f"В {rules_path} нет llm_recommendation_candidate — нечего проверять")
    return unique

_JUNK_SELF_DESCRIPTION = re.compile(
    r"(адресован|назначен\w* для|особенност\w+ издания|интерактивн\w+ заголовк|"
    r"сплошного чтения|глав\w+\s+рассказывается|в первой главе|во второй главе|"
    r"в третьей главе|эор\b|электронн\w+\s+образовательн\w+\s+ресурс)",
    re.IGNORECASE,
)
# Мусор: placeholders и фрагменты чужого текста.
_JUNK_PLACEHOLDER = re.compile(
    r"(текст,\s*текст|lorem|образец\s+заполнения|ознакомительное чтение|"
    r"шлифовочное чтение)",
    re.IGNORECASE,
)
# Сомнительно: разрешение или условное требование — машинно проверяется плохо.
_MANUAL_PERMISSION = re.compile(
    r"^(допускается|разрешается|может применяться|вместо обязательного|"
    r"рекомендуется (использовать|приводить|начать|по ходу))",
    re.IGNORECASE,
)


def triage_recommendations(
    recommendations: List[Dict[str, str]],
) -> tuple:
    """
    Делит рекомендации на три части:
      accepted — требования, идущие к машинной LLM-проверке;
      manual   — сомнительные (разрешения, условия) — только ручная фильтрация;
      junk     — мусор (описания методички, оглавление, placeholders) — отброшены.
    """
    accepted, manual, junk = [], [], []
    for rec in recommendations:
        requirement = (rec.get("requirement") or "").strip()
        quote = (rec.get("quote") or "").strip()
        haystack = f"{requirement}\n{quote}"
        if (
            _JUNK_SELF_DESCRIPTION.search(requirement)
            or _JUNK_PLACEHOLDER.search(haystack)
            or "…" in requirement
            or "…" in quote
            or _is_toc_or_page_marker(requirement)
            or _is_self_check_question(requirement)
        ):
            junk.append(rec)
        elif _MANUAL_PERMISSION.search(requirement):
            manual.append(rec)
        else:
            accepted.append(rec)
    return accepted, manual, junk


def document_text(document: Dict[str, Any]) -> str:
    """Плоский текст распарсенного документа с метками страниц и заголовков."""
    lines: List[str] = []
    last_page: Optional[int] = None
    for block in document.get("blocks") or []:
        if block.get("block_type") not in ("paragraph", "toc_block"):
            continue
        page = block.get("page_start_est")
        if page is not None and page != last_page:
            lines.append(f"[стр. {page}]")
            last_page = page
        text = (block.get("text_visible") or block.get("text_raw") or "").strip()
        if not text:
            continue
        heading = block.get("heading_info") or {}
        if heading.get("is_heading"):
            lines.append(f"### {text}")
        else:
            lines.append(text)
    return "\n\n".join(lines)


def _requirements_section(recommendations: List[Dict[str, str]]) -> str:
    lines = []
    for index, rec in enumerate(recommendations, 1):
        quote = (rec.get("quote") or "").strip()
        lines.append(f"{index}. {rec.get('requirement', '').strip()}"
                     + (f" (методичка: «{quote[:120]}»)" if quote else ""))
    return "\n".join(lines)


def _resolve_requirement_numbers(
    violations: List[SemanticViolation],
    recommendations: List[Dict[str, str]],
) -> None:
    """Модель нередко отвечает номером требования из списка — подставляем текст."""
    for violation in violations:
        text = violation.requirement.strip().rstrip(".")
        if text.isdigit() and 1 <= int(text) <= len(recommendations):
            violation.requirement = recommendations[int(text) - 1].get(
                "requirement", violation.requirement
            )


def _dedup(violations: List[SemanticViolation]) -> List[SemanticViolation]:
    seen = set()
    unique: List[SemanticViolation] = []
    for violation in violations:
        key = (
            re.sub(r"\s+", " ", violation.requirement).strip().casefold(),
            re.sub(r"\s+", " ", violation.found).strip().casefold()[:120],
        )
        if key in seen:
            continue
        seen.add(key)
        unique.append(violation)
    return unique


class SemanticChecker:
    """Прогоняет рекомендации по чанкам текста ВКР через LLM и агрегирует."""

    def __init__(
        self,
        recommendations: List[Dict[str, str]],
        client: Optional[Any] = None,
        model: str = "qwen3.5:4b",
        chunk_chars: int = 8000,
        num_ctx: int = 16384,
        num_predict: int = 8000,
        request_timeout_sec: int = 600,
        req_batch: int = 40,
    ):
        if not recommendations:
            raise ValueError("Список рекомендаций пуст")
        self.recommendations = recommendations
        self.client = client or OllamaClient(
            model,
            num_ctx=num_ctx,
            num_predict=num_predict,
            request_timeout_sec=request_timeout_sec,
        )
        self.request_timeout_sec = request_timeout_sec
        self.chunk_chars = chunk_chars
        # Рекомендации идут в LLM пачками: раздел с сотнями требований
        # (union-наборы) не помещается в контекст вместе с фрагментом.
        self.req_batch = max(1, req_batch)
        self.llm_calls = 0

    def _ask(self, prompt: str, response_schema: Dict[str, Any]) -> str:
        """Один запрос; при обрезке — повтор с просьбой сократить,
        при таймауте — повтор с увеличенным лимитом времени."""
        try:
            self.llm_calls += 1
            return self.client._chat(prompt, response_schema=response_schema).strip()
        except TimeoutError:
            self.llm_calls += 1
            return self.client._chat(
                prompt,
                response_schema=response_schema,
                timeout_sec=int(self.request_timeout_sec * 1.5),
            ).strip()
        except RuntimeError as exc:
            if "length" not in str(exc) and "обрезан" not in str(exc):
                raise
        concise = (
            prompt
            + "\n\nПредыдущий ответ не поместился в лимит. Верни не более 10 "
              "самых важных нарушений, с короткими цитатами (до 100 символов)."
        )
        self.llm_calls += 1
        return self.client._chat(concise, response_schema=response_schema).strip()

    def check_text(self, text: str) -> List[SemanticViolation]:
        if not text.strip():
            raise ValueError("Текст документа пуст")
        spans = _split_into_bounded_spans(text, self.chunk_chars)
        violations: List[SemanticViolation] = []
        response_schema = SemanticResponse.model_json_schema()
        batches = [
            self.recommendations[i:i + self.req_batch]
            for i in range(0, len(self.recommendations), self.req_batch)
        ]
        for start, end in spans:
            chunk = text[start:end].strip()
            if not chunk:
                continue
            for batch in batches:
                prompt = SEMANTIC_PROMPT.format(
                    requirements=_requirements_section(batch), chunk_text=chunk
                )
                raw = self._ask(prompt, response_schema)
                start_json = raw.find("{")
                end_json = raw.rfind("}")
                if start_json == -1 or end_json == -1:
                    raise ValueError(f"JSON не найден в ответе LLM: {raw[:200]}")
                data = json.loads(raw[start_json:end_json + 1])
                chunk_violations = SemanticResponse.model_validate(data).violations
                _resolve_requirement_numbers(chunk_violations, batch)
                violations.extend(chunk_violations)
        return _dedup(violations)

    def check_document(self, document: Dict[str, Any]) -> List[SemanticViolation]:
        return self.check_text(document_text(document))


def main() -> int:
    parser = argparse.ArgumentParser(description="Смысловая LLM-проверка ВКР по рекомендациям")
    parser.add_argument("document", help="распарсенный JSON ВКР")
    parser.add_argument("--rules", required=True,
                        help="файл извлечения (обёртка) с llm_recommendation_candidate")
    parser.add_argument("--model", default="qwen3.5:4b")
    parser.add_argument("--chunk-chars", type=int, default=8000)
    parser.add_argument("--num-ctx", type=int, default=16384)
    parser.add_argument("--num-predict", type=int, default=8000)
    parser.add_argument("--timeout", type=int, default=600,
                        help="Таймаут одного вызова LLM в секундах")
    parser.add_argument("--req-batch", type=int, default=40,
                        help="Рекомендаций за один вызов LLM (ограничение промта)")
    parser.add_argument("--min-confidence", type=float, default=0.0,
                        help="Отсекать рекомендации с уверенностью ниже порога (0 — все)")
    parser.add_argument("--list", action="store_true", help="только показать рекомендации")
    parser.add_argument("--no-triage", action="store_true",
                        help="не отсеивать мусор и не откладывать сомнительное (как раньше)")
    parser.add_argument("--output", "-o", default="semantic_report.json")
    args = parser.parse_args()

    recommendations = _load_recommendations(Path(args.rules))
    skipped_manual: List[Dict[str, str]] = []
    dropped_junk = 0
    if not args.no_triage:
        accepted, skipped_manual, junk = triage_recommendations(recommendations)
        dropped_junk = len(junk)
        recommendations = accepted
        print(f"Триаж рекомендаций: к проверке {len(accepted)}, "
              f"ручная фильтрация {len(skipped_manual)}, отброшено мусора {dropped_junk}")
    if args.min_confidence > 0:
        before = len(recommendations)
        recommendations = [
            r for r in recommendations
            if (r.get("run_confidence") or 1.0) >= args.min_confidence
        ]
        print(f"По уверенности >= {args.min_confidence}: {before} -> {len(recommendations)}")
    if not recommendations:
        print("[WARN] Не осталось рекомендаций к проверке.")
        return 0
    if args.list:
        for index, rec in enumerate(recommendations, 1):
            print(f"  {index}. {rec.get('requirement', '')[:100]}")
        return 0

    document = json.loads(Path(args.document).read_text(encoding="utf-8"))
    checker = SemanticChecker(
        recommendations,
        model=args.model,
        chunk_chars=args.chunk_chars,
        num_ctx=args.num_ctx,
        num_predict=args.num_predict,
        request_timeout_sec=args.timeout,
        req_batch=args.req_batch,
    )
    violations = checker.check_document(document)
    report = {
        "document": Path(args.document).name,
        "rules_source": args.rules,
        "model": args.model,
        "recommendations_checked": len(recommendations),
        "llm_calls": checker.llm_calls,
        "skipped_manual": skipped_manual,
        "dropped_junk": dropped_junk,
        "violations": [v.model_dump() for v in violations],
    }
    output_path = Path(args.output)
    output_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Нарушений смысловых требований: {len(violations)} "
          f"({checker.llm_calls} вызовов LLM)")
    for violation in violations[:15]:
        print(f"   • [{violation.severity}] {violation.requirement[:60]} "
              f"— {violation.location[:40]}")
    if len(violations) > 15:
        print(f"   … и ещё {len(violations) - 15}")
    print(f"Отчёт сохранён: {output_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
