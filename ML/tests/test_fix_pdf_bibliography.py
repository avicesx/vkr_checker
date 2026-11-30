# -*- coding: utf-8 -*-
"""
Тесты временного фикса библиографии pdf_only-разбора (fix_pdf_bibliography.py).
"""
import json

import pytest

from fix_pdf_bibliography import rebuild_bibliography


def _doc(block_texts, role="bibliography", title="СПИСОК ИСПОЛЬЗОВАННЫХ ИСТОЧНИКОВ"):
    blocks = [
        {
            "block_id": f"p_{i:05d}",
            "block_type": "paragraph",
            "container_type": "body",
            "text_visible": text,
        }
        for i, text in enumerate(block_texts, 1)
    ]
    return {
        "parse_mode": "pdf_only",
        "blocks": blocks,
        "document_tree": [
            {
                "node_id": "node_bib",
                "semantic_role": role,
                "title": title,
                "direct_block_ids": [b["block_id"] for b in blocks],
                "children": [],
            }
        ],
        "cross_ref_index": {
            "bibliography": [],
            "mentions": [
                {
                    "mention_id": "men_001",
                    "ref_type": "bibliography",
                    "extracted_targets": ["1"],
                    "resolved_entity_ids": [],
                },
            ],
        },
    }


def test_rebuild_splits_numbered_entries():
    doc = _doc([
        "1. Иванов И.И. Первая книга. – М.: Наука, 2020. 100 с.",
        "2. Петров П.П. Вторая книга [Электронный ресурс]: https://example.com "
        "(дата обращения: 01.02.2023).",
    ])
    stats = rebuild_bibliography(doc)
    entries = doc["cross_ref_index"]["bibliography"]
    assert stats["entries"] == 2
    assert entries[0]["order_index"] == 1
    assert entries[0]["year_extracted"] == 2020
    assert entries[1]["detected_category"] == "electronic_resource"
    assert entries[1]["urls"] == ["https://example.com"]
    assert entries[1]["access_date_raw"] == "01.02.2023"
    # упоминание разрешилось в запись
    assert doc["cross_ref_index"]["mentions"][0]["resolved_entity_ids"] == ["bib_001"]
    assert entries[0]["is_cited_in_text"] is True
    assert entries[0]["first_citation_appearance_rank"] == 1


def test_rebuild_accepts_number_without_dot_and_sequence_guard():
    doc = _doc([
        "1  Автор А.А. Книга без точки. – СПб., 2019.",
        "2  Автор Б.Б. Ещё книга. – М., 2021.",
        "6. С. 170.",  # продолжение первой записи, а не запись № 6
    ])
    stats = rebuild_bibliography(doc)
    entries = doc["cross_ref_index"]["bibliography"]
    assert stats["entries"] == 2
    # «6. С. 170.» идёт после записи № 2 и продолжает её, а не становится № 6
    assert "С. 170." in entries[1]["raw_text"]


def test_rebuild_without_bibliography_node_fails():
    doc = _doc(["1. Текст."], role="main_chapter")
    with pytest.raises(ValueError, match="bibliography"):
        rebuild_bibliography(doc)


def test_cli_skips_non_pdf_documents(tmp_path, monkeypatch, capsys):
    from fix_pdf_bibliography import main
    doc_path = tmp_path / "doc.json"
    doc_path.write_text(json.dumps({"parse_mode": "docx_only"}), encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["fix_pdf_bibliography.py", str(doc_path)])
    assert main() == 0
    assert "пропускаю" in capsys.readouterr().out
