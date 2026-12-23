"""Сверка детерминированного движка с разметкой тимлида (3 работы × 3 методички).

Запуск из корня репозитория:
    PYTHONIOENCODING=utf-8 python backend/scripts/calibrate_teamlead.py

На входе:
  * backend/out/calibration_2026-12-20/ground_truth_rows.json — построчный разбор
    листа «вкр_3_работы_проверка_работ.xlsx» (329 строк);
  * backend/out/calibration_2026-12-20/reports/<работа>.<профиль>.json — отчёты
    RuleEngine на тех же работах.

Сопоставление ручное и консервативное: в MAPPING попадают только те правила
движка, у которых есть однозначно соответствующее требование в методичке.
Если правилу соответствуют несколько строк, требование считается выполненным
только когда выполнены все размеченные строки («-» хотя бы в одной = «-»).
Строки без отметки «+/-» и строки, не сопоставленные с правилами, не входят в
метрики согласия — они учитываются отдельно как непокрытые.
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CAL = ROOT / "backend/out/calibration_2026-12-20"
WORKS = {"M": "martemyanova", "B": "bikchurkina", "Z": "zubkov"}

# Карта: правило движка -> номера строк методички, описывающих то же требование.
MAPPING = {
    "mpgu": {
        "font_body_text": [1, 11, 12],
        "indent_first_line": [21, 23],
        "alignment_body_text": [22],
        "line_spacing_body": [2, 24],
        "microtypography_prose": [18],
        "microtypography_nbsp": [20],
        "page_margins": [3],
        "page_number_position": [5],
        "heading_numbering": [38],
        "heading_format_text": [26, 28, 29],
        "heading_alignment": [28],
        "heading_hyphenation_default": [30],
        "heading_page_break": [25],
        "heading_keep_next": [31],
        "required_sections": [100],
        "required_sections_chapters": [102],
        "toc": [37],
        "toc_format_default": [36],
        "bibliography_order": [87],
        "bibliography_format_electronic": [92, 94],
        "bibliography_format_article": [99],
        "bibliography_format_dot_dash": [95],
        "caption_numbering_figures": [45],
        "caption_numbering_tables": [51],
        "caption_format_figures": [46],
        "caption_format_tables": [52],
        "caption_reference_figures": [41],
        "caption_reference_tables": [49],
        "caption_reference_appendix": [59],
        "caption_placement_table": [50],
        "caption_placement_figure": [67],
        "caption_placement_appendix": [58],
        "inline_reference_format_body": [72],
        "appendix_order_default": [60],
    },
    "urgpu": {
        "font_body_text": [133, 134],
        "indent_first_line": [137],
        "alignment_body_text": [136],
        "line_spacing_body": [135],
        "page_margins": [139],
        "page_number_position": [141],
        "heading_numbering": [143],
        "heading_format_text": [144],
        "heading_alignment": [144],
        "heading_page_break": [149],
        "heading_keep_next": [148],
        "heading_hyphenation_default": [146],
        "required_sections": [193],
        "required_sections_chapters": [195],
        "toc": [154],
        "toc_format_default": [153],
        "bibliography_all_cited": [188],
        "bibliography_order": [185],
        "bibliography_format_electronic": [191],
        "bibliography_format_article": [190],
        "bibliography_format_dot_dash": [189],
        "bibliography_count": [187],
        "caption_numbering_figures": [176],
        "caption_numbering_tables": [160],
        "caption_numbering_single_table": [161],
        "caption_format_figures": [177],
        "caption_format_tables": [158],
        "caption_reference_figures": [173],
        "caption_reference_appendix": [182],
        "caption_placement_table": [157],
        "alignment_captions": [177],
        "inline_reference_format_body": [166],
        "inline_reference_format_figure": [173],
        "table_layout_borders": [162],
        "list_format_default": [156],
        "title_page_content_default": [197],
        "appendix_order_default": [180],
        "font_table_cells": [163],
    },
    "urfu": {
        "font_body_text": [204, 206],
        "indent_first_line": [202],
        "line_spacing_body": [207],
        "page_margins": [201],
        "page_number_position": [264],
        "heading_numbering": [267, 268],
        "heading_format_text": [256],
        "heading_alignment": [256],
        "heading_hyphenation_default": [262],
        "toc": [228],
        "toc_format_default": [229, 231],
        "bibliography_order": [242],
        "bibliography_format_electronic": [250],
        "bibliography_format_article": [249],
        "caption_numbering_figures": [279],
        "caption_numbering_tables": [299],
        "caption_format_figures": [284, 285],
        "caption_format_tables": [293, 294],
        "caption_reference_figures": [277],
        "caption_reference_tables": [290],
        "caption_reference_appendix": [320],
        "caption_placement_table": [293],
        "caption_placement_figure": [284],
        "alignment_captions": [284],
        "alignment_table_cells": [305],
        "font_table_cells": [205, 288],
        "inline_reference_format_body": [252, 255],
        "table_layout_borders": [304],
        "list_format_default": [272],
    },
}

# Правила, которые проверяют ту же тему, но сформулированы шире одной строки
# методички. Указываются в отчёте как «сопоставлены с оговоркой».
CAVEATS = {
    "mpgu": {
        "microtypography_prose": "строка 18 покрывает только кавычки; правило шире",
        "microtypography_nbsp": "строка 20 частично покрывает правило",
        "heading_alignment": "строка 28 говорит о заголовках вообще; движок проверяет и подразделы",
        "heading_hyphenation_default": "строка 30; движок смотрит разрывы, эксперт — визуальный перенос",
    },
    "urgpu": {
        "indent_first_line": "строка 137 «+» при замечании о стр. 4",
        "heading_numbering": "строка 143 — формат нумерации разделов",
        "toc": "строка 154 — совпадение заголовков",
        "alignment_captions": "строка 177 объединяет формат, положение и выравнивание подписи",
        "title_page_content_default": "строка 197 — элементы титульного листа",
    },
    "urfu": {
        "heading_numbering": "строки 267–268 — формат нумерации",
        "alignment_captions": "строка 284 — подпись по центру под рисунком",
        "font_table_cells": "строки 205/288 — шрифт в таблицах",
    },
}


def expert_mark(rows: list[dict], work_key: str, nums: list[int]) -> tuple[str | None, list[dict]]:
    picked = []
    for num in nums:
        row = rows[num - 1]
        assert row["n"] == num, (num, row["n"])
        mark = row["marks"][work_key].strip()
        picked.append({"n": num, "param": row["param"], "mark": mark, "note": row["notes"][work_key]})
    marks = [item["mark"] for item in picked if item["mark"] in {"+", "-"}]
    if not marks:
        return None, picked
    return ("-" if "-" in marks else "+"), picked


def main() -> None:
    rows = json.loads((CAL / "ground_truth_rows.json").read_text(encoding="utf8"))
    assert len(rows) == 329
    result = {"profiles": {}, "mapping_caveats": CAVEATS}
    md_lines = [
        "# Сверка движка с разметкой тимлида",
        "",
        "Источник: `вкр_3_работы_проверка_работ.xlsx` (329 строк требований:",
        "MPGU 1–132, URGPU 133–199, URFU 200–329), три работы:",
        "Мартемьянова (M), Бикчуркина (B), Зубков (Z).",
        "Отчёты получены без LLM-контейнера: парсер PDF/DOCX + `RuleEngine`.",
        "",
        "Методика: в зачёт идут только строки «+/-», сопоставленные с правилами",
        "движка вручную (см. `backend/scripts/calibrate_teamlead.py`). Если правилу",
        "соответствуют несколько строк, «-» хотя бы в одной считается «-».",
        "Строки без отметки, смысловые и неавтоматизируемые требования в метрики",
        "не входят и перечислены как непокрытые.",
        "",
    ]
    for project, prof in (("mpgu", "MPGU"), ("urgpu", "URGPU"), ("urfu", "URFU")):
        mapping = MAPPING[project]
        reports = {}
        for key, name in WORKS.items():
            reports[key] = json.loads((CAL / "reports" / f"{name}.{project}.json").read_text(encoding="utf8"))
        result["profiles"][project] = {"project": prof, "works": {}}
        md_lines += [f"## {prof}", ""]
        for key, name in WORKS.items():
            report = reports[key]
            assessments = {a["rule_id"]: a for a in report["assessments"]}
            counts = Counter()
            disagreements = []
            for rule_id, nums in mapping.items():
                expert, picked = expert_mark(rows, key, nums)
                assessment = assessments.get(rule_id)
                if assessment is None:
                    status = "not_in_profile"
                else:
                    status = assessment["status"]
                engine = {"pass": "+", "fail": "-", "not_assessed": "NA"}.get(status, status)
                if expert is None:
                    klass = "expert_not_marked"
                elif engine == "+":
                    klass = "both_ok" if expert == "+" else "engine_pass_expert_fail"
                elif engine == "-":
                    klass = "both_fail" if expert == "-" else "engine_fail_expert_pass"
                else:
                    klass = "engine_not_assessed_expert_marked"
                counts[klass] += 1
                if klass not in {"both_ok", "both_fail"}:
                    details = assessments.get(rule_id, {})
                    disagreements.append({
                        "rule_id": rule_id,
                        "manual_rows": nums,
                        "expert": expert,
                        "engine": engine,
                        "engine_status": status,
                        "engine_violations": len(details.get("violations", [])) if isinstance(details, dict) else None,
                        "classification": klass,
                        "caveat": CAVEATS.get(project, {}).get(rule_id),
                        "manual_expect": [{"n": p["n"], "param": p["param"], "mark": p["mark"]} for p in picked],
                    })
            comparable = counts["both_ok"] + counts["both_fail"] + counts["engine_fail_expert_pass"] + counts["engine_pass_expert_fail"]
            engine_positive = counts["both_fail"] + counts["engine_fail_expert_pass"]
            expert_positive = counts["both_fail"] + counts["engine_pass_expert_fail"]
            metrics = {
                "mapped_rule_checks": len(mapping),
                "comparable": comparable,
                "agreement": round((counts["both_ok"] + counts["both_fail"]) / comparable, 3) if comparable else None,
                "engine_precision": round(counts["both_fail"] / engine_positive, 3) if engine_positive else None,
                "engine_recall": round(counts["both_fail"] / expert_positive, 3) if expert_positive else None,
            }
            mapped_rows = sorted({n for nums in mapping.values() for n in nums})
            marked_rows = [r["n"] for r in rows if r["marks"][key] in {"+", "-"}]
            result["profiles"][project]["works"][key] = {
                "document": name,
                "ruleset_version": report.get("ruleset_version"),
                "counts": dict(counts),
                "metrics": metrics,
                "disagreements": disagreements,
                "manual_rows_total": len(rows),
                "manual_rows_marked": len(marked_rows),
                "manual_rows_mapped": len(mapped_rows),
                "manual_rows_unmapped": len(rows) - len(mapped_rows),
            }
            md_lines += [
                f"### {key} — {name}",
                "",
                f"- Сопоставлено правил: {len(mapping)}; сопоставимых оценок: {comparable}; "
                f"согласие: {metrics['agreement']}; точность замечаний движка: {metrics['engine_precision']}; "
                f"полнота: {metrics['engine_recall']}.",
                f"- Совпало «ок»: {counts['both_ok']}; совпало «нарушение»: {counts['both_fail']}.",
                f"- Движок ругается, эксперт — «+»: {counts['engine_fail_expert_pass']}; "
                f"движок пропустил, эксперт — «-»: {counts['engine_pass_expert_fail']}; "
                f"движок не смог проверить при отметке эксперта: {counts['engine_not_assessed_expert_marked']}.",
                f"- Строк методички размечено экспертом: {len(marked_rows)}, из них сопоставлено с правилами: {len(mapped_rows)}, "
                f"вне сопоставления: {len(rows) - len(mapped_rows)}.",
                "",
            ]
            if disagreements:
                md_lines += ["| Правило | Строки | Эксперт | Движок | Класс | Оговорка |", "|---|---|---|---|---|---|"]
                for item in disagreements:
                    nums_s = ",".join(str(n) for n in item["manual_rows"])
                    md_lines.append(
                        f"| `{item['rule_id']}` | {nums_s} | {item['expert'] or '—'} | {item['engine']} | "
                        f"{item['classification']} | {item['caveat'] or ''} |"
                    )
                md_lines.append("")
        result["profiles"][project]["summary"] = {
            "counts": dict(sum((Counter(v["counts"]) for v in result["profiles"][project]["works"].values()), Counter()))
        }
        # Итог по профилю
        total = Counter()
        for work in result["profiles"][project]["works"].values():
            total.update(work["counts"])
        comparable = total["both_ok"] + total["both_fail"] + total["engine_fail_expert_pass"] + total["engine_pass_expert_fail"]
        md_lines += [
            f"**Итого {prof}:** сопоставимых проверок {comparable}, согласие "
            f"{round((total['both_ok'] + total['both_fail']) / comparable, 3) if comparable else None}; "
            f"FP движка {total['engine_fail_expert_pass']}, FN движка {total['engine_pass_expert_fail']}, "
            f"NA при размеченной строке {total['engine_not_assessed_expert_marked']}.",
            "",
        ]
    (CAL / "calibration.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf8")
    (CAL / "calibration_summary.md").write_text("\n".join(md_lines) + "\n", encoding="utf8")
    print("written:", CAL / "calibration.json", CAL / "calibration_summary.md")
    for project in ("mpgu", "urgpu", "urfu"):
        total = Counter()
        for work in result["profiles"][project]["works"].values():
            total.update(work["counts"])
        print(project, dict(total))


if __name__ == "__main__":
    main()
