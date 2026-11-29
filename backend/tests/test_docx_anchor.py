"""Обход OOXML-обёрток DOCX: w:sdt, mc:AlternateContent и сетка таблицы.

Word и LibreOffice заворачивают абзацы, строки и ячейки в служебные
контейнеры, поэтому прямой перебор детей узла теряет блоки. Тесты фиксируют
поведение генераторов anchor.py: раскрытие обёрток, порядок узлов и номера
колонок сетки с учётом w:gridBefore и w:gridSpan.
"""
from __future__ import annotations

from lxml import etree

from parser.docx.anchor import (
    grid_before,
    grid_columns,
    grid_span,
    iter_body_nodes,
    iter_cell_children,
    iter_table_cells,
    iter_table_rows,
)

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
MC_NS = "http://schemas.openxmlformats.org/markup-compatibility/2006"
NSMAP = {"w": W_NS, "mc": MC_NS}


def _fragment(xml: str) -> etree._Element:
    """Разбирает один элемент, подставив объявления пространств имён w и mc."""
    wrapper = etree.fromstring(
        f'<root xmlns:w="{W_NS}" xmlns:mc="{MC_NS}">{xml}</root>'.encode("utf-8")
    )
    children = list(wrapper)
    assert len(children) == 1, "ожидался ровно один элемент"
    return children[0]


def _text(element: etree._Element) -> str:
    """Видимый текст элемента без служебных узлов."""
    return "".join(element.itertext()).strip()


def _local_names(elements) -> list[str]:
    return [etree.QName(element).localname for element in elements]


def test_body_unwraps_sdt_alternate_content_and_keeps_empty_paragraph() -> None:
    body = _fragment(
        "<w:body>"
        "<w:p><w:r><w:t>первый</w:t></w:r></w:p>"
        "<w:sdt><w:sdtContent>"
        "<w:p><w:r><w:t>оглавление</w:t></w:r></w:p>"
        "</w:sdtContent></w:sdt>"
        "<w:tbl><w:tr><w:tc><w:p/></w:tc></w:tr></w:tbl>"
        '<mc:AlternateContent><mc:Choice Requires="wps">'
        "<w:p><w:r><w:t>выбор</w:t></w:r></w:p>"
        "</mc:Choice><mc:Fallback>"
        "<w:p><w:r><w:t>резерв</w:t></w:r></w:p>"
        "</mc:Fallback></mc:AlternateContent>"
        "<w:p/>"
        "</w:body>"
    )

    nodes = list(iter_body_nodes(body))

    assert _local_names(nodes) == ["p", "p", "tbl", "p", "p"]
    assert [_text(node) for node in nodes] == ["первый", "оглавление", "", "выбор", ""]


def test_body_slice_matches_section_bounds() -> None:
    body = _fragment(
        "<w:body>"
        "<w:p><w:r><w:t>a</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>b</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>c</w:t></w:r></w:p>"
        "<w:sectPr/>"
        "</w:body>"
    )

    assert [_text(node) for node in iter_body_nodes(body, 1, 3)] == ["b", "c"]


def test_body_ignores_wrappers_that_are_not_unwrapped_at_top_level() -> None:
    # В w:body фаза 3 традиционно раскрывает только w:sdt и mc:AlternateContent;
    # w:customXml там не ожидается, и сохранение этого поведения важно для паритета.
    body = _fragment(
        "<w:body><w:customXml>"
        "<w:p><w:r><w:t>скрытый</w:t></w:r></w:p>"
        "</w:customXml></w:body>"
    )

    assert list(iter_body_nodes(body)) == []


def test_table_rows_unwrap_sdt_and_custom_xml() -> None:
    tbl = _fragment(
        "<w:tbl>"
        "<w:sdt><w:sdtContent><w:tr><w:tc><w:p/>"
        "</w:tc></w:tr></w:sdtContent></w:sdt>"
        "<w:customXml><w:tr><w:tc><w:p/>"
        "</w:tc></w:tr></w:customXml>"
        "</w:tbl>"
    )

    rows = list(iter_table_rows(tbl))

    assert len(rows) == 2
    assert all(_local_names(iter_table_cells(row)) == ["tc"] for row in rows)


def test_grid_columns_skip_grid_before_and_cover_grid_span() -> None:
    row = _fragment(
        "<w:tr>"
        '<w:trPr><w:gridBefore w:val="1"/></w:trPr>'
        '<w:tc><w:tcPr><w:gridSpan w:val="2"/></w:tcPr><w:p/></w:tc>'
        "<w:tc><w:p/></w:tc>"
        "</w:tr>"
    )

    assert grid_before(row) == 1
    columns = list(grid_columns(row, 10))

    assert [column for column, _ in columns] == [1, 3]
    assert [grid_span(cell) for _, cell in columns] == [2, 1]


def test_grid_columns_of_row_without_cells_is_empty() -> None:
    row = _fragment("<w:tr/>")

    assert grid_before(row) == 0
    assert list(grid_columns(row, 5)) == []


def test_cell_children_keep_paragraphs_and_nested_table_in_order() -> None:
    cell = _fragment(
        "<w:tc>"
        "<w:p><w:r><w:t>до</w:t></w:r></w:p>"
        "<w:sdt><w:sdtContent>"
        "<w:p><w:r><w:t>внутри</w:t></w:r></w:p>"
        "</w:sdtContent></w:sdt>"
        "<w:tbl><w:tr><w:tc>"
        "<w:p><w:r><w:t>вложенная</w:t></w:r></w:p>"
        "</w:tc></w:tr></w:tbl>"
        "</w:tc>"
    )

    children = list(iter_cell_children(cell))

    assert _local_names(children) == ["p", "p", "tbl"]
    assert [_text(child) for child in children] == ["до", "внутри", "вложенная"]
