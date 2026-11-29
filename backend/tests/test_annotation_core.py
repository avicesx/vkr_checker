"""Проверки ядра аннотаций: группировка, тексты, сводка и фасад.

Тесты не открывают DOCX/PDF и не поднимают БД: ядро работает с объектами
нарушений и резолвером адресов, поэтому проверяется на синтетических
``SimpleNamespace``. Настоящие локаторы и писатели проверяются в
``test_annotation_docx.py``/``test_annotation_pdf.py`` своих веток.

Главный инвариант, который стерегут тесты: ни одна находка не теряется.
``findings_anchored + findings_unplaced == findings_total`` — иначе замечание
нормоконтроля молча исчезнет из документа.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from annotation import annotate
from annotation.grouping import group_key_for, group_violations, table_key_for
from annotation.models import (
    REASON_NO_BLOCK_ID,
    REASON_UNRESOLVED_ADDRESS,
    AnnotationError,
    AnnotationGroup,
    AnnotationOptions,
    AnnotationResult,
    Granularity,
    SummaryMode,
    UncheckedRule,
    UnplacedFinding,
)
from annotation.summary import (
    FORMAT_LIMIT_LABEL,
    NO_OBJECTS_LABEL,
    build_unplaced_summary,
    collect_unchecked,
    format_summary_line,
    format_unchecked_block,
    summary_from_result,
)
from annotation.text import (
    KIND_LABELS,
    cell_coordinates,
    count_kinds,
    finding_kind,
    format_group_comment,
    format_location,
    kind_label,
    rule_name,
    truncate_comment,
)


def violation(
    code: str = "font",
    block_id: str | None = "p_1",
    page: int | None = 1,
    severity: str = "error",
    message: str = "Нарушение оформления.",
    expected: str = "",
    found: str = "",
    quote: str | None = None,
):
    """Синтетическое нарушение с теми полями, которые читает ядро."""
    return SimpleNamespace(
        code=code,
        severity=severity,
        message=message,
        quote=quote,
        expected_text=expected,
        found_text=found,
        location=SimpleNamespace(
            block_id=block_id,
            page_start_est=page,
            page_end_est=page,
        ),
    )


def resolver_for(*known: str, counter: list | None = None):
    """Резолвер адресов, который «находит» только перечисленные блоки."""
    accepted = set(known)

    def resolve(block_id: str) -> bool:
        if counter is not None:
            counter.append(block_id)
        return block_id in accepted

    return resolve


def test_default_options_match_document_contract() -> None:
    """По умолчанию — таблицы одним комментарием и сводка без сдвига страниц."""
    options = AnnotationOptions()
    assert options.granularity is Granularity.TABLE
    assert options.summary_mode is SummaryMode.COMMENT_ON_FIRST
    assert options.author == "Нормоконтроль"
    assert options.initials == "НК"
    assert options.max_comment_chars == 1200
    assert options.existing_comments == "skip"


def test_options_accept_strings_and_reject_unknown_values() -> None:
    """Параметры из JSON приходят строками; мусор отвергается понятной ошибкой."""
    options = AnnotationOptions(granularity="block", summary_mode="insert_block")
    assert options.granularity is Granularity.BLOCK
    assert options.summary_mode is SummaryMode.INSERT_BLOCK
    with pytest.raises(ValueError, match="existing_comments"):
        AnnotationOptions(existing_comments="append")
    with pytest.raises(ValueError, match="max_comment_chars"):
        AnnotationOptions(max_comment_chars=1)


@pytest.mark.parametrize(
    ("block_id", "expected"),
    [
        ("tbl_0001", "tbl_0001"),
        ("tbl_0001_r0_c1", "tbl_0001"),
        ("tbl_0001_r0_c1_p0", "tbl_0001"),
        ("tbl_0012_r3_c0_tbl0_r0_c0", "tbl_0012"),
        ("p_42", None),
        ("figure_0001", None),
        (None, None),
    ],
)
def test_table_key_is_prefix_before_row(block_id: str | None, expected: str | None) -> None:
    """Ключ таблицы — префикс до ``_r``; абзацы тела остаются собой."""
    assert table_key_for(block_id) == expected


def test_group_key_respects_granularity() -> None:
    """В TABLE ключ ячейки — таблица, в BLOCK — сам блок; абзац тела не меняется."""
    assert group_key_for("tbl_0001_r0_c1_p0", Granularity.TABLE) == "tbl_0001"
    assert group_key_for("tbl_0001_r0_c1_p0", Granularity.BLOCK) == "tbl_0001_r0_c1_p0"
    assert group_key_for("p_7", Granularity.TABLE) == "p_7"


def test_grouping_table_mode_collects_cells_and_keeps_order() -> None:
    """В режиме TABLE ячейки одной таблицы — одна группа, порядок — как в документе."""
    violations = [
        violation(code="font", block_id="p_1", page=1),
        violation(code="indent", block_id="tbl_0001_r0_c1_p0", page=2),
        violation(code="font", block_id="tbl_0001_r1_c2_p0", page=2),
        violation(code="alignment", block_id="p_2", page=3),
        violation(code="table_layout", block_id="tbl_0002", page=4),
    ]
    result = group_violations(
        violations,
        resolver_for("p_1", "tbl_0001_r0_c1_p0", "tbl_0001_r1_c2_p0", "p_2", "tbl_0002"),
    )

    assert [group.key for group in result.groups] == ["p_1", "tbl_0001", "p_2", "tbl_0002"]
    table = result.groups[1]
    assert len(table.findings) == 2
    assert table.anchor_block_id == "tbl_0001_r0_c1_p0"
    assert table.table_id == "tbl_0001"
    assert table.is_table
    assert table.codes == ("indent", "font")
    assert result.groups[0].table_id is None
    assert not result.groups[0].is_table
    assert result.findings_anchored == 5
    assert result.unplaced == ()
    assert result.is_complete


def test_grouping_block_mode_keeps_each_cell_separate() -> None:
    """В режиме BLOCK каждая ячейка получает свой комментарий."""
    violations = [
        violation(block_id="tbl_0001_r0_c1_p0"),
        violation(block_id="tbl_0001_r1_c2_p0"),
        violation(block_id="tbl_0001"),
    ]
    result = group_violations(
        violations,
        resolver_for("tbl_0001_r0_c1_p0", "tbl_0001_r1_c2_p0", "tbl_0001"),
        AnnotationOptions(granularity="block"),
    )

    assert [group.key for group in result.groups] == [
        "tbl_0001_r0_c1_p0",
        "tbl_0001_r1_c2_p0",
        "tbl_0001",
    ]
    assert all(group.granularity is Granularity.BLOCK for group in result.groups)
    assert all(group.table_id == "tbl_0001" for group in result.groups)
    assert result.comment_groups == 3


def test_grouping_sends_unaddressable_findings_to_summary() -> None:
    """Нет block_id или резолвер не нашёл адрес — находка уходит в unplaced."""
    violations = [
        violation(code="margin", block_id=None, page=4, message="Поля страницы меньше нормы."),
        violation(code="font", block_id="p_999", page=5, message="Нет такого блока."),
        violation(code="font", block_id="p_1", page=1),
    ]
    result = group_violations(violations, resolver_for("p_1"))

    assert len(result.groups) == 1
    assert [item.code for item in result.unplaced] == ["margin", "font"]
    assert result.unplaced[0].reason == REASON_NO_BLOCK_ID
    assert result.unplaced[0].page == 4
    assert result.unplaced[1].reason == REASON_UNRESOLVED_ADDRESS
    assert result.findings_anchored == 1
    assert result.findings_anchored + len(result.unplaced) == result.findings_total == 3
    assert result.is_complete


def test_resolver_is_called_once_per_unique_block() -> None:
    """Повторные нарушения одного блока не дёргают локатор повторно."""
    calls: list = []
    violations = [violation(block_id="p_1"), violation(block_id="p_1")]
    result = group_violations(violations, resolver_for("p_1", counter=calls))

    assert calls == ["p_1"]
    assert len(result.groups[0].findings) == 2


class _EmptyElement:
    """Пустой XML-элемент: в lxml он ложен, хотя адрес существует."""

    def __bool__(self) -> bool:
        return False


def test_resolver_counts_empty_element_as_found() -> None:
    """Пустой блок — не «нерезолвимый адрес»: писатель сам решит, куда цепляться."""
    result = group_violations(
        iter([violation(block_id="p_8"), violation(block_id="p_8")]),
        lambda block_id: _EmptyElement(),
    )

    assert result.unplaced == ()
    assert len(result.groups[0].findings) == 2


def test_grouping_keeps_first_appearance_order_for_repeated_tables() -> None:
    """Группа таблицы остаётся на месте первого появления, даже если ячейки идут вразбивку."""
    violations = [
        violation(block_id="tbl_0001_r0_c0_p0"),
        violation(block_id="p_2"),
        violation(block_id="tbl_0001_r1_c1_p0"),
    ]
    result = group_violations(
        violations,
        resolver_for("tbl_0001_r0_c0_p0", "p_2", "tbl_0001_r1_c1_p0"),
    )

    assert [group.key for group in result.groups] == ["tbl_0001", "p_2"]
    assert result.groups[0].block_ids == ("tbl_0001_r0_c0_p0", "tbl_0001_r1_c1_p0")


def test_full_comment_template() -> None:
    """Полный шаблон: строгость, проверка, сообщение, ожидание/факт, адрес, требование."""
    item = violation(
        code="font",
        block_id="p_42",
        page=3,
        severity="error",
        message="Шрифт текста не Times New Roman.",
        expected="Times New Roman, 14 пт",
        found="Times New Roman, 12 пт",
        quote="Шрифт — Times New Roman, 14 пт",
    )
    group = AnnotationGroup(key="p_42", anchor_block_id="p_42", findings=(item,))

    text = format_group_comment(group)

    assert text == (
        "Ошибка. Шрифт текста\n"
        "Шрифт текста не Times New Roman.\n"
        "Ожидается: Times New Roman, 14 пт.\n"
        "Фактически: Times New Roman, 12 пт.\n"
        "Стр. 3, блок p_42\n"
        "Требование: «Шрифт — Times New Roman, 14 пт»"
    )


def test_table_location_uses_row_and_column_not_block_id() -> None:
    """Адрес ячейки читается как «таблица, строка, колонка», без техадреса."""
    item = violation(code="table_header_format", block_id="tbl_0003_r1_c2_p0", page=4)
    assert format_location(item) == "Стр. 4, таблица 3, строка 2, колонка 3"
    assert cell_coordinates("tbl_0003_r1_c2_p0", "tbl_0003") == (1, 2)
    assert cell_coordinates("tbl_0003", "tbl_0003") == (None, None)
    assert format_location(violation(code="margin", block_id=None, page=None)) == "Стр. ?, место не указано"


def test_severity_and_rule_name_in_header() -> None:
    """Шапка берёт русское название проверки из каталога, фолбэк — сам код."""
    assert rule_name("font") == "Шрифт текста"
    assert rule_name("no_such_check") == "no_such_check"
    assert rule_name("font", rule_names={"font": "Свой шрифт"}) == "Свой шрифт"

    item = violation(code="font", severity="warning", message="Сообщение.", block_id="p_1")
    group = AnnotationGroup(key="p_1", anchor_block_id="p_1", findings=(item,))
    assert format_group_comment(group).startswith("Предупреждение. Шрифт текста\n")


def test_multiple_findings_are_numbered_and_brief_after_first() -> None:
    """Один комментарий на таблицу: полный шаблон у первой находки, дальше краткие."""
    first = violation(
        code="indent",
        block_id="tbl_0001_r0_c1_p0",
        page=2,
        message="Первая находка.",
        expected="Отступ 1,25 см",
        found="Отступ 0 см",
        quote="Абзацы начинаются с отступа",
    )
    second = violation(
        code="font",
        block_id="tbl_0001_r1_c2_p0",
        page=2,
        severity="warning",
        message="Вторая находка.",
        expected="Times New Roman",
        found="Arial",
    )
    group = AnnotationGroup(
        key="tbl_0001",
        anchor_block_id="tbl_0001_r0_c1_p0",
        findings=(first, second),
        table_id="tbl_0001",
    )

    text = format_group_comment(group)

    assert text.count("Ожидается:") == 1
    assert "Требование:" in text
    assert (
        "\n\n2) Предупреждение. Шрифт текста\nВторая находка.\nФактически: Arial."
        "\nСтр. 2, таблица 1, строка 2, колонка 3" in text
    )
    assert text.index("Первая находка.") < text.index("2) Предупреждение.")


def test_comment_is_truncated_to_limit_with_ellipsis() -> None:
    """Длинный текст обрезается по границе слова и помечается многоточием."""
    item = violation(
        code="microtypography",
        message="Очень длинное сообщение " * 40,
        quote="Длинное требование " * 30,
    )
    group = AnnotationGroup(key="p_1", anchor_block_id="p_1", findings=(item,))
    options = AnnotationOptions(max_comment_chars=80)

    text = format_group_comment(group, options)

    assert len(text) <= 80
    assert text.endswith("…")
    assert "Очень длинное" in text


def test_truncate_comment_keeps_short_text_and_cuts_long_words() -> None:
    """Короткий текст не трогается; слово без пробелов режется по символу."""
    assert truncate_comment("коротко", 50) == "коротко"
    cut = truncate_comment("x" * 50, 10)
    assert cut == "x" * 9 + "…"
    assert truncate_comment("текст", 1) == ""


def test_long_quote_is_limited_to_two_hundred_chars() -> None:
    """Цитата требования не разрастается: 200 знаков — предел."""
    quote = "т" * 250
    item = violation(quote=quote)
    group = AnnotationGroup(key="p_1", anchor_block_id="p_1", findings=(item,))
    text = format_group_comment(group)
    requirement = text.splitlines()[-1]

    assert requirement.startswith("Требование: «")
    assert requirement.endswith("…»")
    assert len(requirement) == len("Требование: «") + 200 + len("»")


def test_summary_text_heading_lines_and_dedup() -> None:
    """Сводка: «N из M», строки «код — сообщение (стр. N)», повторы схлопываются."""
    unplaced = [
        UnplacedFinding(code="margin", message="Поля страницы: 15 мм", page=4),
        UnplacedFinding(code="margin", message="Поля страницы: 15 мм", page=4),
        UnplacedFinding(code="document_volume", message="Объём работы превышает норму", page=None),
    ]

    payload = build_unplaced_summary(unplaced, findings_total=10)

    assert payload.heading == "Замечания без точного места: 3 из 10"
    assert payload.findings_unplaced == 3
    assert payload.findings_total == 10
    assert payload.mode is SummaryMode.COMMENT_ON_FIRST
    assert payload.has_unplaced
    lines = payload.text.splitlines()
    assert lines[0] == "Замечания без точного места: 3 из 10"
    assert lines[2] == "margin — Поля страницы: 15 мм (стр. 4) (×2)"
    assert lines[3] == "document_volume — Объём работы превышает норму (стр. ?)"
    assert format_summary_line(payload.lines[0]) == lines[2]


def test_summary_mode_is_carried_to_format_layer() -> None:
    """Режим INSERT_BLOCK уходит в полезную нагрузку, размещение — не дело ядра."""
    payload = build_unplaced_summary(
        [UnplacedFinding(code="margin", message="Поля", page=1)],
        1,
        AnnotationOptions(summary_mode="insert_block"),
    )
    assert payload.mode is SummaryMode.INSERT_BLOCK


def test_summary_is_empty_without_unplaced() -> None:
    """Если терять нечего, сводка не создаётся вовсе."""
    payload = build_unplaced_summary([], findings_total=7)
    assert not payload.has_unplaced
    assert payload.text == ""
    assert summary_from_result(AnnotationResult(out_path="x.pdf", findings_total=7)) is None


def test_result_reports_losses() -> None:
    """Инвариант отсутствия потерь проверяется по полям результата."""
    complete = AnnotationResult(
        out_path="out.docx",
        comments_added=3,
        findings_anchored=5,
        findings_unplaced=2,
        findings_total=7,
    )
    assert complete.losses == 0
    assert complete.is_complete

    broken = AnnotationResult(out_path="out.docx", findings_anchored=4, findings_total=7)
    assert broken.losses == 3
    assert not broken.is_complete


def test_annotate_chooses_writer_by_suffix(tmp_path: Path) -> None:
    """``annotate`` делегирует по суффиксу и заполняет путь копии по умолчанию."""
    calls: list = []

    def writer(src_path, out_path, *, parsed, options):
        calls.append((src_path, out_path, parsed, options))
        return AnnotationResult(out_path="", findings_total=0)

    options = AnnotationOptions(author="Проверяющий")
    source = tmp_path / "report.docx"
    result = annotate(str(source), writer=writer, options=options)

    assert result.out_path == str(tmp_path / "report.annotated.docx")
    assert calls == [(str(source), result.out_path, None, options)]
    assert result.is_complete


def test_annotate_accepts_writer_object_and_pdf_parsed(tmp_path: Path) -> None:
    """Писатель может быть объектом с ``write``; ``parsed`` доходит до PDF-ветки."""
    seen: dict = {}

    class FakeWriter:
        def write(self, src_path, out_path, *, parsed, options):
            seen.update(path=src_path, parsed=parsed, options=options)
            return AnnotationResult(out_path=out_path)

    parsed = SimpleNamespace(pages=[])
    target = str(tmp_path / "out.pdf")
    result = annotate(str(tmp_path / "report.pdf"), target, parsed=parsed, writer=FakeWriter())

    assert result.out_path == target
    assert seen["parsed"] is parsed


def test_annotate_rejects_unknown_suffix(tmp_path: Path) -> None:
    """Неподдерживаемый формат — понятная ошибка, а не ImportError из глубин."""
    with pytest.raises(AnnotationError, match="не поддерживается"):
        annotate(str(tmp_path / "report.odt"), writer=lambda *a, **k: None)


def test_annotation_package_imports_without_office_libraries() -> None:
    """Импорт пакета не тянет python-docx и PyMuPDF: писатели подключаются лениво."""
    backend_dir = Path(__file__).resolve().parents[1]
    code = (
        "import sys, annotation;"
        "assert 'docx' not in sys.modules, sorted(m for m in sys.modules if 'docx' in m);"
        "assert 'fitz' not in sys.modules, 'fitz imported';"
        "print(annotation.annotate.__name__)"
    )
    completed = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(backend_dir),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "annotate"


def test_service_facade_maps_request_options() -> None:
    """Фасад API собирает опции из JSON-словаря и игнорирует лишние ключи."""
    from services.annotation import options_from_mapping

    options = options_from_mapping(
        {
            "granularity": "block",
            "summary_mode": "insert_block",
            "max_comment_chars": 500,
            "unexpected": "ignored",
        }
    )
    assert options.granularity is Granularity.BLOCK
    assert options.summary_mode is SummaryMode.INSERT_BLOCK
    assert options.max_comment_chars == 500
    assert options_from_mapping(None) == AnnotationOptions()


# ----------------------------------------------------------------------
# Типы находок и блок непроверенного
# ----------------------------------------------------------------------
def _assessment(rule_id: str, code: str, status: str = "not_assessed") -> SimpleNamespace:
    """Оценка правила в той форме, в какой её отдаёт ``RuleCheckReport``."""
    return SimpleNamespace(rule_id=rule_id, code=code, status=status)


def test_kind_labels_counts_and_measured_findings() -> None:
    """Тип находки читается из ``kind`` либо выводится из строгости и evidence."""
    assert KIND_LABELS == {
        "error": "Ошибка",
        "warning": "Предупреждение",
        "advice": "Совет",
    }
    findings = [
        violation(severity="error"),
        violation(severity="warning"),
        violation(severity="info"),
    ]
    assert [finding_kind(item) for item in findings] == ["error", "warning", "advice"]
    assert [kind_label(finding_kind(item)) for item in findings] == [
        "Ошибка",
        "Предупреждение",
        "Совет",
    ]
    assert count_kinds(findings) == {"error": 1, "warning": 1, "advice": 1}
    assert count_kinds([]) == {"error": 0, "warning": 0, "advice": 0}

    measured = SimpleNamespace(severity="warning", evidence="measured")
    assert finding_kind(measured) == "warning"
    assert kind_label(finding_kind(measured)) == "Предупреждение"

    explicit = SimpleNamespace(kind="advice", severity="error")
    assert finding_kind(explicit) == "advice"


def test_comment_header_marks_finding_kind() -> None:
    """Шапка комментария называет тип: ошибка, предупреждение, совет."""
    expected = {
        "error": "Ошибка. Шрифт текста",
        "warning": "Предупреждение. Шрифт текста",
        "info": "Совет. Шрифт текста",
    }
    for severity, header in expected.items():
        item = violation(code="font", severity=severity)
        group = AnnotationGroup(key="p_1", anchor_block_id="p_1", findings=(item,))
        assert format_group_comment(group).splitlines()[0] == header


def test_collect_unchecked_uses_shared_reason_and_label() -> None:
    """Непроверенное: причина и название берутся из движка, незнакомое пропускается."""
    assessments = [
        _assessment("microtypography_prose", "microtypography"),
        _assessment("microtypography_nbsp", "microtypography"),
        _assessment("caption_numbering_tables", "caption_numbering"),
        _assessment("font", "font", status="fail"),
        _assessment("no_such_rule", "no_such_rule"),
    ]

    entries = collect_unchecked(assessments, "pdf_only")

    assert [entry.rule_id for entry in entries] == [
        "microtypography_prose",
        "microtypography_nbsp",
        "caption_numbering_tables",
    ]
    assert [entry.reason for entry in entries] == [
        "format_limit",
        "format_limit",
        "no_objects",
    ]
    assert entries[0].name == "микротипографика прозы"
    assert entries[2].name == "нумерация подписей"
    assert entries[0].text  # формулировка из unchecked_hint, без префикса
    assert not entries[0].text.startswith("Не проверено")


def test_collect_unchecked_deduplicates_rules_and_uses_human_labels() -> None:
    """Повтор правила не дублируется, название берётся из реестра подписей."""
    entries = collect_unchecked(
        [
            _assessment("font_table_cells", "font"),
            _assessment("font_table_cells", "font"),
            _assessment("font_table_min", "font"),
        ],
        "pdf_only",
    )

    assert len(entries) == 2
    assert {entry.name for entry in entries} == {"шрифт в таблицах"}


def test_unchecked_block_groups_reasons_and_omits_duplicate_names() -> None:
    """Блок непроверенного: заголовок «в PDF» и две группы причин без повторов."""
    entries = (
        UncheckedRule("microtypography_prose", "микротипографика прозы", "format_limit"),
        UncheckedRule("widow_control", "висячие строки", "format_limit"),
        UncheckedRule("widow_control_body", "висячие строки", "format_limit"),
        UncheckedRule("caption_numbering_tables", "нумерация подписей", "no_objects"),
    )

    text = format_unchecked_block(entries, "pdf_only")
    lines = text.splitlines()

    assert lines[0] == "Не проверено в PDF: 4 правила"
    assert lines[1] == f"{FORMAT_LIMIT_LABEL}: микротипографика прозы; висячие строки"
    assert lines[2] == f"{NO_OBJECTS_LABEL}: нумерация подписей"
    assert text.count("висячие строки") == 1  # повтор названия не печатается


def test_summary_contains_unchecked_block_without_unplaced() -> None:
    """Непроверенное образует сводку даже без находок без точного места."""
    entries = (
        UncheckedRule("microtypography_prose", "микротипографика прозы", "format_limit"),
        UncheckedRule("caption_numbering_tables", "нумерация подписей", "no_objects"),
    )

    payload = build_unplaced_summary([], 0, unchecked=entries, parse_mode="pdf_only")

    assert payload.has_content
    assert not payload.has_unplaced
    assert payload.heading == "Не проверено в PDF: 2 правила"
    assert payload.text.splitlines()[0] == payload.heading
    assert FORMAT_LIMIT_LABEL in payload.text
    assert NO_OBJECTS_LABEL in payload.text

    result = AnnotationResult(
        out_path="out.pdf",
        unchecked=list(entries),
        parse_mode="pdf_only",
    )
    from_result = summary_from_result(result)
    assert from_result is not None
    assert from_result.has_unchecked
    assert "Не проверено в PDF" in from_result.text


def test_summary_keeps_unplaced_first_then_unchecked() -> None:
    """Порядок блоков: сначала находки без места, затем непроверенные правила."""
    payload = build_unplaced_summary(
        [UnplacedFinding(code="margin", message="Поля", page=1)],
        5,
        unchecked=[UncheckedRule("microtypography_prose", "микротипографика прозы")],
        parse_mode="pdf_only",
    )

    text = payload.text
    assert text.index("Замечания без точного места: 1 из 5") < text.index(
        "Не проверено в PDF: 1 правило"
    )
    assert payload.heading == "Замечания без точного места: 1 из 5"


def test_result_counts_by_kind_and_unchecked() -> None:
    """Счётчики по типам и непроверенное не ломают инвариант отсутствия потерь."""
    result = AnnotationResult(
        out_path="out.pdf",
        findings_anchored=6,
        findings_total=6,
        kind_counts={"error": 3, "warning": 1, "advice": 2},
        unchecked=[UncheckedRule("microtypography_prose", "микротипографика прозы")],
        parse_mode="pdf_only",
    )

    assert (result.error_count, result.warning_count, result.advice_count) == (3, 1, 2)
    assert result.unchecked_count == 1
    assert result.losses == 0
    assert result.is_complete
