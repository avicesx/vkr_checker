from __future__ import annotations

import argparse
import json
import re
import sys
import zipfile
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from xml.etree import ElementTree as ET

# Маппинг типов требований -> коды контракта (несколько возможны).
TYPE_TO_CODES = {
    "таблицы": ["table_numbering", "table_header_format", "table_layout",
                "table_continuation", "table_after_reference", "caption_format",
                "caption_numbering", "caption_placement", "caption_reference"],
    "список литературы": ["bibliography_format", "bibliography_order",
                          "bibliography_count", "bibliography_cited",
                          "bibliography_recency", "bibliography_link", "font"],
    "заголовки": ["heading_format", "heading_levels", "heading_numbering",
                  "heading_page_break", "keep_next", "heading_hyphenation",
                  "font"],
    "иллюстрации": ["caption_format", "caption_numbering", "caption_placement",
                    "caption_reference", "figure_after_reference", "figure_spacing"],
    "приложения": ["appendix_order", "caption_format", "caption_numbering"],
    "нумерация": ["page_number_position", "caption_numbering", "equation_numbering",
                  "page_format", "heading_numbering"],
    "библиографические ссылки": ["inline_reference_format", "citation_required",
                                 "source_label", "footnote_numbering"],
    "содержание": ["toc"],
    "структура работы": ["required_sections", "heading_levels"],
    "титульный лист": ["title_page_content", "indent"],
    "введение": [],
    "шрифт": ["font"],
    "цитирование": ["citation_required", "inline_reference_format",
                    "bibliography_cited"],
    "название работы": [],
    "реферат": [],
    "формулы": ["equation_numbering", "formula_placement"],
    "примечания": ["footnote_numbering"],
    "перечисления": ["list_format"],
    "межстрочный интервал": ["line_spacing"],
    "выделение": ["font"],
    "абзацный отступ": ["indent"],
    "основная часть": ["required_sections"],
    "научный стиль": [],
    "поля": ["margin", "page_format"],
    "нумерация глав": ["heading_numbering"],
    "заключение": [],
    "перечень сокращений": ["required_sections"],
    "базовый стиль": ["paragraph_style"],
    "выравнивание": ["alignment"],
    "нумерация параграфов": ["heading_numbering"],
}

SOURCE_KEYS = {
    "mpgu": "московский",
    "urfu": "федеральный",
    "urgpu": "педагогический универси",
}

_XLSX_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def load_etalon(path: Path, source_key: str) -> List[Dict[str, Any]]:
    """Читает xlsx эталона, фильтрует по вузу, группирует по цитате."""
    z = zipfile.ZipFile(path)
    root = ET.fromstring(z.read("xl/sharedStrings.xml"))
    shared = [
        "".join(t.text or "" for t in si.iter(_XLSX_NS + "t"))
        for si in root.findall(_XLSX_NS + "si")
    ]
    sheet = ET.fromstring(z.read("xl/worksheets/sheet1.xml"))
    rows = []
    for row in sheet.iter(_XLSX_NS + "row"):
        cells = {}
        for cell in row.findall(_XLSX_NS + "c"):
            col = "".join(ch for ch in cell.get("r") if ch.isalpha())
            value = cell.find(_XLSX_NS + "v")
            if value is not None:
                cells[col] = (
                    shared[int(value.text)] if cell.get("t") == "s" else value.text
                )
        rows.append(cells)
    header, data = rows[0], rows[1:]

    def col(name: str) -> str:
        for key, value in header.items():
            if value.strip() == name:
                return key
        raise ValueError(f"Колонка {name!r} не найдена в эталоне")

    c_src, c_where = col("Источник"), col("Где")
    c_type, c_quote = col("Тип требования"), col("Дословная формулировка")

    groups: Dict[str, Dict[str, Any]] = {}
    for row in data:
        if source_key not in (row.get(c_src) or "").casefold():
            continue
        quote = (row.get(c_quote) or "").strip()
        if not quote:
            continue
        key = normalize(quote)
        entry = groups.setdefault(key, {
            "quote": quote,
            "types": set(),
            "where": row.get(c_where) or "",
        })
        entry["types"].add((row.get(c_type) or "").strip().casefold())
    for entry in groups.values():
        entry["types"] = sorted(entry["types"])
    return list(groups.values())


