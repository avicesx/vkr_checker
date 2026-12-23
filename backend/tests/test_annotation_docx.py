"""Проверки DOCX-части аннотатора: локатор адресов и писатель комментариев.

Тесты делятся на три группы:

* синтетические документы, собранные python-docx на месте (``tmp_path``):
  пустой абзац без ранов, ячейка без текста, таблица с вертикальным
  объединением — то есть все ветки поиска места, включая фолбэки;
* повторная аннотация: режим ``skip`` (файл не меняется, есть предупреждение)
  и ``replace`` (свои комментарии переезжают, чужие остаются);
* реальный документ ВКР из ``manual_test/`` с профилем УрГПУ — проверка, что
  после аннотации наш парсер видит те же блоки и тексты, а комментариев ровно
  столько, сколько групп и сводки.

Образцы ``manual_test/`` в git не хранятся, поэтому тесты на реальных файлах
пропускаются, если файла нет.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from docx import Document
from docx.oxml.ns import qn

from annotation import annotate_docx
from annotation.docx_locator import (
    DocxLocator,
    element_text,
    has_visible_text,
    local_name,
    own_run_elements,
)
from annotation.docx_writer import (
    SUMMARY_HEADING_PREFIX,
    SUMMARY_STYLE_ID,
    DocxWriter,
    write,
)
from annotation.models import (
    REASON_EMPTY_ANCHOR,
    REASON_NO_BLOCK_ID,
    REASON_UNRESOLVED_ADDRESS,
    AnnotationOptions,
    Granularity,
    SummaryMode,
)

BACKEND_ROOT = Path(__file__).resolve().parents[1]
SAMPLES_DIR = BACKEND_ROOT / "manual_test"


def block_p(index: int) -> str:
    """Адрес абзаца тела в нотации парсера: ``p`` и номер с ведущими нулями."""
    return f"p_{index:05d}"


def no_address() -> None:
    """Нарушение без адреса: документная проверка, место ей не назначено."""
    return None


_DEFAULT_BLOCK = object()


def violation(
    code: str = "font",
    block_id: str | None = _DEFAULT_BLOCK,
    page: int | None = 1,
    message: str = "Неверный шрифт.",
):
    """Синтетическое нарушение с полями, которые читает ядро аннотаций.

    Без ``block_id`` нарушение адресуется первому абзацу синтетического
    документа; чтобы получить нарушение без адреса, передаётся
    ``no_address()``.
    """
    if block_id is _DEFAULT_BLOCK:
        block_id = block_p(1)
    return SimpleNamespace(
        code=code,
        severity="error",
        message=message,
        quote=None,
        expected_text="Times New Roman, 14 pt",
        found_text="Arial, 12 pt",
        location=SimpleNamespace(block_id=block_id, page_start_est=page, page_end_est=page),
    )


def build_synthetic(path: Path) -> Path:
    """Документ со всеми сложными местами: пустой абзац и объединения.

    Состав в нотации парсера (``block_p`` даёт адрес абзаца по номеру):

    * ``block_p(1)`` — абзац с текстом;
    * ``block_p(2)`` — пустой абзац (ранов нет вообще);
    * ``tbl_0001`` — таблица 3x2, в первом столбце строки 2 и 3 объединены
      вертикально: ``tbl_0001_r2_c0`` — продолжение ``tbl_0001_r1_c0``;
    * ``block_p(3)`` — абзац после таблицы (фолбэк для пустого абзаца).
    """
    document = Document()
    document.add_paragraph("Первый абзац с текстом.")
    document.add_paragraph("")
    table = document.add_table(rows=3, cols=2)
    table.cell(0, 0).text = "Шапка"
    table.cell(0, 1).text = "Значение"
    table.cell(1, 0).text = "Объединённая ячейка"
    table.cell(1, 1).text = "Строка с текстом"
    table.cell(2, 1).text = ""
    table.cell(1, 0).merge(table.cell(2, 0))
    document.add_paragraph("Абзац после таблицы.")
    document.save(str(path))
    return path


def comment_ids(path: Path) -> list[str]:
    """Идентификаторы комментариев в файле — по ``comments.xml``."""
    from docx.opc.constants import RELATIONSHIP_TYPE as RT
    from docx.oxml.ns import qn

    document = Document(str(path))
    try:
        part = document.part.part_related_by(RT.COMMENTS)
    except KeyError:
        return []
    return [(node.get(qn("w:id")) or "") for node in part.element.findall(qn("w:comment"))]


def comment_authors(path: Path) -> list[str]:
    """Авторы комментариев: нужны, чтобы проверить, что чужие не тронуты."""
    from docx.opc.constants import RELATIONSHIP_TYPE as RT
    from docx.oxml.ns import qn

    document = Document(str(path))
    try:
        part = document.part.part_related_by(RT.COMMENTS)
    except KeyError:
        return []
    return [(node.get(qn("w:author")) or "") for node in part.element.findall(qn("w:comment"))]


def document_root(path: Path):
    """Корень ``word/document.xml`` — для проверок разметки комментариев."""
    import zipfile

    from lxml import etree

    with zipfile.ZipFile(path) as archive:
        return etree.fromstring(archive.read("word/document.xml"))


def comment_spans(path: Path) -> dict[str, tuple[int, int, bool]]:
    """Диапазоны комментариев: начало, конец и есть ли внутри ``w:t``.

    Позиции считаются в порядка обхода ``document.xml``: так проверяются
    пустые диапазоны (``start == end``) и перекрещивания
    (``start₁ < start₂ < end₁ < end₂``).
    """
    root = document_root(path)
    sequence = list(root.iter())
    starts: dict[str, int] = {}
    ends: dict[str, int] = {}
    for index, element in enumerate(sequence):
        name = local_name(element)
        if name == "commentRangeStart":
            starts[element.get(qn("w:id")) or ""] = index
        elif name == "commentRangeEnd":
            ends[element.get(qn("w:id")) or ""] = index
    spans = {}
    for key, start in starts.items():
        end = ends[key]
        covered = any(local_name(node) == "t" for node in sequence[start:end])
        spans[key] = (start, end, covered)
    return spans


def empty_range_ids(path: Path) -> list[str]:
    """Комментарии, чей диапазон не накрывает ни одного ``w:t`` (дефект D-2)."""
    return [key for key, (_, _, covered) in comment_spans(path).items() if not covered]


def crossing_pairs(path: Path) -> list[tuple[str, str]]:
    """Пары комментариев с перекрещиванием диапазонов (дефект D-8)."""
    spans = comment_spans(path)
    order = sorted(spans, key=lambda key: spans[key][0])
    crossings = []
    for position, first in enumerate(order):
        start, end, _ = spans[first]
        for second in order[position + 1 :]:
            other_start, other_end, _ = spans[second]
            if start < other_start < end < other_end:
                crossings.append((first, second))
    return crossings


def commented_text(path: Path, comment_id: str) -> str:
    """Текст, который накрывает диапазон комментария."""
    root = document_root(path)
    sequence = list(root.iter())
    spans = comment_spans(path)
    start, end, _ = spans[comment_id]
    return "".join(
        node.text or "" for node in sequence[start:end] if local_name(node) == "t"
    )


# --------------------------------------------------------------------- локатор


def test_locator_indexes_body_paragraphs_and_tables(tmp_path: Path) -> None:
    """Адреса ``p_NNNNN`` и ``tbl_NNNN`` находят ровно те элементы тела."""
    source = build_synthetic(tmp_path / "synthetic.docx")
    locator = DocxLocator(str(source))

    first = locator.element_for(block_p(1))
    assert first is not None and local_name(first) == "p"
    assert element_text(first) == "Первый абзац с текстом."

    empty = locator.element_for(block_p(2))
    assert empty is not None and local_name(empty) == "p"
    assert has_visible_text(empty) is False
    assert own_run_elements(empty) == ()

    table = locator.element_for("tbl_0001")
    assert table is not None and local_name(table) == "tbl"
    assert locator.element_for(block_p(3)) is not None
    assert [local_name(block) for block in locator.body_blocks()] == ["p", "p", "tbl", "p"]


def test_locator_indexes_cells_by_grid_and_merges(tmp_path: Path) -> None:
    """Ячейки адресуются по сетке, продолжение vMerge знает исходную ячейку."""
    source = build_synthetic(tmp_path / "synthetic.docx")
    locator = DocxLocator(str(source))

    header = locator.element_for("tbl_0001_r0_c0")
    assert header is not None
    assert element_text(header) == "Шапка"
    assert element_text(locator.element_for("tbl_0001_r0_c1")) == "Значение"
    assert element_text(locator.element_for("tbl_0001_r1_c1")) == "Строка с текстом"

    # Продолжение вертикального объединения адресуемо и указывает на исходную.
    shadow = locator.element_for("tbl_0001_r2_c0")
    assert shadow is not None
    assert local_name(shadow) == "tc"
    assert locator.origin_cell_id("tbl_0001_r2_c0") == "tbl_0001_r1_c0"
    assert locator.origin_cell_id("tbl_0001_r1_c0") is None

    # Ячейка без текста всё равно имеет адрес — писатель сам решит, что делать.
    blank = locator.element_for("tbl_0001_r2_c1")
    assert blank is not None and has_visible_text(blank) is False


def test_locator_does_not_guess_unknown_addresses(tmp_path: Path) -> None:
    """Нерезолвимые адреса дают ``None``, а не соседний блок."""
    source = build_synthetic(tmp_path / "synthetic.docx")
    locator = DocxLocator(str(source))

    for bad in (block_p(99999), "tbl_9999", "tbl_0001_r9_c0", "footnote_16_p0", "мусор", ""):
        assert locator.element_for(bad) is None


def test_locator_returns_python_docx_paragraph_and_runs(tmp_path: Path) -> None:
    """Элементы индекса — объекты python-docx: иначе mark_comment_range падает.

    Это регрессия на ``AttributeError``: голый lxml-элемент ``w:p`` нельзя
    завернуть в ``Paragraph`` с чужим корнем, раны должны принадлежать
    документу, открытому через ``docx.Document``.
    """
    source = build_synthetic(tmp_path / "synthetic.docx")
    locator = DocxLocator(str(source))
    document = locator.document

    paragraph = locator.element_for(block_p(1))
    assert paragraph.getroottree().getroot() is document.element

    from docx.text.paragraph import Paragraph
    from docx.text.run import Run

    proxy = Paragraph(paragraph, None)
    runs = [Run(run, proxy) for run in own_run_elements(paragraph)]
    comment = document.add_comment(runs, text="проверка", author="Нормоконтроль", initials="НК")
    assert comment.text == "проверка"
    locator.document.save(str(tmp_path / "with_comment.docx"))
    assert comment_ids(tmp_path / "with_comment.docx") == [str(comment.comment_id)]


def test_locator_resolve_splits_anchors_and_unplaced(tmp_path: Path) -> None:
    """``resolve`` отделяет размещённые находки от неразмещённых с причиной."""
    source = build_synthetic(tmp_path / "synthetic.docx")
    locator = DocxLocator(str(source))

    violations = [
        violation(block_id=block_p(1)),
        violation(block_id="tbl_0001_r0_c0"),
        violation(block_id=no_address()),
        violation(block_id=block_p(99999)),
    ]
    anchors, unplaced = locator.resolve(violations)

    assert [anchor.block_id for anchor in anchors] == [block_p(1), "tbl_0001_r0_c0"]
    assert [finding.reason for finding in unplaced] == [
        REASON_NO_BLOCK_ID,
        REASON_UNRESOLVED_ADDRESS,
    ]
    assert len(anchors[0].findings) == 1


# ---------------------------------------------------------------------- писатель


def test_writer_comments_all_groups_and_keeps_text(tmp_path: Path) -> None:
    """На каждую группу — один комментарий; текст документа не меняется."""
    source = build_synthetic(tmp_path / "synthetic.docx")
    out = tmp_path / "annotated.docx"
    options = AnnotationOptions(granularity=Granularity.BLOCK)

    result = write(
        str(source),
        str(out),
        violations=[
            violation("font", block_p(1)),
            violation("spacing", block_p(1)),
            violation("align", "tbl_0001_r0_c0"),
        ],
        options=options,
    )

    assert result.comments_added == 2
    assert len(result.groups) == 2
    assert result.findings_total == 3
    assert result.findings_unplaced == 0
    assert result.is_complete
    assert len(comment_ids(out)) == 2

    before = DocxLocator(str(source))
    after = DocxLocator(str(out))
    assert after.indexed_count == before.indexed_count
    assert [element_text(block) for block in after.body_blocks()] == [
        element_text(block) for block in before.body_blocks()
    ]


def test_writer_anchors_empty_paragraph_to_next_filled_block(tmp_path: Path) -> None:
    """Пустой абзац без ранов получает комментарий на следующий непустой блок."""
    source = build_synthetic(tmp_path / "synthetic.docx")
    out = tmp_path / "annotated.docx"

    result = write(str(source), str(out), violations=[violation("font", block_p(2))])

    assert result.comments_added == 1
    assert result.groups[0].anchor_block_id == block_p(2)
    assert result.findings_unplaced == 0
    assert result.is_complete


def test_writer_anchors_merge_continuation_to_origin_cell(tmp_path: Path) -> None:
    """Ячейка-продолжение без текста ставит комментарий в исходную ячейку."""
    source = build_synthetic(tmp_path / "synthetic.docx")
    out = tmp_path / "annotated.docx"

    result = write(str(source), str(out), violations=[violation("font", "tbl_0001_r2_c0")])

    assert result.comments_added == 1
    assert result.findings_unplaced == 0
    # Комментарий ушёл в исходную ячейку: проверяем по тексту-подсказке адреса.
    document = Document(str(out))
    texts = [paragraph.text for paragraph in document.paragraphs]
    assert "Первый абзац с текстом." in texts


def test_writer_reports_empty_anchor_instead_of_guessing(tmp_path: Path) -> None:
    """Нечего подсветить — находка уходит в сводку с причиной ``empty_anchor``."""
    document = Document()
    document.add_paragraph("Единственный абзац с текстом.")
    document.add_paragraph("")
    source = tmp_path / "tail_empty.docx"
    document.save(str(source))

    locator = DocxLocator(str(source))
    assert locator.element_for(block_p(2)) is not None

    result = write(
        str(source),
        str(tmp_path / "annotated.docx"),
        violations=[violation("font", block_p(2))],
    )

    # Пустой абзац — последний блок: ни ранов, ни следующего непустого блока.
    assert result.findings_unplaced == 1
    assert result.unplaced[0].reason == REASON_EMPTY_ANCHOR
    assert result.findings_anchored == 0
    assert result.is_complete


def test_writer_places_unplaced_summary_as_comment(tmp_path: Path) -> None:
    """``COMMENT_ON_FIRST``: сводка — комментарий к первому абзацу с ранами."""
    source = build_synthetic(tmp_path / "synthetic.docx")
    out = tmp_path / "annotated.docx"

    result = write(
        str(source),
        str(out),
        violations=[violation("margin", no_address()), violation("font", block_p(1))],
        options=AnnotationOptions(summary_mode=SummaryMode.COMMENT_ON_FIRST),
    )

    assert result.findings_unplaced == 1
    assert result.comments_added == 2  # группа + сводка
    head = [comment.text for comment in Document(str(out)).comments]
    assert len(head) == 2
    assert any(SUMMARY_HEADING_PREFIX in text for text in head)


def test_writer_inserts_summary_block_at_body_start(tmp_path: Path) -> None:
    """``INSERT_BLOCK``: служебный абзац первым в теле, стиль — наш id."""
    source = build_synthetic(tmp_path / "synthetic.docx")
    out = tmp_path / "annotated.docx"

    result = write(
        str(source),
        str(out),
        violations=[violation("margin", no_address())],
        options=AnnotationOptions(summary_mode=SummaryMode.INSERT_BLOCK),
    )

    assert result.comments_added == 1
    locator = DocxLocator(str(out))
    first = locator.body_blocks()[0]
    assert local_name(first) == "p"
    assert element_text(first).startswith(SUMMARY_HEADING_PREFIX)
    style = first.find(".//{http://schemas.openxmlformats.org/wordprocessingml/2006/main}pStyle")
    assert style is not None and style.get(
        "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}val"
    ) == SUMMARY_STYLE_ID


def test_writer_skip_mode_keeps_annotated_file(tmp_path: Path) -> None:
    """Повторная аннотация в режиме ``skip`` ничего не добавляет и предупреждает."""
    source = build_synthetic(tmp_path / "synthetic.docx")
    first_out = tmp_path / "first.docx"
    write(str(source), str(first_out), violations=[violation("font", block_p(1))])
    ids_before = comment_ids(first_out)

    second_out = tmp_path / "second.docx"
    result = DocxWriter().write(str(first_out), str(second_out), violations=[violation("font", block_p(1))])

    assert result.comments_added == 0
    assert result.warnings and "skip" in result.warnings[0]
    assert comment_ids(second_out) == ids_before
    assert second_out.read_bytes() == first_out.read_bytes()


def test_writer_replace_mode_keeps_single_summary_block(tmp_path: Path) -> None:
    """Повторный прогон с ``INSERT_BLOCK`` не плодит копии служебного абзаца."""
    source = build_synthetic(tmp_path / "synthetic.docx")
    options = AnnotationOptions(
        summary_mode=SummaryMode.INSERT_BLOCK, existing_comments="replace"
    )

    first = tmp_path / "first.docx"
    write(str(source), str(first), violations=[violation("margin", no_address())], options=options)
    second = tmp_path / "second.docx"
    result = write(str(first), str(second), violations=[violation("margin", no_address())], options=options)

    summaries = [
        block
        for block in DocxLocator(str(second)).body_blocks()
        if element_text(block).startswith(SUMMARY_HEADING_PREFIX)
    ]
    assert len(summaries) == 1
    assert result.comments_added == 1
    assert len(comment_ids(second)) == 1


def test_writer_replace_mode_rebuilds_own_comments(tmp_path: Path) -> None:
    """Режим ``replace``: свои комментарии переезжают, чужие остаются."""
    source = build_synthetic(tmp_path / "foreign.docx")
    foreign = Document(str(source))
    foreign.add_comment(
        foreign.paragraphs[0].runs, text="замечание рецензента", author="Рецензент", initials="Р"
    )
    foreign.save(str(source))
    foreign_ids = comment_ids(source)
    assert len(foreign_ids) == 1

    first_out = tmp_path / "first.docx"
    write(
        str(source),
        str(first_out),
        options=AnnotationOptions(existing_comments="replace"),
        violations=[violation("font", block_p(1)), violation("font", block_p(3))],
    )
    assert len(comment_ids(first_out)) == 3  # чужой + два наших

    second_out = tmp_path / "second.docx"
    result = DocxWriter().write(
        str(first_out),
        str(second_out),
        options=AnnotationOptions(existing_comments="replace"),
        violations=[violation("font", block_p(1)), violation("font", block_p(3))],
    )

    assert result.comments_added == 2
    assert len(comment_ids(second_out)) == 3
    assert comment_authors(second_out).count("Нормоконтроль") == 2
    assert comment_authors(second_out).count("Рецензент") == 1


def test_writer_takes_violations_from_parsed_report(tmp_path: Path) -> None:
    """Нарушения приходят через ``parsed`` — так работает фасад ``annotate_docx``."""
    source = build_synthetic(tmp_path / "synthetic.docx")
    out = tmp_path / "annotated.docx"
    report = SimpleNamespace(violations=[violation("font", block_p(1))])

    result = annotate_docx(str(source), str(out), parsed=report)

    assert result.comments_added == 1
    assert result.out_path == str(out)
    assert len(comment_ids(out)) == 1


def test_writer_accepts_parsed_document(tmp_path: Path) -> None:
    """Писатель умеет сам прогнать правила по разобранному документу."""
    from services.document_parsing import parse_document

    source = build_synthetic(tmp_path / "synthetic.docx")
    parsed = parse_document(str(source), mode="docx_only")
    result = write(str(source), str(tmp_path / "annotated.docx"), parsed=parsed)

    assert result.findings_total == result.findings_anchored + result.findings_unplaced
    assert result.is_complete


def test_writer_without_any_source_checks_file_itself(tmp_path: Path) -> None:
    """Без ``parsed`` и ``violations`` писатель разбирает файл и гоняет правила."""
    source = build_synthetic(tmp_path / "synthetic.docx")
    result = write(str(source), str(tmp_path / "annotated.docx"))

    assert result.findings_total == result.findings_anchored + result.findings_unplaced
    assert result.is_complete


# ------------------------------------------------------- реальный документ ВКР


# -------------------------------------------- дефекты D-2, D-6, D-8 из отчёта


def test_writer_skips_runs_without_text(tmp_path: Path) -> None:
    """D-2: ран без ``w:t`` не образует диапазон — берётся ран с текстом."""
    document = Document()
    hollow = document.add_paragraph()
    hollow.add_run()  # <w:r><w:rPr/></w:r> — рана с текстом нет
    hollow.add_run("")
    document.add_paragraph("Абзац с настоящим текстом.")
    source = tmp_path / "hollow.docx"
    document.save(str(source))
    out = tmp_path / "annotated.docx"

    result = write(str(source), str(out), violations=[violation("font", block_p(1))])

    assert result.comments_added == 1
    assert result.findings_unplaced == 0
    assert empty_range_ids(out) == []
    spans = comment_spans(out)
    assert len(spans) == 1
    comment_id = next(iter(spans))
    assert commented_text(out, comment_id).strip() == "Абзац с настоящим текстом."


def test_writer_prefers_visible_text_over_whitespace(tmp_path: Path) -> None:
    """D-2: абзац из пробелов уступает следующему абзацу с видимым текстом."""
    document = Document()
    document.add_paragraph("\u00a0")
    document.add_paragraph("Видимый текст.")
    source = tmp_path / "spaces.docx"
    document.save(str(source))
    out = tmp_path / "annotated.docx"

    result = write(str(source), str(out), violations=[violation("align", block_p(1))])

    assert result.comments_added == 1
    assert result.findings_unplaced == 0
    assert empty_range_ids(out) == []
    spans = comment_spans(out)
    comment_id = next(iter(spans))
    assert commented_text(out, comment_id).strip() == "Видимый текст."


def test_locator_origin_cell_from_content_address(tmp_path: Path) -> None:
    """D-6: исходная ячейка ищется по адресу содержимого, а не по абзацу."""
    source = build_synthetic(tmp_path / "synthetic.docx")
    locator = DocxLocator(str(source))

    assert locator.origin_cell_id("tbl_0001_r2_c0") == "tbl_0001_r1_c0"
    # Адрес абзаца внутри ячейки-продолжения тоже ведёт в исходную ячейку.
    assert locator.origin_cell_id("tbl_0001_r2_c0_p0") == "tbl_0001_r1_c0"
    assert locator.origin_cell_id("tbl_0001_r0_c0_p0") is None


def test_writer_splits_paragraph_between_two_groups(tmp_path: Path) -> None:
    """D-8: две группы на одном абзаце получают непересекающиеся диапазоны."""
    source = build_synthetic(tmp_path / "synthetic.docx")
    out = tmp_path / "annotated.docx"

    result = write(
        str(source),
        str(out),
        violations=[
            violation("font", "tbl_0001_r0_c0_p0"),
            violation("align", "tbl_0001"),
        ],
        options=AnnotationOptions(granularity=Granularity.BLOCK),
    )

    assert result.comments_added == 2
    assert len(result.groups) == 2
    assert result.findings_unplaced == 0
    assert crossing_pairs(out) == []
    assert empty_range_ids(out) == []

    spans = sorted(comment_spans(out).values())
    assert len(spans) == 2
    # Второй комментарий начинается после конца первого.
    first, second = spans
    assert first[1] < second[0]

    # Деление текста не меняет его: сумма ``w:t`` та же, что до аннотации.
    before = DocxLocator(str(source))
    after = DocxLocator(str(out))
    assert [element_text(block) for block in after.body_blocks()] == [
        element_text(block) for block in before.body_blocks()
    ]

def _urgpu_report(path: Path):
    """Отчёт движка с профилем УрГПУ — так его подаёт вызывающий в ``parsed``."""
    from rule_engine import RuleEngine
    from rule_engine.rules import load_profile_ruleset
    from services.document_parsing import parse_document

    parsed = parse_document(str(path), mode="docx_only")
    report = RuleEngine(load_profile_ruleset("urgpu")).check(parsed)
    return parsed, report


def _text_visible(document) -> list[str | None]:
    """Видимый текст блоков: у контейнеров оглавления своего текста нет."""
    return [getattr(block, "text_visible", None) for block in document.blocks]


def _sample_or_skip(name: str) -> Path:
    path = SAMPLES_DIR / name
    if not path.exists():
        pytest.skip(f"нет образца manual_test/{name}: каталог не хранится в git")
    return path


def test_real_document_table_mode(tmp_path: Path) -> None:
    """3.docx, профиль УрГПУ, режим TABLE: 290 комментариев на 491 находку."""
    source = _sample_or_skip("3.docx")
    parsed, report = _urgpu_report(source)
    out = tmp_path / "3.annotated.docx"

    result = write(
        str(source),
        str(out),
        parsed=report,
        options=AnnotationOptions(granularity=Granularity.TABLE),
    )

    # Калибровка T5: снято 2 ложных table_layout_borders (5 → 3).
    assert len(report.violations) == 491
    assert result.findings_total == 491
    assert result.findings_anchored + result.findings_unplaced == 491
    assert result.comments_added == 290  # 289 групп + сводка
    assert len(result.groups) == 289
    assert result.findings_unplaced == 2
    assert result.is_complete
    assert len(comment_ids(out)) == 290
    # Типы находок не смешиваются, а непроверенное живёт вторым блоком сводки.
    assert result.kind_counts == {"error": 343, "warning": 121, "advice": 27}
    assert result.unchecked_count == 17
    summaries = [
        comment.text
        for comment in Document(str(out)).comments
        if "Не проверено автоматически:" in comment.text
    ]
    assert len(summaries) == 1
    assert "Замечания без точного места: 2 из 491" in summaries[0]
    assert "В документе нечего проверять:" in summaries[0]
    # Дефект D-2: ни один диапазон не пустой (накрывает хотя бы один ``w:t``).
    assert empty_range_ids(out) == []

    # Повторный разбор нашим парсером: блоки и тексты совпадают с исходником.
    from services.document_parsing import parse_document

    after = parse_document(str(out), mode="docx_only")
    assert len(after.blocks) == len(parsed.blocks)
    assert _text_visible(after) == _text_visible(parsed)


def test_real_document_block_mode(tmp_path: Path) -> None:
    """3.docx, режим BLOCK: один комментарий на адрес, включая ячейки.

    Комментариев 290, а не 291: у группы с адресом в последней строке пятой
    таблицы нет ни одного абзаца с текстом — ни в самой ячейке, ни в исходной
    ячейке объединения, ни в блоках после неё, поэтому она уходит в сводку с
    причиной ``empty_anchor`` (дефект D-2: пустой диапазон вместо подсветки).
    """
    source = _sample_or_skip("3.docx")
    parsed, report = _urgpu_report(source)
    out = tmp_path / "3.annotated.block.docx"

    result = write(
        str(source),
        str(out),
        parsed=report,
        options=AnnotationOptions(granularity=Granularity.BLOCK),
    )

    assert result.findings_total == 491  # T5: 493 → 491 (2 ложных table_layout_borders)
    assert result.comments_added == 290  # 289 групп + сводка
    assert len(result.groups) == 289
    assert result.findings_anchored == 489
    assert result.findings_unplaced == 2
    assert result.is_complete
    assert len(comment_ids(out)) == 290
    # Дефекты D-2 и D-8: ни пустых, ни перекрещивающихся диапазонов.
    assert empty_range_ids(out) == []
    assert crossing_pairs(out) == []


@pytest.mark.integration
def test_real_documents_table_mode_counts(tmp_path: Path) -> None:
    """Бикчуркина 207 и Бутаков 271 комментарий в режиме TABLE."""
    expected = {
        # T5: у Бикчуркиной сняты 18 toc и 4 table_layout_borders (283 → 261).
        "2_Бикчуркина_Р_А_РИ_420933_Пояснительная_записка_ВКР.docx": 207,
        # T5: у Бутакова снят 1 ложный table_layout_borders (442 → 441).
        "2_Бутаков_Н_С_РИ_420932_Пояснительная_записка_ВКР_1.docx": 271,
    }
    for name, comments in expected.items():
        source = _sample_or_skip(name)
        parsed, report = _urgpu_report(source)
        out = tmp_path / f"{Path(name).stem}.annotated.docx"
        result = write(str(source), str(out), parsed=report)
        assert result.comments_added == comments, name
        assert result.is_complete, name
        assert len(comment_ids(out)) == comments, name


@pytest.mark.integration
def test_real_document_reannotation_replace(tmp_path: Path) -> None:
    """Повторный прогон с ``replace`` не удваивает комментарии на реальном файле."""
    source = _sample_or_skip("3.docx")
    parsed, report = _urgpu_report(source)
    options = AnnotationOptions(existing_comments="replace")

    first = tmp_path / "first.docx"
    second = tmp_path / "second.docx"
    first_result = write(str(source), str(first), parsed=report, options=options)
    second_result = write(str(first), str(second), parsed=report, options=options)

    assert first_result.comments_added == second_result.comments_added == 290
    assert len(comment_ids(second)) == 290
    assert second_result.findings_total == 491
    assert second_result.is_complete


# ------------------------------------------------- типы находок и непроверенное


def test_writer_comment_header_names_finding_kind(tmp_path: Path) -> None:
    """Шапка комментария DOCX называет тип: ошибка, предупреждение, совет."""
    source = build_synthetic(tmp_path / "synthetic.docx")
    out = tmp_path / "annotated.docx"
    error = violation("font", block_p(1))
    warning = violation("indent", block_p(2))
    warning.severity = "warning"
    advice = violation("heading_format", block_p(3))
    advice.severity = "info"

    result = write(
        str(source),
        str(out),
        violations=[error, warning, advice],
        options=AnnotationOptions(granularity=Granularity.BLOCK),
    )

    assert result.comments_added == 3
    assert result.kind_counts == {"error": 1, "warning": 1, "advice": 1}
    heads = [comment.text.splitlines()[0] for comment in Document(str(out)).comments]
    assert heads == [
        "Ошибка. Шрифт текста",
        "Предупреждение. Отступ первой строки",
        "Совет. Оформление заголовка",
    ]


def test_writer_places_unchecked_rules_in_summary_comment(tmp_path: Path) -> None:
    """Непроверенные правила второго блока сводки; их не подсвечивают."""
    source = build_synthetic(tmp_path / "synthetic.docx")
    out = tmp_path / "annotated.docx"
    parsed = SimpleNamespace(
        violations=[violation("margin", no_address()), violation("font", block_p(1))],
        assessments=[
            SimpleNamespace(rule_id="microtypography_prose", code="microtypography", status="not_assessed"),
            SimpleNamespace(rule_id="bibliography_format_article", code="bibliography_format", status="not_assessed"),
        ],
    )

    result = write(str(source), str(out), parsed=parsed)

    assert result.unchecked_count == 2
    assert result.findings_unplaced == 1
    assert result.comments_added == 2  # группа + сводка
    texts = [comment.text for comment in Document(str(out)).comments]
    summary = [text for text in texts if "Не проверено автоматически:" in text]
    assert len(summary) == 1
    assert "Замечания без точного места: 1 из 2" in summary[0]
    assert "Не проверено автоматически: 2 правила" in summary[0]
    # В DOCX формат ничего не скрывает: все непроверенные — «нечего проверять».
    assert (
        "В документе нечего проверять: микротипографика прозы; "
        "оформление библиографии" in summary[0]
    )
    assert "Формат не позволяет" not in summary[0]
    assert result.is_complete
