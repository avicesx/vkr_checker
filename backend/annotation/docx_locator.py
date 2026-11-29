"""Локатор DOCX: адрес блока парсера → XML-элемент, к которому цепляется комментарий.

Правило для комментария — конкретные ``w:r``, поэтому недостаточно знать, что
нарушение относится к абзацу с адресом ``p_NNNNN``: нужен сам элемент
документа. Локатор
открывает файл через python-docx и строит индекс «``block_id`` → элемент» по
тем же правилам нумерации, что и парсер (``parser/docx/pipeline.py`` и
``parser/docx/table_parser.py``):

* ``p_NNNNN`` — N-й по счёту ``w:p`` тела в порядке обхода с раскрытием
  ``w:sdt``/``w:sdtContent`` и ``mc:AlternateContent``; абзацы оглавления и
  другие абзацы, не дающие блоков, тоже занимают номер;
* ``tbl_NNNN`` — N-я ``w:tbl`` тела;
* ``tbl_NNNN_r{r}_c{c}`` — ячейка строки ``r`` и колонки ``c`` сетки:
  колонка считается как в ``table_parser`` (``w:gridBefore``, ``w:gridSpan``,
  оценка числа колонок по содержимому);
* ``{cell_id}_p{n}`` / ``{cell_id}_tbl{n}`` — ребёнок ячейки; ``n`` — смешанный
  счётчик по ``w:p`` и ``w:tbl`` внутри ячейки, как в парсере.

Абзацы внутри ячейки адресуются только через ``{cell_id}_p{n}``: у парсера
свои счётчики внутри каждой ячейки, и адрес без префикса ячейки неоднозначен.

Почему python-docx, а не голый lxml: ``Run.mark_comment_range`` работает через
обёртки python-docx (``docx.text.run.Run``, ``docx.text.paragraph.Paragraph``),
и на «сыром» элементе падает с ``AttributeError``. Поэтому локатор открывает
документ ``docx.Document(path)``, а индекс строит по ``document.element.body``.

Неразрешимый адрес возвращает ``None``: подставлять «похожий» блок нельзя,
иначе комментарий соврёт про место нарушения. Такие находки вызывающая
сторона отправляет в сводку в начале документа (``REASON_UNRESOLVED_ADDRESS``).
Так же честно не разрешаются адреса частей, которых нет в теле: сноски
(``footnote_16_p0``), колонтитулы, — у них своя часть пакета.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

from lxml import etree

from .models import (
    REASON_NO_BLOCK_ID,
    REASON_UNRESOLVED_ADDRESS,
    UnplacedFinding,
    block_id_of,
    code_of,
    message_of,
    page_of,
)
from parser.docx.anchor import (
    grid_before,
    grid_columns,
    grid_span,
    iter_body_nodes,
    iter_cell_children,
    iter_table_cells,
    iter_table_rows,
)
from parser.docx.style_resolver import NS, w_attr

__all__ = [
    "DocxLocator",
    "ResolvedAnchor",
    "body_spans",
    "element_text",
    "has_visible_text",
    "local_name",
    "own_run_elements",
]

#: Пространство имён WordprocessingML: по нему ищутся ``w:r``, ``w:t``, ``w:tc``.
W_NS = NS["w"]

#: Суффикс адреса содержимого ячейки (``…_p0``, ``…_tbl0``) по нумерации парсера.
_CELL_CONTENT_SUFFIX = re.compile(r"_(?:p|tbl)\d+$")


def local_name(element: Any) -> str:
    """Локальное имя элемента без пространства имён; ``''`` для не-элементов."""
    tag = getattr(element, "tag", None)
    if not isinstance(tag, str):
        return ""
    return etree.QName(element).localname


def own_run_elements(paragraph: Any) -> Tuple[Any, ...]:
    """Все ``w:r`` абзаца, у которых ближайший предок ``w:p`` — этот абзац.

    Прямой ``paragraph.iter(w:r)`` захватил бы и раны вложенных надписей
    (``w:txbxContent`` внутри ``w:drawing``): они живут в своих абзацах, и
    диапазон комментария через границу контейнера получился бы рваным. Поэтому
    проверяется ближайший ``w:p``-предок каждого рана.
    """
    if local_name(paragraph) != "p":
        return ()
    runs: List[Any] = []
    for run in paragraph.iter(f"{{{W_NS}}}r"):
        nearest = None
        for ancestor in run.iterancestors():
            if local_name(ancestor) == "p":
                nearest = ancestor
                break
        if nearest is paragraph:
            runs.append(run)
    return tuple(runs)


def element_text(element: Any) -> str:
    """Текст элемента из всех ``w:t`` (включая вложенные надписи и поля)."""
    if element is None:
        return ""
    return "".join(node.text or "" for node in element.iter(f"{{{W_NS}}}t"))


def has_visible_text(element: Any) -> bool:
    """True, если в элементе есть непробельный текст."""
    return bool(element_text(element).strip())


def body_spans(body: Any) -> Tuple[Tuple[int, int], ...]:
    """Границы секций в ``w:body`` как полуинтервалы индексов детей.

    Повторяет ``SectionParser.discover_sections``
    (``parser/docx/section_header_footer_parser.py``): секция закрывается
    абзацем с ``w:pPr/w:sectPr`` или самим ``w:sectPr``; если разрывов нет —
    одна секция на всё тело. Конвейер обходит именно эти срезы, поэтому
    нумерация абзацев совпадает; узлы после последнего ``w:sectPr`` конвейер не
    видит, и локатор их тоже не нумерует (иначе адреса разъедутся).
    """
    children = list(body)
    spans: List[Tuple[int, int]] = []
    start = 0
    for index, child in enumerate(children):
        name = local_name(child)
        if name == "p":
            properties = child.find("w:pPr", namespaces=NS)
            section = properties.find("w:sectPr", namespaces=NS) if properties is not None else None
            if section is not None:
                spans.append((start, index + 1))
                start = index + 1
        elif name == "sectPr":
            spans.append((start, index + 1))
            start = index + 1
    if not spans:
        spans.append((0, max(1, len(children))))
    return tuple(spans)


def _grid_column_count(table: Any) -> int:
    """Число колонок из ``w:tblGrid``: только ``w:gridCol`` с атрибутом ``w:w``.

    Парсер считает ширины именно так (``table_parser`` собирает
    ``grid_widths_mm`` по этому признаку); колонка без ширины в сетку не
    попадает, и повторять это здесь обязательно.
    """
    grid = table.find("w:tblGrid", namespaces=NS)
    if grid is None:
        return 0
    return sum(1 for column in grid.findall("w:gridCol", namespaces=NS) if w_attr(column, "w"))


def _estimate_max_columns(rows: Sequence[Any]) -> int:
    """Оценка числа колонок по содержимому: ``gridBefore + sum(gridSpan)``."""
    widest = 0
    for row in rows:
        width = grid_before(row)
        for cell in iter_table_cells(row):
            width += grid_span(cell)
        widest = max(widest, width)
    return max(1, widest)


def _column_count(table: Any, rows: Sequence[Any]) -> int:
    """Столбцов у таблицы: максимум из объявленной сетки и фактического содержимого."""
    return max(_grid_column_count(table), _estimate_max_columns(rows))


def _vmerge_state(cell: Any) -> str:
    """Состояние вертикального объединения: ``restart``, ``continue`` или пусто.

    ``w:vMerge`` без значения по схеме означает ``continue`` (Word так пишет
    продолжение), поэтому отсутствие ``w:val`` — это продолжение.
    """
    properties = cell.find("w:tcPr", namespaces=NS)
    if properties is None:
        return ""
    merge = properties.find("w:vMerge", namespaces=NS)
    if merge is None:
        return ""
    value = (w_attr(merge, "val") or "").strip().lower()
    return "restart" if value == "restart" else "continue"


@dataclass(frozen=True)
class ResolvedAnchor:
    """Один разрешённый адрес: элемент документа и находки, которые на него ссылаются.

    ``findings`` сохраняет порядок движка: первый элемент — та находка, по
    которой строится полный текст комментария, остальные идут краткими блоками.
    """

    block_id: str
    element: Any
    findings: Tuple[Any, ...] = field(default=())

    @property
    def is_table(self) -> bool:
        """True, если адрес указывает на саму таблицу (``tbl_NNNN``)."""
        return local_name(self.element) == "tbl"

    @property
    def is_cell(self) -> bool:
        """True, если адрес указывает на ячейку таблицы."""
        return local_name(self.element) == "tc"


class DocxLocator:
    """Индекс адресов парсера поверх открытого python-docx документа.

    Локатор держит документ открытым: писатель ставит комментарии в этом же
    объекте и сохраняет копию. Индекс строится один раз в конструкторе
    (для 3.docx — 1263 элемента, меньше секунды), поэтому ``element_for``
    работает как обычный поиск по словарю.
    """

    def __init__(self, path: Optional[str] = None, *, document: Any = None) -> None:
        """Открывает документ по пути или принимает уже открытый python-docx.

        :param path: путь к ``.docx``; документ открывается python-docx.
        :param document: готовый ``docx.document.Document`` (например, из теста
            с синтетическим документом в памяти).
        :raises ValueError: не передан ни путь, ни документ (или переданы оба).
        """
        if (path is None) == (document is None):
            raise ValueError("DocxLocator: нужен ровно один источник — path или document")
        if document is None:
            import docx  # локальный импорт: модуль не тянет python-docx при импорте пакета

            document = docx.Document(str(path))
            self._path: Optional[Path] = Path(path)
        else:
            self._path = None
        self._document = document
        self._body = document.element.body
        self._index: Dict[str, Any] = {}
        self._origins: Dict[str, str] = {}
        self._body_elements: Optional[Tuple[Any, ...]] = None
        self._order: Optional[Dict[int, int]] = None
        self._build_index()

    # ------------------------------------------------------------------ доступ

    @property
    def path(self) -> Optional[Path]:
        """Путь исходного файла; ``None``, если локатор создан из документа."""
        return self._path

    @property
    def document(self) -> Any:
        """Открытый python-docx документ, в который писатель добавляет комментарии."""
        return self._document

    @property
    def body(self) -> Any:
        """Элемент ``w:body`` открытого документа."""
        return self._body

    @property
    def indexed_count(self) -> int:
        """Сколько адресов попало в индекс (для диагностики и тестов)."""
        return len(self._index)

    def element_for(self, block_id: Any) -> Optional[Any]:
        """Элемент документа для адреса парсера; ``None``, если адрес не разрешился."""
        key = str(block_id or "").strip()
        if not key:
            return None
        return self._index.get(key)

    def origin_cell_id(self, block_id: Any) -> Optional[str]:
        """Адрес исходной ячейки для продолжения вертикального объединения.

        Парсер даёт ячейке-продолжению свой ``cell_id`` (и разбирает её пустое
        содержимое), но текст в такой ячейке принадлежит исходной. Писатель
        использует это как фолбэк, когда у продолжения нет своих ранов.

        Адресом может быть не сама ячейка, а её содержимое (``…_p0``,
        ``…_tbl0``): парсер нумерует детей ячейки, а объединение живёт на
        уровне ``w:tc``. Поэтому суффиксы ``_pN``/``_tblN`` отрезаются до тех
        пор, пока адрес не совпадёт с ячейкой-продолжением; иначе фолбэк
        промахивался мимо исходной ячейки (дефект D-6).
        """
        key = str(block_id or "").strip()
        while key:
            origin = self._origins.get(key)
            if origin is not None:
                return origin
            if _CELL_CONTENT_SUFFIX.search(key) is None:
                return None
            key = _CELL_CONTENT_SUFFIX.sub("", key)
        return None

    # ------------------------------------------------------------------ индекс

    def _build_index(self) -> None:
        """Строит индекс по телу документа, повторяя счётчики конвейера."""
        paragraph_seq = 0
        table_seq = 0
        for start, stop in body_spans(self._body):
            for node in iter_body_nodes(self._body, start, stop):
                if local_name(node) == "p":
                    paragraph_seq += 1
                    self._index[f"p_{paragraph_seq:05d}"] = node
                else:
                    table_seq += 1
                    self._index_table(node, f"tbl_{table_seq:04d}")

    def _index_table(self, table: Any, table_id: str) -> None:
        """Индексирует таблицу, её ячейки и содержимое ячеек рекурсивно."""
        self._index[table_id] = table
        rows = list(iter_table_rows(table))
        columns = _column_count(table, rows)
        # Колонка → адрес исходной ячейки вертикального объединения.
        origins: Dict[int, str] = {}
        for row_index, row in enumerate(rows):
            for column, cell in grid_columns(row, columns):
                cell_id = f"{table_id}_r{row_index}_c{column}"
                self._index[cell_id] = cell
                self._register_merge(cell, cell_id, column, origins)
                for child_index, child in enumerate(iter_cell_children(cell)):
                    child_name = local_name(child)
                    child_id = f"{cell_id}_{child_name}{child_index}"
                    if child_name == "tbl":
                        self._index_table(child, child_id)
                    else:
                        self._index[child_id] = child

    def _register_merge(
        self, cell: Any, cell_id: str, column: int, origins: Dict[int, str]
    ) -> None:
        """Запоминает исходную ячейку для продолжений ``w:vMerge``.

        Ячейка с ``gridSpan`` занимает несколько колонок, поэтому адрес
        исходной ячейки раскладывается по всем её колонкам: продолжение может
        начинаться с любой из них.
        """
        span = max(1, grid_span(cell))
        if _vmerge_state(cell) == "continue":
            origin = origins.get(column)
            if origin is not None:
                self._origins[cell_id] = origin
                for index in range(column, column + span):
                    origins.setdefault(index, origin)
            return
        for index in range(column, column + span):
            origins[index] = cell_id

    # ------------------------------------------------------------- контейнеры

    def body_blocks(self) -> Tuple[Any, ...]:
        """Абзацы и таблицы тела в порядке документа (без раскрытия ячеек)."""
        if self._body_elements is None:
            self._body_elements = tuple(iter_body_nodes(self._body))
        return self._body_elements

    def following_blocks(self, block_id: Any) -> Tuple[Any, ...]:
        """Блоки, идущие после адреса в том же контейнере.

        Контейнер — тело документа для его блоков и ячейка для её детей; для
        самой ячейки это ячейки той же строки. Порядок документный, поэтому
        вызывающая сторона может брать первый блок, к которому реально
        цепляется комментарий. Возвращаются все кандидаты, а не первый: выбор
        «непустого» делает писатель.
        """
        element = self.element_for(block_id)
        if element is None:
            return ()
        order = self._document_order()
        position = order.get(id(element))
        if position is None:
            return ()
        return tuple(
            candidate
            for candidate in self._container_blocks(element)
            if order.get(id(candidate), -1) > position
        )

    def _container_blocks(self, element: Any) -> Tuple[Any, ...]:
        """Список блоков контейнера, в котором лежит элемент."""
        name = local_name(element)
        if name == "tc":
            row = self._nearest(element, "tr")
            if row is None:
                return ()
            table = self._nearest(row, "tbl")
            columns = _column_count(table, list(iter_table_rows(table))) if table is not None else 0
            return tuple(cell for _, cell in grid_columns(row, columns))
        if name == "tr":
            table = self._nearest(element, "tbl")
            return tuple(iter_table_rows(table)) if table is not None else ()
        cell = self._nearest(element, "tc")
        if cell is not None:
            return tuple(iter_cell_children(cell))
        return self.body_blocks()

    def _nearest(self, element: Any, name: str) -> Optional[Any]:
        """Ближайший предок (или сам элемент) с локальным именем ``name``."""
        if local_name(element) == name:
            return element
        for ancestor in element.iterancestors():
            if local_name(ancestor) == name:
                return ancestor
        return None

    def _document_order(self) -> Dict[int, int]:
        """Позиция каждого элемента документа в порядке обхода (по ``id``)."""
        if self._order is None:
            self._order = {
                id(element): index for index, element in enumerate(self._document.element.iter())
            }
        return self._order

    # ---------------------------------------------------------------- resolve

    def resolve(
        self, violations: Iterable[Any]
    ) -> Tuple[List[ResolvedAnchor], List[UnplacedFinding]]:
        """Делит нарушения на разрешённые адреса и поводы для сводки.

        Порядок нарушений сохраняется: первый блок — первая находка. Находки
        без ``block_id`` и с неразрешимым адресом уходят в ``unplaced`` с
        собственными причинами, чтобы сводка объяснила, почему они в начале
        документа.
        """
        anchors: Dict[str, List[Any]] = {}
        elements: Dict[str, Any] = {}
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
            element = self.element_for(block_id)
            if element is None:
                unplaced.append(
                    UnplacedFinding(
                        code=code_of(violation),
                        message=message_of(violation),
                        page=page_of(violation),
                        reason=REASON_UNRESOLVED_ADDRESS,
                    )
                )
                continue
            anchors.setdefault(block_id, []).append(violation)
            elements.setdefault(block_id, element)
        resolved = [
            ResolvedAnchor(
                block_id=block_id,
                element=elements[block_id],
                findings=tuple(findings),
            )
            for block_id, findings in anchors.items()
        ]
        return resolved, unplaced
