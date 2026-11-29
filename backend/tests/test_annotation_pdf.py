"""Тесты PDF-локатора и PDF-писателя аннотаций.

Синтетические PDF собираются PyMuPDF прямо в тесте: так проверяются перенос
абзаца между страницами, поиск строки оглавления и стикер-сводка без зависимости
от реального корпуса. Приёмочные тесты на настоящих ВКР из ``manual_test``
пропускаются, если файлов нет: каталог не хранится в репозитории.

Текст синтетических страниц — латиница: базовые шрифты PyMuPDF не содержат
кириллицы. Кириллица проверяется на реальных документах в приёмочных тестах.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, List, Optional, Sequence, Tuple

import pytest

pymupdf = pytest.importorskip("pymupdf")

from annotation import annotate_pdf, default_out_path  # noqa: E402
from annotation import pdf_writer  # noqa: E402
from annotation.models import (  # noqa: E402
    EXISTING_COMMENTS_REPLACE,
    AnnotationOptions,
    Granularity,
    SummaryMode,
)
from annotation.pdf_locator import (  # noqa: E402
    MM_TO_PT,
    PdfLocator,
    mm_to_pt,
    rect_from_mm,
)
from annotation.pdf_writer import NO_TEXT_LAYER_WARNING  # noqa: E402

PROJECT_ROOT = Path(__file__).resolve().parents[1]
MANUAL_TEST = PROJECT_ROOT / "manual_test"


# ----------------------------------------------------------------------
# Помощники: единицы, синтетические страницы, модели
# ----------------------------------------------------------------------
def _pt(value_mm: float) -> float:
    """Миллиметры → пункты."""
    return value_mm * MM_TO_PT


def _mm(value_pt: float) -> float:
    """Пункты → миллиметры."""
    return value_pt / MM_TO_PT


def _block(index: int) -> str:
    """Идентификатор абзаца в той форме, в какой его выдаёт PDF-парсер."""
    return f"p_{index:05d}"


def _page_lines(pdf: Any, page_index: int) -> List[Tuple[pymupdf.Rect, str]]:
    """Строки текстового слоя страницы: ``(bbox, текст)``."""
    lines: List[Tuple[pymupdf.Rect, str]] = []
    for block in pdf[page_index].get_text("dict").get("blocks", []):
        for line in block.get("lines", []):
            text = "".join(span.get("text", "") for span in line.get("spans", []))
            if text.strip():
                lines.append((pymupdf.Rect(line["bbox"]), text))
    return lines


def _union(rects: Sequence[pymupdf.Rect]) -> pymupdf.Rect:
    """Объединение прямоугольников."""
    return pymupdf.Rect(
        min(rect.x0 for rect in rects),
        min(rect.y0 for rect in rects),
        max(rect.x1 for rect in rects),
        max(rect.y1 for rect in rects),
    )


def _build_pdf(path: Path, pages: Sequence[Sequence[str]]) -> Path:
    """Рисует PDF нужного числа страниц с заданными строками текста."""
    document = pymupdf.open()
    for _ in pages:
        document.new_page(width=_pt(210.0), height=_pt(297.0))
    for page_index, lines in enumerate(pages):
        page = document[page_index]
        baseline = 70.0
        for index, text in enumerate(lines):
            page.insert_text(
                pymupdf.Point(72.0, baseline + index * 14.0), text, fontsize=10.5
            )
    document.save(str(path))
    document.close()
    return path


def _paragraph(
    block_id: str,
    page_start: int,
    rects: Sequence[pymupdf.Rect],
    *,
    page_end: Optional[int] = None,
    end_rects: Sequence[pymupdf.Rect] = (),
    start_lines: Optional[int] = None,
    end_lines: Optional[int] = None,
    text: str = "Проверяемый абзац.",
) -> SimpleNamespace:
    """Блок абзаца в терминах парсера: миллиметры и номера страниц."""
    union = _union(rects) if rects else None
    end_page = page_end if page_end is not None else page_start
    return SimpleNamespace(
        block_id=block_id,
        block_type="paragraph",
        section_idx=0,
        page_start_est=page_start,
        page_end_est=end_page,
        pdf_x_left_mm=_mm(union.x0) if union else None,
        pdf_y_top_mm=_mm(union.y0) if union else None,
        pdf_x_right_mm=_mm(union.x1) if union else None,
        pdf_y_bottom_mm=_mm(union.y1) if union else None,
        pdf_lines_count_on_start_page=(
            start_lines if start_lines is not None else len(rects)
        ),
        pdf_lines_count_on_end_page=(
            (end_lines if end_lines is not None else len(end_rects))
            if end_page != page_start
            else 0
        ),
        pdf_total_lines_count=len(rects) + len(end_rects),
        text_raw=text,
    )


def _toc_container(
    page: int, entries: Sequence[Tuple[str, str, str, str]]
) -> SimpleNamespace:
    """Контейнер оглавления: записи ``(block_id, raw, number, title)``."""
    items = [
        SimpleNamespace(
            entry_index=index,
            block_id=entry_id,
            raw_text=raw,
            extracted_number=number,
            extracted_title=title,
        )
        for index, (entry_id, raw, number, title) in enumerate(entries)
    ]
    return SimpleNamespace(
        block_id="toc_0001",
        block_type="toc_block",
        section_idx=0,
        is_automated_field_or_sdt=False,
        page_start_est=page,
        page_end_est=page,
        entries=items,
        raw_paragraphs=[],
    )


def _document(blocks: Sequence[Any], page_count: int) -> SimpleNamespace:
    """Минимальный ``ParsedDocument`` для локатора: блоки и число страниц."""
    return SimpleNamespace(
        blocks=list(blocks),
        page_count=SimpleNamespace(total_pages=page_count),
    )


def _violation(
    block_id: Optional[str],
    *,
    code: str = "heading_format",
    severity: str = "warning",
    message: str = "Нарушено оформление заголовка.",
    page: int = 1,
) -> SimpleNamespace:
    """Нарушение в форме ``rule_engine.findings.Violation``."""
    return SimpleNamespace(
        code=code,
        severity=severity,
        message=message,
        quote="Требование.",
        expected_text="Ожидается так.",
        found_text="Фактически иначе.",
        location=SimpleNamespace(
            block_id=block_id,
            page_start_est=page,
            page_end_est=page,
            section_idx=0,
        ),
    )


def _annotations(path: Path) -> List[Tuple[int, str, dict]]:
    """Все аннотации файла: ``(страница, тип, info)``."""
    pdf = pymupdf.open(str(path))
    try:
        result = []
        for page_index in range(pdf.page_count):
            for annot in pdf[page_index].annots() or []:
                result.append((page_index, annot.type[1], dict(annot.info or {})))
        return result
    finally:
        pdf.close()


def _write(
    src: Path,
    out: Path,
    blocks: Sequence[Any],
    violations: Sequence[Any],
    *,
    page_count: int,
    options: Optional[AnnotationOptions] = None,
):
    """Прогон писателя напрямую: разбор и нарушения передаются объектами."""
    document = _document(blocks, page_count)
    parsed = SimpleNamespace(document=document, violations=list(violations))
    return pdf_writer.write(str(src), str(out), parsed=parsed, options=options)


# ----------------------------------------------------------------------
# Локатор: единицы и координаты
# ----------------------------------------------------------------------
def test_mm_to_pt_is_exact() -> None:
    """Один дюйм — это 72 пункта, то есть 25.4 мм."""
    assert mm_to_pt(25.4) == pytest.approx(72.0)
    assert mm_to_pt(10) == pytest.approx(10 * 72.0 / 25.4)
    assert mm_to_pt(None) == 0.0


def test_rect_from_mm_normalizes_sides_and_rejects_empty() -> None:
    """Стороны нормализуются, пустые и неполные координаты дают ``None``."""
    rect = rect_from_mm(30.0, 20.0, 10.0, 40.0)
    assert rect is not None
    assert (rect.x0, rect.y0, rect.x1, rect.y1) == pytest.approx(
        (_pt(10.0), _pt(20.0), _pt(30.0), _pt(40.0))
    )
    assert rect_from_mm(None, 20.0, 30.0, 40.0) is None
    assert rect_from_mm(10.0, 20.0, 10.0, 40.0) is None


def test_locator_clips_rect_to_page(tmp_path: Path) -> None:
    """Прямоугольник за пределами страницы обрезается по её mediabox."""
    src = _build_pdf(tmp_path / "clip.pdf", [["Body line"]])
    block = _paragraph(
        _block(1),
        1,
        [pymupdf.Rect(72.0, 60.0, 200.0, 74.0)],
    )
    block.pdf_x_right_mm = 400.0
    block.pdf_y_bottom_mm = 500.0
    pdf = pymupdf.open(str(src))
    try:
        locator = PdfLocator(_document([block], 1), pdf)
        rects = locator.rects_for(_block(1))
        assert len(rects) == 1
        page_index, rect = rects[0]
        assert page_index == 0
        assert rect.x1 <= pdf[0].rect.x1 + 0.5
        assert rect.y1 <= pdf[0].rect.y1 + 0.5
    finally:
        pdf.close()


def test_locator_returns_empty_for_unknown_address() -> None:
    """Неизвестный адрес и адрес без координат не резолвятся."""
    without_coords = SimpleNamespace(
        block_id=_block(2),
        block_type="paragraph",
        page_start_est=1,
        page_end_est=1,
        text_raw="пусто",
    )
    locator = PdfLocator(_document([without_coords], 1))
    assert locator.rects_for(_block(2)) == []
    assert locator.rects_for(_block(99999)) == []
    assert locator.rects_for(None) == []


def test_locator_resolve_marks_missing_addresses(tmp_path: Path) -> None:
    """``resolve`` раскладывает находки на адресуемые и ``unplaced``."""
    src = _build_pdf(tmp_path / "resolve.pdf", [["Body line"]])
    block = _paragraph(_block(1), 1, [pymupdf.Rect(72.0, 60.0, 300.0, 74.0)])
    pdf = pymupdf.open(str(src))
    try:
        locator = PdfLocator(_document([block], 1), pdf)
        violations = [
            _violation(_block(1)),
            _violation(None, code="page_format"),
            _violation(_block(9999)),
        ]
        anchors, unplaced = locator.resolve(violations)
        assert list(anchors) == [_block(1)]
        assert [finding.reason for finding in unplaced] == [
            "no_block_id",
            "unresolved_address",
        ]
    finally:
        pdf.close()


# ----------------------------------------------------------------------
# Локатор: перенос абзаца между страницами
# ----------------------------------------------------------------------
def test_locator_splits_paragraph_between_pages(tmp_path: Path) -> None:
    """Абзац на двух страницах даёт по прямоугольнику на каждую страницу."""
    src = _build_pdf(
        tmp_path / "split.pdf",
        [
            [f"First page line {index}" for index in range(8)],
            ["Second page line 1", "Second page line 2", "Second page line 3"],
        ],
    )
    pdf = pymupdf.open(str(src))
    try:
        first = [rect for rect, _ in _page_lines(pdf, 0)]
        second = [rect for rect, _ in _page_lines(pdf, 1)]
        block = _paragraph(
            _block(1),
            1,
            first,
            page_end=2,
            end_rects=second,
            start_lines=8,
            end_lines=3,
        )
        locator = PdfLocator(_document([block], 2), pdf)
        rects = locator.rects_for(_block(1))
        assert [page for page, _ in rects] == [0, 1]
        start_rect = rects[0][1]
        continuation = rects[1][1]
        assert start_rect.y1 == pytest.approx(_union(first).y1, abs=1.0)
        assert continuation.y0 == pytest.approx(second[0].y0, abs=1.0)
        assert continuation.y1 == pytest.approx(_union(second).y1, abs=1.0)
        assert continuation.y0 < pdf[1].rect.height / 2
    finally:
        pdf.close()


def test_locator_skips_page_number_line_on_continuation(tmp_path: Path) -> None:
    """Номер страницы в колонтитуле не считается продолжением абзаца."""
    document = pymupdf.open()
    document.new_page(width=_pt(210.0), height=_pt(297.0))
    document.new_page(width=_pt(210.0), height=_pt(297.0))
    first_page = document[0]
    for index in range(5):
        first_page.insert_text(
            pymupdf.Point(72.0, 500.0 + index * 14.0), f"Tail line {index}", fontsize=10.5
        )
    second_page = document[1]
    second_page.insert_text(pymupdf.Point(280.0, 24.0), "2", fontsize=10.5)
    second_page.insert_text(pymupdf.Point(72.0, 70.0), "Continued line", fontsize=10.5)
    src = tmp_path / "page-number.pdf"
    document.save(str(src))
    document.close()

    pdf = pymupdf.open(str(src))
    try:
        first = [rect for rect, _ in _page_lines(pdf, 0) if 480.0 < rect.y0]
        second = [rect for rect, _ in _page_lines(pdf, 1) if rect.y0 > 40.0]
        block = _paragraph(
            _block(1), 1, first, page_end=2, end_rects=second, start_lines=5, end_lines=1
        )
        locator = PdfLocator(_document([block], 2), pdf)
        rects = locator.rects_for(_block(1))
        assert [page for page, _ in rects] == [0, 1]
        assert rects[1][1].y0 > 40.0
    finally:
        pdf.close()


# ----------------------------------------------------------------------
# Локатор: оглавление и таблицы
# ----------------------------------------------------------------------
def test_locator_resolves_toc_entry_by_text_line(tmp_path: Path) -> None:
    """Запись оглавления находится по строке текста, а не по координатам."""
    src = _build_pdf(
        tmp_path / "toc.pdf",
        [["CONTENTS", "1 Introduction ........ 3", "2 Methods ........ 5"]],
    )
    pdf = pymupdf.open(str(src))
    try:
        lines = _page_lines(pdf, 0)
        container = _toc_container(
            1,
            [
                ("toc_0001_e001", "1 Introduction ........ 3", "1", "Introduction"),
                ("toc_0001_e002", "2 Methods ........ 5", "2", "Methods"),
            ],
        )
        locator = PdfLocator(_document([container], 1), pdf)
        rects = locator.rects_for("toc_0001_e002")
        assert len(rects) == 1
        page_index, rect = rects[0]
        assert page_index == 0
        assert rect.y0 == pytest.approx(lines[2][0].y0, abs=1.5)
        assert rect.y1 == pytest.approx(lines[2][0].y1, abs=1.5)
        assert len(locator.rects_for("toc_0001")) == 2
    finally:
        pdf.close()


def test_locator_resolves_toc_entry_with_dot_leaders_in_title(
    tmp_path: Path,
) -> None:
    """Битое ``extracted_title`` с точками и подпунктами не мешает поиску."""
    src = _build_pdf(
        tmp_path / "toc-broken.pdf",
        [["CONTENTS", "1.2 Data collection.... 10 1.2.1 Sources .... 11"]],
    )
    pdf = pymupdf.open(str(src))
    try:
        container = _toc_container(
            1,
            [
                (
                    "toc_0001_e001",
                    "1.2 Data collection.... 10 1.2.1 Sources .... 11",
                    "1.2",
                    "Data collection.... 10 1.2.1 Sources .... 11",
                )
            ],
        )
        locator = PdfLocator(_document([container], 1), pdf)
        assert locator.rects_for("toc_0001_e001")
    finally:
        pdf.close()


def test_locator_cell_address_falls_back_to_row_and_table(
    tmp_path: Path,
) -> None:
    """Адрес ``tbl_..._r0c1`` наследует координаты строки или таблицы."""
    src = _build_pdf(tmp_path / "table.pdf", [["Table body"]])
    pdf = pymupdf.open(str(src))
    try:
        table_rect = pymupdf.Rect(72.0, 60.0, 400.0, 120.0)
        row_rect = pymupdf.Rect(72.0, 60.0, 400.0, 90.0)
        table = SimpleNamespace(
            block_id="tbl_0001",
            block_type="table",
            page_start_est=1,
            page_end_est=1,
            pdf_x_left_mm=_mm(table_rect.x0),
            pdf_y_top_mm=_mm(table_rect.y0),
            pdf_x_right_mm=_mm(table_rect.x1),
            pdf_y_bottom_mm=_mm(table_rect.y1),
            rows=[
                SimpleNamespace(
                    row_idx=0,
                    page_start_est=1,
                    page_end_est=1,
                    pdf_x_left_mm=_mm(row_rect.x0),
                    pdf_y_top_mm=_mm(row_rect.y0),
                    pdf_x_right_mm=_mm(row_rect.x1),
                    pdf_y_bottom_mm=_mm(row_rect.y1),
                    cells=[
                        SimpleNamespace(cell_id="tbl_0001_r0c1", row_idx=0, col_idx=1, blocks=[])
                    ],
                )
            ],
        )
        locator = PdfLocator(_document([table], 1), pdf)
        cell_rects = locator.rects_for("tbl_0001_r0c1")
        assert cell_rects
        assert cell_rects[0][1].y1 == pytest.approx(row_rect.y1, abs=1.0)
        table_rects = locator.rects_for("tbl_0001")
        assert table_rects[0][1].y1 == pytest.approx(table_rect.y1, abs=1.0)
    finally:
        pdf.close()


# ----------------------------------------------------------------------
# Писатель
# ----------------------------------------------------------------------
def test_writer_highlights_each_group_with_severity_color(tmp_path: Path) -> None:
    """Каждая группа получает подсветку своего цвета и текст комментария."""
    src = _build_pdf(
        tmp_path / "groups.pdf",
        [["First block body", "Second block body"]],
    )
    pdf = pymupdf.open(str(src))
    try:
        lines = _page_lines(pdf, 0)
        blocks = [
            _paragraph(_block(1), 1, [lines[0][0]]),
            _paragraph(_block(2), 1, [lines[1][0]]),
        ]
    finally:
        pdf.close()
    violations = [
        _violation(_block(1), code="heading_format", severity="error", page=1),
        _violation(_block(2), code="caption_format", severity="warning", page=1),
    ]
    out = tmp_path / "groups.annotated.pdf"
    result = _write(src, out, blocks, violations, page_count=1)

    assert result.findings_total == 2
    assert result.findings_anchored == 2
    assert result.findings_unplaced == 0
    assert result.is_complete
    assert result.comments_added == 2
    assert len(result.groups) == 2

    annots = _annotations(out)
    assert [kind for _, kind, _ in annots] == ["Highlight", "Highlight"]
    assert all(info["title"] == "Нормоконтроль" for _, _, info in annots)
    assert all(info["subject"] == "НК" for _, _, info in annots)
    assert "Стр. 1" in annots[0][2]["content"]

    reopen = pymupdf.open(str(out))
    try:
        colors = [
            tuple(round(value, 2) for value in reopen[0].annots().__next__().colors["stroke"])
        ]
        assert colors[0] == (1.0, 0.0, 0.0)
    finally:
        reopen.close()


def test_writer_merges_findings_of_one_block_into_one_annotation(
    tmp_path: Path,
) -> None:
    """Две находки одного блока — одна аннотация с нумерованным списком."""
    src = _build_pdf(tmp_path / "merge.pdf", [["Block body line"]])
    pdf = pymupdf.open(str(src))
    try:
        block = _paragraph(_block(1), 1, [_page_lines(pdf, 0)[0][0]])
    finally:
        pdf.close()
    violations = [
        _violation(_block(1), code="heading_format", message="Первое нарушение."),
        _violation(_block(1), code="caption_format", message="Второе нарушение."),
    ]
    out = tmp_path / "merge.annotated.pdf"
    result = _write(src, out, [block], violations, page_count=1)

    assert result.comments_added == 1
    assert result.findings_anchored == 2
    annots = _annotations(out)
    assert len(annots) == 1
    content = annots[0][2]["content"]
    assert "Первое нарушение." in content
    assert "2)" in content


def test_writer_puts_unplaced_findings_into_sticker(tmp_path: Path) -> None:
    """Находки без адреса уходят в один стикер на первой странице."""
    src = _build_pdf(tmp_path / "sticker.pdf", [["Anchored block"]])
    pdf = pymupdf.open(str(src))
    try:
        block = _paragraph(_block(1), 1, [_page_lines(pdf, 0)[0][0]])
    finally:
        pdf.close()
    violations = [
        _violation(_block(1), code="heading_format"),
        _violation(None, code="page_format", message="Поля вне нормы.", page=1),
    ]
    out = tmp_path / "sticker.annotated.pdf"
    result = _write(src, out, [block], violations, page_count=1)

    assert result.findings_anchored == 1
    assert result.findings_unplaced == 1
    assert result.is_complete
    assert result.unplaced[0].reason == "no_block_id"
    assert result.comments_added == 2

    annots = _annotations(out)
    stickers = [item for item in annots if item[1] == "Text"]
    highlights = [item for item in annots if item[1] == "Highlight"]
    assert len(stickers) == 1
    assert len(highlights) == 1
    sticker_page, _, sticker_info = stickers[0]
    assert sticker_page == 0
    assert sticker_info["content"].startswith("Замечания без точного места: 1 из 2")
    assert "page_format" in sticker_info["content"]


def test_writer_keeps_text_and_page_count(tmp_path: Path) -> None:
    """Подсветка не меняет текстовый слой и число страниц."""
    src = _build_pdf(
        tmp_path / "text.pdf",
        [["First line", "Second line"], ["Third line"]],
    )
    pdf = pymupdf.open(str(src))
    try:
        blocks = [
            _paragraph(_block(1), 1, [_page_lines(pdf, 0)[0][0]]),
            _paragraph(_block(2), 2, [_page_lines(pdf, 1)[0][0]]),
        ]
        source_text = [pdf[index].get_text() for index in range(pdf.page_count)]
    finally:
        pdf.close()
    out = tmp_path / "text.annotated.pdf"
    _write(
        src,
        out,
        blocks,
        [_violation(_block(1)), _violation(_block(2), page=2)],
        page_count=2,
    )

    annotated = pymupdf.open(str(out))
    original = pymupdf.open(str(src))
    try:
        assert annotated.page_count == original.page_count == 2
        assert [annotated[i].get_text() for i in range(2)] == source_text
    finally:
        annotated.close()
        original.close()


def test_writer_replace_removes_previous_author_annotations(
    tmp_path: Path,
) -> None:
    """Режим ``replace`` удаляет старые аннотации автора и не трогает чужие."""
    src = _build_pdf(tmp_path / "replace.pdf", [["Block body line"]])
    pdf = pymupdf.open(str(src))
    try:
        blocks = [_paragraph(_block(1), 1, [_page_lines(pdf, 0)[0][0]])]
    finally:
        pdf.close()
    violations = [_violation(_block(1))]

    first = tmp_path / "first.pdf"
    first_result = _write(src, first, blocks, violations, page_count=1)
    assert first_result.comments_added == 1

    with_foreign = pymupdf.open(str(first))
    try:
        page = with_foreign[0]
        foreign = page.add_text_annot(pymupdf.Point(40.0, 40.0), "Чужой комментарий")
        foreign.set_info(title="Другой проверяющий", subject="ДП", content="Чужой")
        foreign.update()
        with_foreign.save(str(tmp_path / "generic.pdf"), garbage=3, deflate=True)
    finally:
        with_foreign.close()
    generic = tmp_path / "generic.pdf"

    second = tmp_path / "second.pdf"
    result = _write(
        generic,
        second,
        blocks,
        violations,
        page_count=1,
        options=AnnotationOptions(existing_comments=EXISTING_COMMENTS_REPLACE),
    )
    assert result.comments_added == 1
    annots = _annotations(second)
    titles = [info["title"] for _, _, info in annots]
    assert titles.count("Нормоконтроль") == 1
    assert titles.count("Другой проверяющий") == 1


def test_writer_skip_keeps_previous_annotations_and_warns(tmp_path: Path) -> None:
    """Режим ``skip`` оставляет старые аннотации и добавляет предупреждение."""
    src = _build_pdf(tmp_path / "skip.pdf", [["Block body line"]])
    pdf = pymupdf.open(str(src))
    try:
        blocks = [_paragraph(_block(1), 1, [_page_lines(pdf, 0)[0][0]])]
    finally:
        pdf.close()
    violations = [_violation(_block(1))]

    first = tmp_path / "skip-first.pdf"
    _write(src, first, blocks, violations, page_count=1)
    second = tmp_path / "skip-second.pdf"
    result = _write(first, second, blocks, violations, page_count=1)

    assert any("skip" in warning for warning in result.warnings)
    annots = _annotations(second)
    assert sum(1 for _, _, info in annots if info["title"] == "Нормоконтроль") == 2


def test_writer_returns_warning_for_scan_without_text_layer(tmp_path: Path) -> None:
    """Скан без текстового слоя: копия без аннотаций и предупреждение."""
    document = pymupdf.open()
    page = document.new_page(width=_pt(210.0), height=_pt(297.0))
    page.draw_rect(pymupdf.Rect(72.0, 72.0, 400.0, 400.0), color=(0, 0, 0))
    src = tmp_path / "scan.pdf"
    document.save(str(src))
    document.close()

    block = _paragraph(_block(1), 1, [pymupdf.Rect(72.0, 72.0, 400.0, 120.0)])
    out = tmp_path / "scan.annotated.pdf"
    result = _write(src, out, [block], [_violation(_block(1))], page_count=1)

    assert result.warnings == [NO_TEXT_LAYER_WARNING]
    assert result.comments_added == 0
    assert result.findings_anchored == 0
    assert result.findings_unplaced == 1
    assert result.is_complete
    assert out.exists()
    assert _annotations(out) == []


def test_writer_does_not_modify_source(tmp_path: Path) -> None:
    """Исходный PDF остаётся байт в байт прежним."""
    src = _build_pdf(tmp_path / "source.pdf", [["Block body line"]])
    before = src.read_bytes()
    pdf = pymupdf.open(str(src))
    try:
        blocks = [_paragraph(_block(1), 1, [_page_lines(pdf, 0)[0][0]])]
    finally:
        pdf.close()
    out = tmp_path / "source.annotated.pdf"
    _write(src, out, blocks, [_violation(_block(1))], page_count=1)
    assert src.read_bytes() == before
    assert out.exists()


def test_annotate_pdf_facade_writes_default_copy(tmp_path: Path) -> None:
    """``annotate_pdf`` без пути кладёт копию рядом с исходником."""
    src = _build_pdf(tmp_path / "facade.pdf", [["Block body line"]])
    pdf = pymupdf.open(str(src))
    try:
        blocks = [_paragraph(_block(1), 1, [_page_lines(pdf, 0)[0][0]])]
    finally:
        pdf.close()
    document = _document(blocks, 1)
    parsed = SimpleNamespace(document=document, violations=[_violation(_block(1))])
    result = annotate_pdf(str(src), parsed=parsed)

    expected = Path(default_out_path(str(src)))
    assert result.out_path == str(expected)
    assert expected.exists()
    assert result.comments_added == 1


def test_writer_reports_empty_anchor_as_unplaced(tmp_path: Path) -> None:
    """Блок без координат уходит в сводку с причиной ``empty_anchor``."""
    src = _build_pdf(tmp_path / "novcoords.pdf", [["Block body line"]])
    block = SimpleNamespace(
        block_id=_block(1),
        block_type="paragraph",
        page_start_est=1,
        page_end_est=1,
        text_raw="без координат",
    )
    out = tmp_path / "novcoords.annotated.pdf"
    result = _write(src, out, [block], [_violation(_block(1))], page_count=1)

    assert result.findings_anchored == 0
    assert result.findings_unplaced == 1
    assert result.unplaced[0].reason == "empty_anchor"
    assert result.is_complete


# ----------------------------------------------------------------------
# Приёмка: реальные ВКР из manual_test
# ----------------------------------------------------------------------
REAL_CASES = [
    (
        "2_Смолина_Е_П_РИ_420943_Пояснительная_записка_к_ВКР_1.pdf",
        52,
        375,
        122,
        2,
    ),
    (
        "Мартемьянова_Л_В_РИ_420931_Пояснительная_записка_ФИНАЛ_С_ПОДПИСЯМИ.pdf",
        77,
        522,
        233,
        4,
    ),
]


@pytest.mark.parametrize(
    ("name", "pages", "blocks", "violations", "unplaced"),
    REAL_CASES,
    ids=["smolina", "martemyanova"],
)
def test_acceptance_real_pdf_is_annotated_without_loss(
    tmp_path: Path,
    name: str,
    pages: int,
    blocks: int,
    violations: int,
    unplaced: int,
) -> None:
    """Реальный PDF: подсветка без потерь, текст и страницы сохраняются."""
    from parser.pdf import parse_pdf
    from rule_engine import RuleEngine, load_profile_ruleset

    source = MANUAL_TEST / name
    if not source.exists():
        pytest.skip(f"нет реального документа для приёмки: {source}")

    document = parse_pdf(source)
    report = RuleEngine(load_profile_ruleset("urgpu")).check(document)
    assert document.page_count.total_pages == pages
    assert len(document.blocks) == blocks
    assert len(report.violations) == violations

    out = tmp_path / "annotated.pdf"
    result = annotate_pdf(str(source), str(out), parsed=report)
    assert result.findings_total == violations
    assert result.findings_unplaced == unplaced
    assert result.findings_anchored == violations - unplaced
    assert result.is_complete
    assert all(item.reason == "no_block_id" for item in result.unplaced)
    assert len(result.groups) >= 1

    original = pymupdf.open(str(source))
    annotated = pymupdf.open(str(out))
    try:
        assert annotated.page_count == pages
        assert [
            annotated[index].get_text() for index in range(pages)
        ] == [original[index].get_text() for index in range(pages)]
    finally:
        original.close()
        annotated.close()

    annots = _annotations(out)
    highlights = [item for item in annots if item[1] == "Highlight"]
    stickers = [item for item in annots if item[1] == "Text"]
    assert len(highlights) >= len(result.groups)
    assert len(stickers) == 1
    assert stickers[0][0] == 0
    assert stickers[0][2]["content"].startswith("Замечания без точного места:")

    reparsed = parse_pdf(out)
    assert len(reparsed.blocks) == blocks
    assert [
        getattr(block, "text_raw", None) for block in reparsed.blocks
    ] == [getattr(block, "text_raw", None) for block in document.blocks]
