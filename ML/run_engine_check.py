from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

_BACKEND_DIR = str(Path(__file__).parent.parent / "backend")
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from rule_engine import RuleEngine  # noqa: E402
from rule_engine.rules import Rule, RuleSet, load_profile_ruleset, load_ruleset  # noqa: E402
from pydantic import TypeAdapter, ValidationError  # noqa: E402

_RULE_ADAPTER = TypeAdapter(Rule)


def _load_ruleset(path: Path):
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data.get("ruleset"), dict):
        data = data["ruleset"]

    kept, skipped = [], []
    for rule in data.get("rules", []):
        try:
            _RULE_ADAPTER.validate_python(rule)
            kept.append(rule)
        except ValidationError as exc:
            reason = exc.errors()[0]["msg"][:120]
            skipped.append((rule.get("rule_id", "?"), rule.get("code", "?"), reason))
    if skipped:
        print(f"[INFO] Правил без проверяемых ожиданий (пропущены движком): {len(skipped)}")
        for rule_id, code, reason in skipped[:10]:
            print(f"   • {rule_id} ({code}): {reason}")
        if len(skipped) > 10:
            print(f"   … и ещё {len(skipped) - 10}")
    if not kept:
        raise ValueError("После фильтрации не осталось ни одного правила")
    payload = {**data, "rules": kept}
    return RuleSet.model_validate(payload)


def main() -> int:
    parser = argparse.ArgumentParser(description="Проверка ВКР движком rule_engine")
    parser.add_argument("document", help="распарсенный JSON документа")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--rules", help="JSON набора правил (плоский или обёртка экстрактора)")
    group.add_argument("--profile", help="профиль вуза: urfu / urgpu / mpgu")
    parser.add_argument("--output", "-o", default="engine_report.json")
    parser.add_argument("--fix-bibliography", action="store_true",
                        help="Перед проверкой пересобрать библиографию (фикс pdf_only-разбора)")
    args = parser.parse_args()

    if args.fix_bibliography:
        from fix_pdf_bibliography import rebuild_bibliography
        document_path = Path(args.document)
        document = json.loads(document_path.read_text(encoding="utf-8"))
        if document.get("parse_mode") == "pdf_only":
            stats = rebuild_bibliography(document)
            document_path.write_text(
                json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            print(f"Библиография пересобрана: {stats['entries']} записей")

    if args.profile:
        ruleset = load_profile_ruleset(args.profile)
        source = f"профиль {args.profile}"
    else:
        ruleset = _load_ruleset(Path(args.rules))
        source = args.rules

    engine = RuleEngine(ruleset)
    report = engine.check_json_file(args.document)

    output_path = Path(args.output)
    output_path.write_text(report.model_dump_json(indent=2), encoding="utf-8")

    print(f"Набор: {source} ({report.ruleset_id} {report.ruleset_version})")
    print(f"Документ: {report.document}")
    print(f"Нарушений: {len(report.violations)}")
    statuses = Counter(a.status for a in report.assessments)
    if statuses:
        print("Статусы проверок: " + ", ".join(f"{k}={v}" for k, v in statuses.most_common()))
    by_rule = Counter(v.rule_id for v in report.violations)
    if by_rule:
        print("По правилам:")
        for rule_id, count in by_rule.most_common(15):
            print(f"   • {rule_id}: {count}")
    print(f"Отчёт сохранён: {output_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
