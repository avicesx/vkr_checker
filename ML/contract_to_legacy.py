from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from models import (
    GenerationMethod,
    Rule,
    RuleOrigin,
    RuleSet,
    RuleSetMetadata,
    RuleSetStatus,
    RuleStatus,
    Severity,
    TrustLevel,
    VerificationMethod,
)


def _align(value: Any) -> Optional[str]:
    mapping = {"center": "CENTER", "left": "LEFT", "right": "RIGHT", "justify": "JUSTIFY"}
    return mapping.get(str(value).casefold())


def convert_rule(rule: Dict[str, Any]) -> Tuple[Optional[Rule], str]:
    """
    Переводит контрактное правило в legacy Rule.
    Возвращает (правило, причина пропуска); ровно одно из двух не None.
    Пропускаем правила, чьи параметры не удовлетворяют минимуму legacy-чекера,
    — они честнее уйдут в «без локального чекера», чем в «не полностью проверено».
    """
    code = rule.get("code", "")
    params = dict(rule.get("params") or {})
    strictness = rule.get("strictness") or "error"
    severity = Severity.ERROR if strictness == "error" else (
        Severity.WARNING if strictness == "warning" else Severity.INFO
    )

    def make(rule_type_code: str, legacy_params: Dict[str, Any],
             rule_scope: str, target_element: Optional[str] = None) -> Rule:
        return Rule(
            name=rule.get("rule_id", rule_type_code),
            display_name=rule.get("message"),
            rule_type_code=rule_type_code,
            params={k: v for k, v in legacy_params.items() if v is not None},
            scope=rule_scope,
            quote=rule.get("quote"),
            quote_location=None,
            status=RuleStatus.CONFIRMED,
            origin=RuleOrigin.LLM,
            target_element=target_element,
            verification_method=VerificationMethod.CODE,
            strictness=severity,
        )

    if code == "margin":
        sides = {side: params.get(side) for side in
                 ("left_mm", "right_mm", "top_mm", "bottom_mm")}
        if not any(v is not None for v in sides.values()):
            return None, "margin: нет ни одного размера поля"
        return make("margins", {
            **sides,
            "tolerance_mm": params.get("tolerance_mm", 1.0),
        }, "all", "page"), ""

    if code == "font":
        if params.get("family") is None and params.get("size_pt") is None:
            return None, "font: нет ни гарнитуры, ни кегля"
        return make("font_name", {
            "font_name": params.get("family"),
            "font_size_pt": params.get("size_pt"),
        }, "main_text", "paragraph"), ""

    if code == "line_spacing":
        if params.get("ratio") is None:
            return None, "line_spacing: нет ratio"
        return make("line_spacing", {"line_spacing": params.get("ratio")}, "main_text"), ""

    if code == "indent":
        first_line = params.get("first_line_mm")
        if first_line is None:
            return None, "indent: нет first_line_mm"
        return make("paragraph_indent", {
            "first_line_indent_cm": round(first_line / 10, 3),
        }, "main_text"), ""

    if code == "page_format":
        width = params.get("width_mm")
        height = params.get("height_mm")
        if width is None or height is None:
            return None, "page_format: нет размеров листа"
        if abs(width - 210) <= 1 and abs(height - 297) <= 1:
            legacy = {"format": "A4"}
        else:
            legacy = {"page_width_cm": round(width / 10, 2),
                      "page_height_cm": round(height / 10, 2)}
        return make("page_format", legacy, "all", "page"), ""

    if code == "required_sections":
        sections = params.get("sections") or []
        titles = []
        for section in sections:
            if not section.get("required", True):
                continue
            label = (section.get("titles") or [section.get("label")])[0]
            if label:
                titles.append(str(label).upper().strip("."))
        if not titles:
            return None, "required_sections без обязательных разделов"
        return make("structure_required", {"required_sections": titles}, "structure"), ""

    if code in ("caption_placement", "caption_format"):
        entity = params.get("entity_type", "any")
        if entity == "any":
            return None, f"{code} с entity_type=any неоднозначно для legacy"
        ends_with_dot = params.get("require_trailing_dot")
        if code == "caption_placement" and entity == "figure":
            # Legacy figure_caption проверяет alignment и ends_with_dot,
            # но не положение подписи (position).
            if params.get("alignment") is None:
                return None, "caption_placement: нет alignment для figure_caption"
            return make("figure_caption", {
                "alignment": _align(params.get("alignment")),
            }, "figures", "figure"), ""
        if code == "caption_format":
            if ends_with_dot is None:
                return None, "caption_format: нет require_trailing_dot"
            rule_type = "figure_caption" if entity == "figure" else "table_caption"
            return make(rule_type, {
                "ends_with_dot": ends_with_dot,
            }, "figures" if entity == "figure" else "tables",
                "figure" if entity == "figure" else "table"), ""
        return None, f"{code} для entity '{entity}' не переводится в legacy"

    if code == "heading_format":
        # У контрактного кода нет параметра уровня заголовка: выбираем
        # legacy-чекер по типографике (эвристика, отмеченная в покрытии).
        # Legacy heading_level_1 проверяет {case, alignment, ends_with_dot},
        # heading_level_2 — только ends_with_dot.
        case = params.get("case")
        alignment = params.get("alignment")
        ends_with_dot = params.get("trailing_dot")
        # trailing_dot: require -> точка обязательна (True),
        # forbid -> точка запрещена (False); семантика совпадает с legacy.
        if case == "uppercase":
            return make("heading_level_1", {
                "case": "uppercase",
                "alignment": _align(alignment),
                "ends_with_dot": (
                    ends_with_dot == "require" if ends_with_dot else None
                ),
            }, "headings", "heading"), ""
        if ends_with_dot in ("require", "forbid"):
            return make("heading_level_2", {
                "ends_with_dot": ends_with_dot == "require",
            }, "headings", "heading"), ""
        return None, "heading_format: недостаточно данных для legacy-чекера"

    return None, f"нет локального чекера для кода '{code}'"


