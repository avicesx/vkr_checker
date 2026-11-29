"""Обход OOXML-структуры DOCX: прозрачное раскрытие контейнеров-обёрток.

Word и LibreOffice заворачивают абзацы, строки и ячейки таблиц в служебные
контейнеры: w:sdt/w:sdtContent (элементы управления содержимым), w:customXml,
w:smartTag, w:ins, w:moveTo и mc:AlternateContent. Прямой перебор детей узла
теряет такие блоки целиком — например, автооглавление в w:sdt или строку
таблицы, обёрнутую в w:sdt. Модуль даёт единый набор генераторов, которые
проходят по детям узла и возвращают только интересующие элементы, разворачивая
обёртки на лету.

Модуль не разбирает содержимое: он определяет порядок узлов и номера колонок
сетки таблицы. Им пользуются фаза 3 конвейера (pipeline.py) и разбор таблиц
(table_parser.py), чтобы одинаково видеть структуру документа.
"""
from __future__ import annotations

from typing import Iterator, Optional, Sequence, Tuple
from lxml import etree

from .style_resolver import NS, safe_int, w_attr

# Контейнеры, которые встречаются вокруг строк и ячеек таблиц. В w:body те же
# обёртки не разворачиваются: там допустимы только w:sdt и mc:AlternateContent,
# и сохранение этого различия удерживает разбор документа прежним.
_TABLE_WRAPPERS = ("customXml", "smartTag", "ins", "moveTo")


def _iter_unwrapped(
    parent: etree._Element,
    allowed_local_names: Tuple[str, ...],
    wrappers: Tuple[str, ...],
) -> Iterator[etree._Element]:
    """Итерирует детей parent, разворачивая контейнеры-обёртки.

    Элементы с именем из allowed_local_names возвращаются как есть; w:sdt и
    mc:AlternateContent раскрываются всегда, остальные обёртки — только если
    перечислены в wrappers. У mc:AlternateContent берется первая ветка
    mc:Choice, а при её отсутствии — mc:Fallback.
    """
    for child in parent:
        if not isinstance(child.tag, str):
            continue
        local = etree.QName(child).localname
        if local in allowed_local_names:
            yield child
        elif local == "sdt":
            sdt_content = child.find("w:sdtContent", namespaces=NS)
            if sdt_content is not None:
                yield from _iter_unwrapped(sdt_content, allowed_local_names, wrappers)
        elif local in wrappers:
            yield from _iter_unwrapped(child, allowed_local_names, wrappers)
        elif local == "AlternateContent":
            for branch in child:
                if isinstance(branch.tag, str) and etree.QName(branch).localname in (
                    "Choice",
                    "Fallback",
                ):
                    yield from _iter_unwrapped(branch, allowed_local_names, wrappers)
                    break


def iter_body_nodes(
    body: etree._Element, start: Optional[int] = None, stop: Optional[int] = None
) -> Iterator[etree._Element]:
    """Итерирует абзацы w:p и таблицы w:tbl верхнего уровня w:body.

    Прозрачно раскрывает w:sdt/w:sdtContent (например, вокруг автооглавления) и
    mc:AlternateContent. Параметры start/stop задают срез детей w:body по
    индексам (stop не включается): фаза 3 конвейера идёт по секциям, границы
    которых заданы индексами детей w:body и включают w:sectPr.
    """
    nodes: Sequence[etree._Element] = list(body)[start:stop]
    yield from _iter_unwrapped(nodes, ("p", "tbl"), ())


def iter_table_rows(tbl: etree._Element) -> Iterator[etree._Element]:
    """Итерирует строки w:tr таблицы в порядке документа.

    Разворачивает w:sdt, w:customXml, w:smartTag, w:ins, w:moveTo и
    mc:AlternateContent вокруг строк: без этого прямой поиск w:tr терял строки,
    обёрнутые Word и LibreOffice.
    """
    yield from _iter_unwrapped(tbl, ("tr",), _TABLE_WRAPPERS)


def iter_table_cells(row: etree._Element) -> Iterator[etree._Element]:
    """Итерирует ячейки w:tc строки в порядке документа, разворачивая обёртки."""
    yield from _iter_unwrapped(row, ("tc",), _TABLE_WRAPPERS)


def iter_cell_children(tc: etree._Element) -> Iterator[etree._Element]:
    """Итерирует абзацы w:p и вложенные таблицы w:tbl ячейки в порядке документа.

    Обёртки вокруг содержимого ячейки раскрываются так же, как вокруг строк.
    """
    yield from _iter_unwrapped(tc, ("p", "tbl"), _TABLE_WRAPPERS)


def grid_before(row: etree._Element) -> int:
    """Число пустых колонок сетки перед первой ячейкой строки (w:gridBefore)."""
    tr_pr = row.find("w:trPr", namespaces=NS)
    if tr_pr is None:
        return 0
    gb_el = tr_pr.find("w:gridBefore", namespaces=NS)
    if gb_el is None or w_attr(gb_el, "val") is None:
        return 0
    return max(0, safe_int(w_attr(gb_el, "val"), 0) or 0)


def grid_span(tc: etree._Element) -> int:
    """Число колонок сетки, покрытых ячейкой (w:gridSpan, минимум 1)."""
    tc_pr = tc.find("w:tcPr", namespaces=NS)
    if tc_pr is None:
        return 1
    gs_el = tc_pr.find("w:gridSpan", namespaces=NS)
    if gs_el is None or w_attr(gs_el, "val") is None:
        return 1
    return max(1, safe_int(w_attr(gs_el, "val"), 1) or 1)


def grid_columns(row: etree._Element, max_cols: int) -> Iterator[Tuple[int, etree._Element]]:
    """Пары (колонка сетки, w:tc) по порядку с учётом w:gridSpan.

    Курсор начинается после w:gridBefore и сдвигается на ширину каждой ячейки —
    так же, как table_parser считает cell_id = tbl_NNNN_r{r}_c{колонка}.
    Ячейки, начинающиеся за пределами max_cols (оценки ширины таблицы), не
    возвращаются.
    """
    col = grid_before(row)
    for tc in iter_table_cells(row):
        if col >= max_cols:
            break
        yield col, tc
        col += grid_span(tc)
