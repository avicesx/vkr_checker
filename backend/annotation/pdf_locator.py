"""Локатор адресов PDF: ``block_id`` → прямоугольники на страницах документа.

Парсер PDF хранит геометрию блоков в миллиметрах (``pdf_x_left_mm``,
``pdf_y_top_mm``, ``pdf_x_right_mm``, ``pdf_y_bottom_mm``), а PyMuPDF работает в
пунктах (1/72 дюйма), поэтому основная работа локатора — перевод единиц и
обрезка по mediabox. Сверх этого есть три нетривиальных случая:

* абзац, разорванный между страницами: у блока есть координаты только на
  странице начала, поэтому продолжение достраивается по текстовым строкам
  страницы-продолжения (``pdf_lines_count_on_end_page`` задаёт, сколько строк
  принадлежит абзацу);
* оглавление: у ``TocContainerBlock`` координат нет вовсе, а находки адресуются
  к отдельным записям (``toc_0001_e004``), поэтому строка ищется по текстовому
  слою страниц оглавления;
* ячейка таблицы: адрес ``tbl_0001_r0c1`` наследует прямоугольник ячейки, строки
  или всей таблицы — что найдётся точнее.

Локатор сам не решает судьбу находки: ``rects_for`` отдаёт пустой список,
если видимого адреса нет, а ``resolver`` различает «адреса нет в разборе» и
«адрес есть, но прямоугольника нет» — решение принимает
``annotation.grouping``.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import pymupdf

from .models import (
    REASON_NO_BLOCK_ID,
    REASON_UNRESOLVED_ADDRESS,
    UnplacedFinding,
    block_id_of,
    code_of,
    message_of,
    page_of,
    text_value,
)

__all__ = ["MM_TO_PT", "PdfLocator", "mm_to_pt", "rect_from_mm"]


#: Один миллиметр в пунктах типографской системы PyMuPDF.
MM_TO_PT = 72.0 / 25.4

#: Прямоугольник меньше этого размера (в пунктах) считается пустым: аннотация
#: на нём либо не видна, либо не создаётся вовсе.
_MIN_SIZE_PT = 0.8

_CELL_ID = re.compile(r"^(?P<table>tbl_\d+)_r(?P<row>\d+)c(?P<col>\d+)$")
_TOC_ENTRY_ID = re.compile(r"^(?P<container>toc_\d+)_e(?P<index>\d+)$")
_DOT_LEADER = re.compile(r"[.·•…]{3,}")
_WORD = re.compile(r"\w+", re.UNICODE)
_PAGE_NUMBER_ONLY = re.compile(r"^[\s\-–—\d]+$")
#: Сколько строк текста может занимать перенесённая запись оглавления.
_MAX_TOC_WRAP_LINES = 3


def mm_to_pt(value: Any) -> float:
    """Переводит миллиметры в пункты; нечисловое значение даёт ``0.0``."""
    try:
        return float(value) * MM_TO_PT
    except (TypeError, ValueError):
        return 0.0


def rect_from_mm(
    left: Any,
    top: Any,
    right: Any,
    bottom: Any,
) -> Optional[pymupdf.Rect]:
    """Прямоугольник из миллиметров: ``None``, если координат нет или он пуст.

    Порядок сторон нормализуется: парсер вправе отдать ``left > right``, если
    блок собран из строк, идущих справа налево.
    """
    if left is None or top is None or right is None or bottom is None:
        return None
    x0, x1 = sorted((mm_to_pt(left), mm_to_pt(right)))
    y0, y1 = sorted((mm_to_pt(top), mm_to_pt(bottom)))
    if x1 - x0 < _MIN_SIZE_PT or y1 - y0 < _MIN_SIZE_PT:
        return None
    return pymupdf.Rect(x0, y0, x1, y1)


def _union(rects: Sequence[pymupdf.Rect]) -> Optional[pymupdf.Rect]:
    """Объединение прямоугольников; ``None`` для пустой последовательности."""
    if not rects:
        return None
    x0 = min(rect.x0 for rect in rects)
    y0 = min(rect.y0 for rect in rects)
    x1 = max(rect.x1 for rect in rects)
    y1 = max(rect.y1 for rect in rects)
    return pymupdf.Rect(x0, y0, x1, y1)


def _normalized_words(text: Any) -> List[str]:
    """Слова текста в нижнем регистре — для поиска записи оглавления."""
    value = unicodedata.normalize("NFKC", text_value(text)).casefold()
    return _WORD.findall(value)


def _contains_words(haystack: Sequence[str], needle: Sequence[str]) -> bool:
    """True, если ``needle`` встречается в ``haystack`` подряд."""
    if not needle or len(needle) > len(haystack):
        return False
    first = needle[0]
    for start in range(len(haystack) - len(needle) + 1):
        if haystack[start] != first:
            continue
        if list(haystack[start : start + len(needle)]) == list(needle):
            return True
    return False


class PdfLocator:
    """Сопоставляет ``block_id`` из находок с прямоугольниками PyMuPDF.

    :param parsed: ``ParsedDocument`` (или совместимый объект с ``blocks``);
        из него берутся координаты блоков и записи оглавления.
    :param document: открытый ``pymupdf.Document`` — нужен для обрезки по
        реальным страницам, поиска строк оглавления и достройки продолжений.
        Без него локатор работает только по координатам парсера.
    """

    def __init__(self, parsed: Any, document: Any = None) -> None:
        self._document_model = _document_of(parsed)
        self._pdf = document
        self._blocks: Dict[str, Any] = {}
        self._toc_containers: Dict[str, Any] = {}
        self._toc_entries: Dict[str, Tuple[Any, Any]] = {}
        self._lines_cache: Dict[int, List[Tuple[pymupdf.Rect, str]]] = {}
        self._cache: Dict[str, List[Tuple[int, pymupdf.Rect]]] = {}
        self._highlight_cache: Dict[str, List[Tuple[int, pymupdf.Rect]]] = {}
        self._page_boxes: Dict[int, pymupdf.Rect] = {}
        self._index_blocks()

    # ------------------------------------------------------------------
    # Индексация разбора
    # ------------------------------------------------------------------
    def _index_blocks(self) -> None:
        """Собирает плоский индекс блоков и записей оглавления."""
        for block in getattr(self._document_model, "blocks", None) or []:
            block_id = text_value(getattr(block, "block_id", "")).strip()
            if not block_id:
                continue
            self._blocks[block_id] = block
            if getattr(block, "block_type", "") == "toc_block":
                self._toc_containers[block_id] = block
                for entry in getattr(block, "entries", None) or []:
                    entry_id = text_value(getattr(entry, "block_id", "")).strip()
                    if entry_id:
                        self._toc_entries[entry_id] = (block, entry)

    @property
    def document_model(self) -> Any:
        """Разбор, по которому построен локатор."""
        return self._document_model

    @property
    def blocks(self) -> Dict[str, Any]:
        """Индекс блоков разбора: ``block_id`` → блок."""
        return dict(self._blocks)

    @property
    def page_count(self) -> int:
        """Число страниц: из PDF, иначе из разбора."""
        if self._pdf is not None:
            return int(self._pdf.page_count)
        page_count = getattr(self._document_model, "page_count", None)
        total = getattr(page_count, "total_pages", None)
        if total is None and isinstance(page_count, dict):
            total = page_count.get("total_pages")
        if total is not None:
            return int(total)
        if self._page_boxes:
            return max(self._page_boxes) + 1
        indexes = [
            index
            for index in (self._page_index(block) for block in self._blocks.values())
            if index is not None
        ]
        return max(indexes) + 1 if indexes else 0

    # ------------------------------------------------------------------
    # Публичный интерфейс
    # ------------------------------------------------------------------
    def resolver(self) -> Any:
        """Резолвер для ``annotation.grouping.group_violations``.

        Возвращает прямоугольники адреса, ``[]`` — если адрес в разборе есть, но
        видимого прямоугольника у него нет (ядро считает такой адрес разрешённым,
        а писатель относит находку к ``empty_anchor``), и ``None`` — если адреса
        в разборе нет вовсе.
        """

        def resolve(block_id: Any) -> Optional[List[Tuple[int, pymupdf.Rect]]]:
            """Прямоугольники адреса по контракту ядра группировки."""
            rects = self.rects_for(block_id)
            if rects:
                return rects
            return [] if self.has_address(block_id) else None

        return resolve

    def has_address(self, block_id: Any) -> bool:
        """Есть ли такой адрес в разборе (даже без видимых прямоугольников)."""
        key = text_value(block_id).strip()
        if not key:
            return False
        if key in self._blocks or key in self._toc_entries:
            return True
        cell_match = _CELL_ID.match(key)
        if cell_match:
            return cell_match.group("table") in self._blocks
        base, _, suffix = key.partition(":")
        return bool(suffix) and base in self._blocks

    def rects_for(self, block_id: Any) -> List[Tuple[int, pymupdf.Rect]]:
        """Прямоугольники адреса: список ``(индекс_страницы, Rect)``.

        Индекс страницы нулевой, как в PyMuPDF. Пустой список означает, что
        адреса нет в разборе (или у блока нет координат).
        """
        key = text_value(block_id).strip()
        if not key:
            return []
        cached = self._cache.get(key)
        if cached is not None:
            return list(cached)
        rects = self._rects_for(key)
        self._cache[key] = rects
        return list(rects)

    def highlight_rects_for(self, block_id: Any) -> List[Tuple[int, pymupdf.Rect]]:
        """Полосы подсветки адреса: по одной на каждую строку текста.

        PyMuPDF превращает каждый переданный прямоугольник в отдельный
        четырёхугольник (quad), а appearance подсветки скругляется тем сильнее,
        чем выше quad. Поэтому один объединённый прямоугольник многострочного
        абзаца даёт «кляксу» на весь абзац и выходит за поля (находка F1
        ревью). Здесь адресный прямоугольник остаётся ориентиром (страница,
        диапазон по ``y``, границы по ``x``), но подсветка режется по строкам
        текстового слоя: полоса берётся по самой строке, поэтому пустые строки
        и межстрочные интервалы не закрашиваются.

        Без текстового слоя или при отсутствии пересекающихся строк
        возвращается адресный прямоугольник — прежнее поведение.
        """
        key = text_value(block_id).strip()
        if not key:
            return []
        cached = self._highlight_cache.get(key)
        if cached is not None:
            return list(cached)
        strips: List[Tuple[int, pymupdf.Rect]] = []
        for page_index, rect in self.rects_for(key):
            strips.extend(
                (page_index, strip) for strip in self._line_strips(page_index, rect)
            )
        result = _dedupe(strips) if strips else []
        self._highlight_cache[key] = result
        return list(result)

    def _line_strips(
        self, page_index: int, rect: pymupdf.Rect
    ) -> List[pymupdf.Rect]:
        """Строки текста внутри адресного прямоугольника ``rect``.

        Строка считается адресованной, если она перекрывает прямоугольник по
        высоте хотя бы наполовину: так в подсветку не попадают соседние строки,
        задетые границей координат парсера. По горизонтали полоса обрезается
        границами адреса, по вертикали остаётся высотой самой строки.
        """
        if rect.is_empty:
            return []
        strips: List[pymupdf.Rect] = []
        for line_rect, _text in self._page_lines(page_index):
            height = line_rect.height
            if height <= 0:
                continue
            overlap = min(line_rect.y1, rect.y1) - max(line_rect.y0, rect.y0)
            if overlap < 0.5 * height:
                continue
            left = max(line_rect.x0, rect.x0)
            right = min(line_rect.x1, rect.x1)
            if right - left < 1.0:
                continue
            strip = self._clip(
                page_index, pymupdf.Rect(left, line_rect.y0, right, line_rect.y1)
            )
            if strip is not None:
                strips.append(strip)
        strips.sort(key=lambda item: (item.y0, item.x0))
        return strips

    def resolve(
        self, violations: Iterable[Any]
    ) -> Tuple[Dict[str, List[Tuple[int, pymupdf.Rect]]], List[UnplacedFinding]]:
        """Раскладывает находки на адресуемые и ``unplaced``.

        Возвращает ``(anchors, unplaced)``: словарь «адрес → прямоугольники» для
        всех находок, у которых адрес разрешился, и записи сводки для остальных.
        Порядок находок сохраняется.
        """
        anchors: Dict[str, List[Tuple[int, pymupdf.Rect]]] = {}
        unplaced: List[UnplacedFinding] = []
        for violation in violations:
            block_id = block_id_of(violation)
            if not block_id:
                unplaced.append(
                    UnplacedFinding(
                        code=code_of(violation),
                        message=message_of(violation),
                        page=page_of(violation),
                        reason=REASON_NO_BLOCK_ID,
                    )
                )
                continue
            rects = self.rects_for(block_id)
            if not rects:
                unplaced.append(
                    UnplacedFinding(
                        code=code_of(violation),
                        message=message_of(violation),
                        page=page_of(violation),
                        reason=REASON_UNRESOLVED_ADDRESS,
                    )
                )
                continue
            anchors.setdefault(block_id, rects)
        return anchors, unplaced

    # ------------------------------------------------------------------
    # Геометрия страниц
    # ------------------------------------------------------------------
    def page_box(self, page_index: int) -> Optional[pymupdf.Rect]:
        """Прямоугольник страницы в пунктах (кэшируется)."""
        box = self._page_boxes.get(page_index)
        if box is not None:
            return box
        box = self._load_page_box(page_index)
        if box is not None:
            self._page_boxes[page_index] = box
        return box

    def _load_page_box(self, page_index: int) -> Optional[pymupdf.Rect]:
        if self._pdf is not None and 0 <= page_index < self._pdf.page_count:
            return pymupdf.Rect(self._pdf[page_index].rect)
        widths = _audit_pages(self._document_model)
        if page_index in widths:
            width_mm, height_mm = widths[page_index]
            return pymupdf.Rect(0.0, 0.0, mm_to_pt(width_mm), mm_to_pt(height_mm))
        return None

    def _clip(self, page_index: int, rect: pymupdf.Rect) -> Optional[pymupdf.Rect]:
        """Обрезает прямоугольник по странице и отбрасывает невидимые остатки."""
        if rect.is_empty:
            return None
        box = self.page_box(page_index)
        clipped = rect if box is None else (rect & box)
        if clipped is None or clipped.is_empty:
            return None
        if clipped.width < _MIN_SIZE_PT or clipped.height < _MIN_SIZE_PT:
            return None
        return clipped

    # ------------------------------------------------------------------
    # Разбор адреса
    # ------------------------------------------------------------------
    def _rects_for(self, block_id: str) -> List[Tuple[int, pymupdf.Rect]]:
        """Строит прямоугольники адреса без кэша."""
        block = self._blocks.get(block_id)
        if block is not None:
            return self._block_rects(block)

        cell_match = _CELL_ID.match(block_id)
        if cell_match:
            return self._cell_rects(cell_match)

        entry = self._toc_entries.get(block_id)
        if entry is not None:
            return self._toc_entry_rects(*entry)

        container = self._toc_containers.get(block_id)
        if container is not None:
            return self._toc_container_rects(container)

        base, _, suffix = block_id.partition(":")
        if suffix and base in self._blocks:
            return self._block_rects(self._blocks[base])

        table_match = _TOC_ENTRY_ID.match(block_id)
        if table_match:
            container = self._toc_containers.get(table_match.group("container"))
            if container is not None:
                pages = self._page_range(container)
                return self._page_band(pages[0], pages[1]) if pages else []
        return []

    def _block_rects(self, block: Any) -> List[Tuple[int, pymupdf.Rect]]:
        """Прямоугольники абзаца/таблицы/визуального контейнера по координатам."""
        if getattr(block, "block_type", "") == "toc_block":
            return self._toc_container_rects(block)
        start = self._page_index(block)
        if start is None:
            return []
        rect = rect_from_mm(
            getattr(block, "pdf_x_left_mm", None),
            getattr(block, "pdf_y_top_mm", None),
            getattr(block, "pdf_x_right_mm", None),
            getattr(block, "pdf_y_bottom_mm", None),
        )
        result: List[Tuple[int, pymupdf.Rect]] = []
        if rect is None and getattr(block, "rows", None):
            return self._table_rects(block)
        if rect is not None:
            clipped = self._clip(start, rect)
            if clipped is not None:
                result.append((start, clipped))
        end = self._page_index_end(block)
        if end is not None and end > start:
            result.extend(self._continuation_rects(block, start, end, rect))
        return result

    def _table_rects(self, block: Any) -> List[Tuple[int, pymupdf.Rect]]:
        """Таблица без координат: собирается из строк, иначе считается пустой."""
        rects: List[Tuple[int, pymupdf.Rect]] = []
        for row in getattr(block, "rows", None) or []:
            page = self._page_index(row)
            if page is None:
                continue
            rect = rect_from_mm(
                getattr(row, "pdf_x_left_mm", None),
                getattr(row, "pdf_y_top_mm", None),
                getattr(row, "pdf_x_right_mm", None),
                getattr(row, "pdf_y_bottom_mm", None),
            )
            clipped = self._clip(page, rect) if rect is not None else None
            if clipped is not None:
                rects.append((page, clipped))
        return _dedupe(rects, max_pages=1)

    def _cell_rects(self, match: "re.Match[str]") -> List[Tuple[int, pymupdf.Rect]]:
        """Прямоугольники ячейки: блоки ячейки → строка → вся таблица."""
        table = self._blocks.get(match.group("table"))
        if table is None:
            return []
        row_index = int(match.group("row"))
        column_index = int(match.group("col"))
        row = None
        for candidate in getattr(table, "rows", None) or []:
            if int(getattr(candidate, "row_idx", -1) or 0) == row_index:
                row = candidate
                break
        cell = None
        if row is not None:
            for candidate in getattr(row, "cells", None) or []:
                if int(getattr(candidate, "col_idx", -1) or 0) == column_index:
                    cell = candidate
                    break
        if cell is not None:
            rects = self._cell_block_rects(cell)
            if rects:
                return rects
        if row is not None:
            row_rects = self._block_rects(row)
            if row_rects:
                return row_rects
        return self._block_rects(table)

    def _cell_block_rects(self, cell: Any) -> List[Tuple[int, pymupdf.Rect]]:
        """Объединение прямоугольников абзацев внутри ячейки."""
        rects: List[Tuple[int, pymupdf.Rect]] = []
        for block in getattr(cell, "blocks", None) or []:
            page = self._page_index(block)
            if page is None:
                continue
            rect = rect_from_mm(
                getattr(block, "pdf_x_left_mm", None),
                getattr(block, "pdf_y_top_mm", None),
                getattr(block, "pdf_x_right_mm", None),
                getattr(block, "pdf_y_bottom_mm", None),
            )
            clipped = self._clip(page, rect) if rect is not None else None
            if clipped is not None:
                rects.append((page, clipped))
        return _dedupe(rects, max_pages=1)

    # ------------------------------------------------------------------
    # Продолжение абзаца на следующих страницах
    # ------------------------------------------------------------------
    def _continuation_rects(
        self,
        block: Any,
        start: int,
        end: int,
        base: Optional[pymupdf.Rect],
    ) -> List[Tuple[int, pymupdf.Rect]]:
        """Достраивает прямоугольники абзаца на страницах продолжения.

        У парсера есть только координаты страницы начала, поэтому на странице
        конца берутся первые ``pdf_lines_count_on_end_page`` строк текста в тех
        же горизонтальных границах, а на промежуточных (абзац на три и больше
        страниц) — вся полоса текста в этих границах.
        """
        if end <= start:
            return []
        x_source = base
        if x_source is None:
            x_source = rect_from_mm(
                getattr(block, "pdf_x_left_mm", None),
                getattr(block, "pdf_y_top_mm", None),
                getattr(block, "pdf_x_right_mm", None),
                getattr(block, "pdf_y_bottom_mm", None),
            )
        if x_source is None:
            return []
        line_height = self._line_height(block, x_source)
        start_lines = _lines_count(getattr(block, "pdf_lines_count_on_start_page", None))
        end_lines = _lines_count(getattr(block, "pdf_lines_count_on_end_page", None))
        if end_lines <= 0:
            total = _lines_count(getattr(block, "pdf_total_lines_count", None))
            if total > start_lines:
                end_lines = total - start_lines
        result: List[Tuple[int, pymupdf.Rect]] = []
        for page_index in range(start + 1, end + 1):
            rect = self._continuation_page_rect(
                page_index=page_index,
                last=page_index == end,
                x0=x_source.x0,
                x1=x_source.x1,
                line_height=line_height,
                lines_count=end_lines if page_index == end else 0,
            )
            clipped = self._clip(page_index, rect) if rect is not None else None
            if clipped is not None:
                result.append((page_index, clipped))
        return result

    def _continuation_page_rect(
        self,
        *,
        page_index: int,
        last: bool,
        x0: float,
        x1: float,
        line_height: float,
        lines_count: int,
    ) -> Optional[pymupdf.Rect]:
        """Прямоугольник продолжения на одной странице: по строкам или полосой."""
        box = self.page_box(page_index)
        lines = self._lines_in_column(page_index, x0, x1)
        if not lines:
            # Абзац начался с красной строки: колонка блока уже текста
            # продолжения, а короткая строка может и не пересечь её. Тогда
            # ищем от левого края текста страницы, но левую границу берём у
            # найденных строк, а не у отступа первой строки.
            page_left = self._text_left(page_index)
            if page_left is not None and page_left < x0:
                lines = self._lines_in_column(page_index, page_left, x1)
        if lines:
            chosen = lines[:lines_count] if (last and lines_count > 0) else lines
            union = _union([rect for rect, _ in chosen])
            if union is not None:
                right = max(x1, union.x1)
                return pymupdf.Rect(union.x0, union.y0, right, union.y1)
        if box is None:
            return None
        top = self._text_top(page_index)
        bottom = self._text_bottom(page_index)
        if last:
            height = line_height * max(lines_count, 1)
            return pymupdf.Rect(x0, top, x1, min(top + height, bottom))
        return pymupdf.Rect(x0, top, x1, bottom)

    def _line_height(self, block: Any, base: pymupdf.Rect) -> float:
        """Оценка высоты строки: высота блока, делённая на число строк начала."""
        count = _lines_count(getattr(block, "pdf_lines_count_on_start_page", None))
        if count <= 0:
            count = _lines_count(getattr(block, "pdf_total_lines_count", None))
        if count <= 0:
            return base.height
        return base.height / count

    def _text_left(self, page_index: int) -> Optional[float]:
        """Левый край текста страницы (``None`` без текстового слоя)."""
        lines = self._page_lines(page_index)
        if not lines:
            return None
        return min(rect.x0 for rect, _ in lines)

    def _text_top(self, page_index: int) -> float:
        """Верхняя граница текстовой области страницы."""
        box = self.page_box(page_index)
        lines = self._page_lines(page_index)
        if lines:
            return min(rect.y0 for rect, _ in lines)
        return (box.y0 + 30.0) if box is not None else 0.0

    def _text_bottom(self, page_index: int) -> float:
        """Нижняя граница текстовой области страницы."""
        box = self.page_box(page_index)
        lines = self._page_lines(page_index)
        if lines:
            return max(rect.y1 for rect, _ in lines)
        return (box.y1 - 30.0) if box is not None else 0.0

    # ------------------------------------------------------------------
    # Текстовые строки страницы (для продолжений и оглавления)
    # ------------------------------------------------------------------
    def _page_lines(self, page_index: int) -> List[Tuple[pymupdf.Rect, str]]:
        """Строки текстового слоя страницы: ``(bbox, текст)`` в порядке чтения."""
        cached = self._lines_cache.get(page_index)
        if cached is not None:
            return cached
        lines: List[Tuple[pymupdf.Rect, str]] = []
        if self._pdf is not None and 0 <= page_index < self._pdf.page_count:
            page = self._pdf[page_index]
            for block in page.get_text("dict").get("blocks", []):
                for line in block.get("lines", []):
                    text = "".join(span.get("text", "") for span in line.get("spans", []))
                    if not text.strip():
                        continue
                    lines.append((pymupdf.Rect(line["bbox"]), text))
        self._lines_cache[page_index] = lines
        return lines

    def _lines_in_column(
        self, page_index: int, x0: float, x1: float
    ) -> List[Tuple[pymupdf.Rect, str]]:
        """Строки, пересекающиеся с колонкой ``x0..x1``, сверху вниз.

        Строки-колонтитулы (только цифры) отбрасываются: на странице
        продолжения первым идёт текст абзаца, а не номер страницы.
        """
        box = self.page_box(page_index)
        min_top = (box.y0 + 18.0) if box is not None else 0.0
        result: List[Tuple[pymupdf.Rect, str]] = []
        for rect, text in self._page_lines(page_index):
            if rect.y1 <= min_top:
                continue
            if rect.x1 <= x0 or rect.x0 >= x1:
                continue
            if _PAGE_NUMBER_ONLY.match(text):
                continue
            result.append((rect, text))
        result.sort(key=lambda item: (item[0].y0, item[0].x0))
        return result

    # ------------------------------------------------------------------
    # Оглавление
    # ------------------------------------------------------------------
    def _toc_container_rects(self, container: Any) -> List[Tuple[int, pymupdf.Rect]]:
        """Прямоугольники контейнера оглавления — по всем его записям."""
        rects: List[Tuple[int, pymupdf.Rect]] = []
        for entry in getattr(container, "entries", None) or []:
            rects.extend(self._toc_entry_rects(container, entry))
        return _dedupe(rects)

    def _toc_entry_rects(
        self, container: Any, entry: Any
    ) -> List[Tuple[int, pymupdf.Rect]]:
        """Строки записи оглавления по текстовому слою страниц оглавления.

        Запись может переноситься на две-три строки, а на странице всегда есть
        колонцифра («2»), которая ни одной записи не соответствует. Поэтому
        строка принимается только при реальном совпадении слов заголовка
        (нулевой score отбрасывается), а для перенесённых записей проверяется
        окно соседних строк: подсвечиваются все строки, вместе покрывающие
        заголовок. Если совпадения нет, возвращается пустой список — находка
        уходит в сводку, а не вешается на номер страницы.
        """
        pages = self._page_range(container)
        if not pages:
            return []
        targets = _entry_targets(entry)
        if not targets:
            return []
        best: Optional[Tuple[int, int, List[Tuple[str, pymupdf.Rect]]]] = None
        for page_index in range(pages[0], pages[1] + 1):
            lines = [
                (text, rect)
                for rect, text in self._page_lines(page_index)
                if not _PAGE_NUMBER_ONLY.match(text.strip())
            ]
            for target in targets:
                window = _toc_target_window(lines, target)
                if window is None:
                    continue
                score = len(target)
                if best is None or score > best[0]:
                    best = (score, page_index, window)
        if best is None:
            return []
        page_index = best[1]
        rects = [
            (page_index, clipped)
            for _text, rect in best[2]
            if (clipped := self._clip(page_index, rect)) is not None
        ]
        return _dedupe(rects)

    def _page_range(self, block: Any) -> Optional[Tuple[int, int]]:
        """Диапазон страниц блока (нулевые индексы) или ``None``."""
        start = self._page_index(block)
        if start is None:
            return None
        end = self._page_index_end(block)
        if end is None or end < start:
            end = start
        last = self.page_count - 1
        end = min(end, last) if last >= 0 else end
        return start, end

    def _page_band(self, start: int, end: int) -> List[Tuple[int, pymupdf.Rect]]:
        """Полоса текста по всем страницам диапазона (для контейнеров)."""
        rects: List[Tuple[int, pymupdf.Rect]] = []
        for page_index in range(start, end + 1):
            box = self.page_box(page_index)
            if box is None:
                continue
            top = self._text_top(page_index)
            bottom = self._text_bottom(page_index)
            if bottom - top < _MIN_SIZE_PT:
                continue
            rects.append((page_index, pymupdf.Rect(box.x0 + 20.0, top, box.x1 - 20.0, bottom)))
        return rects

    # ------------------------------------------------------------------
    # Страницы блоков
    # ------------------------------------------------------------------
    def _page_index(self, block: Any) -> Optional[int]:
        """Нулевой индекс страницы начала блока."""
        for attribute in ("page_start_est", "page_end_est"):
            value = getattr(block, attribute, None)
            index = _page_index_of(value)
            if index is not None:
                return index
        return None

    def _page_index_end(self, block: Any) -> Optional[int]:
        """Нулевой индекс страницы конца блока (``None``, если неизвестен)."""
        return _page_index_of(getattr(block, "page_end_est", None))


def _document_of(parsed: Any) -> Any:
    """Достаёт разбор документа из того, что передал писатель."""
    document = getattr(parsed, "document", None)
    if document is not None and getattr(document, "blocks", None) is not None:
        return document
    return parsed


def _page_index_of(value: Any) -> Optional[int]:
    """1-базовая страница парсера → 0-базовый индекс PyMuPDF."""
    if value is None:
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    if number < 1:
        return None
    return number - 1


def _lines_count(value: Any) -> int:
    """Неотрицательное число строк из необязательного поля парсера."""
    if value is None:
        return 0
    try:
        return max(int(value), 0)
    except (TypeError, ValueError):
        return 0


def _audit_pages(document: Any) -> Dict[int, Tuple[float, float]]:
    """Размеры страниц из ``pdf_pages_audit``: индекс → (ширина, высота) в мм."""
    pages: Dict[int, Tuple[float, float]] = {}
    for audit in getattr(document, "pdf_pages_audit", None) or []:
        number = getattr(audit, "page_num", None)
        if number is None and isinstance(audit, dict):
            number = audit.get("page_num")
        width = getattr(audit, "width_mm", None)
        height = getattr(audit, "height_mm", None)
        if isinstance(audit, dict):
            width = width if width is not None else audit.get("width_mm")
            height = height if height is not None else audit.get("height_mm")
        index = _page_index_of(number)
        if index is None or width is None or height is None:
            continue
        pages[index] = (float(width), float(height))
    return pages


def _dedupe(
    rects: Sequence[Tuple[int, pymupdf.Rect]], *, max_pages: Optional[int] = None
) -> List[Tuple[int, pymupdf.Rect]]:
    """Убирает повторяющиеся прямоугольники, сохраняя порядок.

    ``max_pages`` ограничивает число разных страниц: таблица и ячейка логически
    находятся на одной странице, остальные вхождения только шумят.
    """
    result: List[Tuple[int, pymupdf.Rect]] = []
    pages: List[int] = []
    for page_index, rect in rects:
        if max_pages is not None and page_index not in pages and len(pages) >= max_pages:
            continue
        duplicate = any(
            page == page_index
            and abs(existing.x0 - rect.x0) < 0.5
            and abs(existing.y0 - rect.y0) < 0.5
            and abs(existing.x1 - rect.x1) < 0.5
            and abs(existing.y1 - rect.y1) < 0.5
            for page, existing in result
        )
        if duplicate:
            continue
        result.append((page_index, rect))
        if page_index not in pages:
            pages.append(page_index)
    return result


def _toc_target_window(
    lines: Sequence[Tuple[str, pymupdf.Rect]], target: Sequence[str]
) -> Optional[List[Tuple[str, pymupdf.Rect]]]:
    """Минимальное окно соседних строк, вместе содержащих слова заголовка.

    :param lines: строки страницы ``(текст, прямоугольник)`` сверху вниз, уже
        без колонцифр.
    :param target: слова заголовка записи оглавления.
    :return: строки записи (одна или несколько при переносе) или ``None``,
        если заголовок на странице не найден.

    Совпадение ищется только с начала строки: запись оглавления всегда
    начинается со своего номера или первого слова заголовка, а склейка
    произвольных соседних строк давала ложные попадания (например, «2» из
    предыдущей записи плюс «Methods» из следующей). Нулевое совпадение не
    принимается: иначе первой строкой страницы окажется колонцифра.
    """
    if not target:
        return None
    limit = min(_MAX_TOC_WRAP_LINES, len(lines))
    first = target[0]
    for start in range(len(lines)):
        head_words = _normalized_words(lines[start][0])
        if not head_words or head_words[0] != first:
            continue
        words: List[str] = []
        window: List[Tuple[str, pymupdf.Rect]] = []
        for offset in range(limit):
            if start + offset >= len(lines):
                break
            text, rect = lines[start + offset]
            words.extend(_normalized_words(text))
            window.append((text, rect))
            if len(words) >= len(target) and list(words[: len(target)]) == list(target):
                return window
    return None


def _entry_targets(entry: Any) -> List[List[str]]:
    """Варианты словесного адреса записи оглавления, от точного к общему.

    ``extracted_title`` у части записей включает точки-заполнители и следующие
    подпункты («1.2 Сбор …… 10 1.2.1 …»), поэтому сначала пробуются обрезанные
    по многоточию варианты, затем сырая строка до точек.
    """
    raw = text_value(getattr(entry, "raw_text", ""))
    title = text_value(getattr(entry, "extracted_title", ""))
    number = text_value(getattr(entry, "extracted_number", "")).strip()
    variants: List[str] = []
    head = _DOT_LEADER.split(raw)[0].strip()
    if head:
        variants.append(head)
    clean_title = _DOT_LEADER.split(title)[0].strip()
    if clean_title:
        variants.append(clean_title)
        if number and not clean_title.startswith(number):
            variants.append(f"{number} {clean_title}")
    if title and not _DOT_LEADER.search(title):
        variants.append(title)
    if number and title:
        variants.append(f"{number} {title}")
    targets: List[List[str]] = []
    seen: List[List[str]] = []
    for variant in variants:
        words = _normalized_words(variant)
        if len(words) < 1 or words in seen:
            continue
        seen.append(words)
        targets.append(words)
    return targets