def normalize(text: str) -> str:
    text = re.sub(r"[\-\u2010-\u2015]", "", (text or "").lower())
    return re.sub(r"\s+", " ", text).strip()


def _similarity(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a in b or b in a:
        return 1.0
    return SequenceMatcher(None, a, b, autojunk=False).ratio()


def load_extraction(path: Path) -> List[Dict[str, Any]]:
    """Правила и отбракованные кандидаты из обёртки экстрактора."""
    data = json.loads(path.read_text(encoding="utf-8"))
    items: List[Dict[str, Any]] = []
    for rule in (data.get("ruleset") or {}).get("rules") or []:
        items.append({"kind": "rule", "code": rule.get("code", ""),
                      "quote": rule.get("quote") or "",
                      "message": rule.get("message") or ""})
    for item in (data.get("extraction") or {}).get("review_items") or []:
        candidate = item.get("candidate") or {}
        quote = candidate.get("quote")
        if not quote:
            continue
        items.append({"kind": item.get("kind", ""), "code": candidate.get("code", ""),
                      "quote": quote, "message": candidate.get("message") or ""})
    return items


def compare(
    etalon: List[Dict[str, Any]],
    extracted: List[Dict[str, Any]],
    threshold: float = 0.55,
) -> Dict[str, Any]:
    """Сопоставляет эталон и выдачу; возвращает метрики и списки расхождений."""
    remaining = list(extracted)
    matched_pairs: List[Tuple[Dict[str, Any], Dict[str, Any], float]] = []
    missed: List[Dict[str, Any]] = []

    for et in etalon:
        et_quote = normalize(et["quote"])
        best: Optional[Tuple[int, float]] = None
        for index, item in enumerate(remaining):
            score = _similarity(et_quote, normalize(item["quote"]))
            if score >= threshold and (best is None or score > best[1]):
                best = (index, score)
        if best is None:
            missed.append(et)
        else:
            index, score = best
            matched_pairs.append((et, remaining.pop(index), score))

    type_mismatch = 0
    routed_to_recommendations = 0
    for et, item, _ in matched_pairs:
        if not item["code"]:
            routed_to_recommendations += 1
            continue
        expected_codes = {
            code for t in et["types"] for code in TYPE_TO_CODES.get(t, [])
        }
        if expected_codes and item["code"] not in expected_codes:
            type_mismatch += 1

    return {
        "etalon_requirements": len(etalon),
        "extracted_candidates": len(extracted),
        "matched": len(matched_pairs),
        "recall": round(len(matched_pairs) / len(etalon), 3) if etalon else 0,
        "precision": round(len(matched_pairs) / len(extracted), 3) if extracted else 0,
        "code_mismatch_among_matched": type_mismatch,
        "matched_via_recommendations": routed_to_recommendations,
        "missed": missed,
        "unmatched_extracted": remaining,
        "pairs": [
            {"etalon_quote": et["quote"][:150], "types": et["types"],
             "our_code": item["code"], "our_kind": item["kind"],
             "score": round(score, 3)}
            for et, item, score in matched_pairs
        ],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Сравнение извлечения с эталоном")
    parser.add_argument("extraction", help="файл извлечения (обёртка)")
    parser.add_argument("--etalon", default="for project/вкр_3_работы.xlsx")
    parser.add_argument("--source", required=True, choices=sorted(SOURCE_KEYS))
    parser.add_argument("--threshold", type=float, default=0.55)
    args = parser.parse_args()

    etalon = load_etalon(Path(args.etalon), SOURCE_KEYS[args.source])
    extracted = load_extraction(Path(args.extraction))
    result = compare(etalon, extracted, args.threshold)

    print(f"Эталон ({args.source}): {result['etalon_requirements']} требований, "
          f"выдача: {result['extracted_candidates']} кандидатов")
    print(f"Совпало: {result['matched']}")
    print(f"RECALL (найдено эталона):    {result['recall']:.1%}")
    print(f"PRECISION (наша выдача):     {result['precision']:.1%}")
    print(f"Код не в типах: {result['code_mismatch_among_matched']} "
          f"из {result['matched']} совпавших")

    out = Path("methodics check") / f"benchmark_{args.source}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Детали (пропущенное и лишнее): {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