def convert_ruleset(extraction_result: Dict[str, Any]) -> Tuple[RuleSet, Dict[str, Any]]:
    """Конвертирует обёртку экстрактора в legacy RuleSet + статистика покрытия."""
    ruleset_data = extraction_result.get("ruleset") or {}
    rules = ruleset_data.get("rules") or []
    converted: List[Rule] = []
    skipped: List[Dict[str, str]] = []
    for rule in rules:
        legacy_rule, reason = convert_rule(rule)
        if legacy_rule is None:
            skipped.append({"rule_id": rule.get("rule_id", ""), "code": rule.get("code", ""),
                            "reason": reason})
        else:
            converted.append(legacy_rule)

    metadata = RuleSetMetadata(
        name=f"legacy-адаптер: {ruleset_data.get('ruleset_id', 'ruleset')}",
        version="0.1.0",
        generation_method=GenerationMethod.AI,
        status=RuleSetStatus.ACTIVE,
        trust_level=TrustLevel.AUTO,
    )
    coverage = {
        "contract_rules": len(rules),
        "converted": len(converted),
        "skipped": len(skipped),
        "skipped_by_code": {},
        "skipped_items": skipped,
    }
    by_code: Dict[str, int] = {}
    for item in skipped:
        by_code[item["code"]] = by_code.get(item["code"], 0) + 1
    coverage["skipped_by_code"] = by_code
    return RuleSet(metadata=metadata, rules=converted), coverage


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Контракт 2.2.0 -> legacy: адаптер для локальной проверки ВКР (временный)"
    )
    parser.add_argument("extraction", help="JSON обёртка contract_extractor'а")
    parser.add_argument("--output", "-o", default="rules_legacy.json",
                        help="Куда сохранить legacy-набор (по умолчанию rules_legacy.json)")
    parser.add_argument("--check", help="Прогнать hybrid_pipeline на распарсенной ВКР")
    parser.add_argument("--llm", action="store_true",
                        help="Включить LLM-проверки семантических правил (hybrid_pipeline --llm)")
    args = parser.parse_args()

    data = json.loads(Path(args.extraction).read_text(encoding="utf-8"))
    ruleset, coverage = convert_ruleset(data)

    output_path = Path(args.output)
    output_path.write_text(
        json.dumps(ruleset.export_ruleset(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"Конвертировано правил: {coverage['converted']} из {coverage['contract_rules']} "
          f"({output_path})")
    if coverage["skipped"]:
        print("Без локального чекера (будут проверяться движком):")
        for code, count in sorted(coverage["skipped_by_code"].items()):
            print(f"   • {code}: {count}")

    if args.check:
        from hybrid_pipeline import HybridPipeline, load_ruleset_file
        parsed = json.loads(Path(args.check).read_text(encoding="utf-8"))
        pipeline = HybridPipeline(
            parsed, load_ruleset_file(Path(args.output)), use_llm=args.llm
        )
        violations = pipeline.run()
        print(f"\nПроверка ВКР: {len(violations)} нарушений")
        for violation in violations[:15]:
            print(
                f"   • [{violation.severity}] {violation.rule_code} "
                f"(с. {violation.page_number or '?'}): {violation.expected}"
                + (f" — найдено: {violation.found[:60]}" if violation.found else "")
            )
        if len(violations) > 15:
            print(f"   … и ещё {len(violations) - 15}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
