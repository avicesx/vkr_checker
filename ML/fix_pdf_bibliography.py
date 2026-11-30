from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

ENTRY_START = re.compile(r"^\s*(\d{1,3})(?:[\.\)]\s*|\s{1,4})")
YEAR = re.compile(r"\b(19\d{2}|20\d{2})\b")
URL = re.compile(r"https?://\S+", re.IGNORECASE)
ISBN = re.compile(r"\b(?:ISBN|ISSN)\b[\s:‑-]*([\d-]{8,})", re.IGNORECASE)
ACCESS_DATE = re.compile(r"дата\s+обращения[:\s]*([0-9]{1,2}[.\-/][0-9]{1,2}[.\-/][0-9]{2,4})", re.IGNORECASE)
DOT_DASH = re.compile(r"\.\s*[—–-]\s*")
TEXT_TYPE = re.compile(r"\[(текст|электронный\s+ресурс|видео|аудио)\]", re.IGNORECASE)

CATEGORY_PATTERNS = [
    ("dissertation_autoref", re.compile(r"\b(дис\.|диссертац|автореф\.)", re.IGNORECASE)),
    ("electronic_resource", re.compile(r"\[электронный\s+ресурс\]", re.IGNORECASE)),
    ("standard_gost", re.compile(r"ГОСТ\s", )),
    ("normative_act_law", re.compile(r"\b(федеральный\s+закон|закон\s+РФ|приказ|постановление)\b", re.IGNORECASE)),
    ("patent", re.compile(r"\b(патент|заявка)\b", re.IGNORECASE)),
    ("journal_article", re.compile(r"\b(журнал|известия|вестник)\b", re.IGNORECASE)),
]


def _detect_category(text: str) -> str:
    for category, pattern in CATEGORY_PATTERNS:
        if pattern.search(text):
            return category
    return "unknown"


def _build_entry(order_index: int, block_id: str, number: str, text: str) -> Dict[str, Any]:
    urls = URL.findall(text)
    year_match = YEAR.findall(text)
    return {
        "bib_id": f"bib_{order_index:03d}",
        "block_id": block_id,
        "order_index": order_index,
        "raw_number_prefix": number,
        "raw_text": text.strip(),
        "detected_category": _detect_category(text),
        "has_slash_responsibility": " / " in text,
        "has_double_slash_source": "//" in text,
        "dot_dash_count": len(DOT_DASH.findall(text)),
        "year_extracted": int(year_match[0]) if year_match else None,
        "pages_extracted": None,
        "isbn_or_issn": ISBN.search(text).group(1) if ISBN.search(text) else None,
        "urls": urls,
        "access_date_raw": ACCESS_DATE.search(text).group(1) if ACCESS_DATE.search(text) else None,
        "has_text_type_designation": bool(TEXT_TYPE.search(text)),
        "is_cited_in_text": False,
        "first_citation_appearance_rank": None,
        "citation_mention_ids": [],
    }


def rebuild_bibliography(doc: Dict[str, Any]) -> Dict[str, Any]:
    """Пересобирает cross_ref_index.bibliography из блоков раздела. Возвращает статистику."""
    blocks = {b.get("block_id"): b for b in doc.get("blocks") or []}
    bib_node = next(
        (n for n in doc.get("document_tree") or [] if n.get("semantic_role") == "bibliography"),
        None,
    )
    if bib_node is None:
        raise ValueError("Раздел bibliography не найден в document_tree")

    block_ids: List[str] = list(bib_node.get("direct_block_ids") or [])
    for child in bib_node.get("children") or []:
        block_ids.extend(child.get("direct_block_ids") or [])

    entries: List[Dict[str, Any]] = []
    for block_id in block_ids:
        block = blocks.get(block_id)
        if not block:
            continue
        text = (block.get("text_visible") or block.get("text_raw") or "").strip()
        if not text:
            continue
        match = ENTRY_START.match(text)
        expected = len(entries) + 1
        number: Optional[int] = None
        if match:
            candidate = int(match.group(1))
            # Страж последовательности: «6. С. 170.» в середине списка не
            # может быть записью № 6, если мы ждём № 2, — это продолжение.
            if candidate == expected or (not entries and candidate <= 3):
                number = candidate
        if number is not None:
            entries.append(_build_entry(
                expected, block_id, match.group(0).strip()[:8], text
            ))
        elif entries:
            # продолжение предыдущей записи (перенос)
            entries[-1]["raw_text"] += " " + text
        # блок без нумерации и без предыдущей записи — не запись списка

    if not entries:
        raise ValueError("Записи библиографии не найдены в блоках раздела")

    # Разрешение упоминаний по номерам записей
    by_number = {
        str(entry["order_index"]): entry for entry in entries
    }
    mentions = (doc.get("cross_ref_index") or {}).get("mentions") or []
    mentioned_numbers: List[str] = []
    for mention in mentions:
        if mention.get("ref_type") != "bibliography":
            continue
        mention["resolved_entity_ids"] = []
        for target in mention.get("extracted_targets") or []:
            entry = by_number.get(str(target))
            if entry is None:
                continue
            entry["is_cited_in_text"] = True
            entry["citation_mention_ids"].append(mention.get("mention_id"))
            mention["resolved_entity_ids"].append(entry["bib_id"])
        if mention.get("resolved_entity_ids"):
            mentioned_numbers.extend(mention.get("extracted_targets") or [])

    rank = 0
    seen_ranks = set()
    for number in mentioned_numbers:
        if number in seen_ranks:
            continue
        seen_ranks.add(number)
        rank += 1
        entry = by_number.get(str(number))
        if entry is not None and entry["first_citation_appearance_rank"] is None:
            entry["first_citation_appearance_rank"] = rank

    doc.setdefault("cross_ref_index", {})["bibliography"] = entries
    return {
        "entries": len(entries),
        "cited_entries": sum(1 for e in entries if e["is_cited_in_text"]),
        "resolved_mentions": sum(1 for m in mentions if m.get("resolved_entity_ids")),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Пересборка библиографии pdf_only-разбора")
    parser.add_argument("document", help="распарсенный JSON (правится на месте или через -o)")
    parser.add_argument("--output", "-o", help="куда записать результат (по умолчанию на место)")
    args = parser.parse_args()

    path = Path(args.document)
    doc = json.loads(path.read_text(encoding="utf-8"))
    if doc.get("parse_mode") != "pdf_only":
        print(f"[INFO] parse_mode={doc.get('parse_mode')} — фикс предназначен для pdf_only, пропускаю.")
        return 0

    before = len((doc.get("cross_ref_index") or {}).get("bibliography") or [])
    stats = rebuild_bibliography(doc)
    output_path = Path(args.output) if args.output else path
    output_path.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Библиография: {before} -> {stats['entries']} записей "
          f"({stats['cited_entries']} цитируются, {stats['resolved_mentions']} упоминаний разрешено)")
    print(f"Сохранено: {output_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
