"""Сквозные тесты аннотатора: фасад для API, CLI и оба формата.

Проверяется то, ради чего в t5 появился единый путь: ``annotate_document`` сам
выбирает разбор по суффиксу, сам запускает движок (или принимает готовые
нарушения) и возвращает одинаково устроенный ``AnnotationResult`` для DOCX и
PDF. Синтетические документы собираются на месте python-docx и PyMuPDF, поэтому
тесты не зависят от корпуса ``manual_test``; тяжёлый прогон по пяти ВКР живёт в
``manual_test/_t5_acceptance.py``.

CLI лежит в ``manual_test`` (каталог не хранится в git), поэтому тесты CLI
пропускаются, если скрипта нет: это не повод валить весь набор.
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
CLI_PATH = BACKEND_ROOT / "manual_test" / "annotate.py"

from annotation import annotate  # noqa: E402
from annotation.models import (  # noqa: E402
    AnnotationError,
    AnnotationOptions,
    AnnotationResult,
    Granularity,
)
from parser.core.schema import ParsedDocument  # noqa: E402
from rule_engine import DEFAULT_RULESET_PATH  # noqa: E402
from services.annotation import (  # noqa: E402
    annotate_document,
    options_from_mapping,
    resolve_ruleset,
)
from services.document_parsing import parse_document  # noqa: E402
from services.rulesets import RulesetResolutionError  # noqa: E402


# ----------------------------------------------------------------------
# Помощники: синтетические документы и нарушения
# ----------------------------------------------------------------------
def _docx(path: Path) -> Path:
    """Минимальный DOCX: два абзаца текста, которые парсер видит как блоки."""
    from docx import Document

    document = Document()
    document.add_paragraph("Первый абзац с текстом.")
    document.add_paragraph("Второй абзац документа.")
    document.save(str(path))
    return path


def _pdf(path: Path) -> Path:
    """Минимальный PDF с текстовым слоем: один абзац на одной странице."""
    pymupdf = pytest.importorskip("pymupdf")
    document = pymupdf.open()
    page = document.new_page(width=595.0, height=842.0)
    page.insert_text(
        pymupdf.Point(72.0, 100.0),
        "First paragraph of the document.",
        fontsize=12.0,
    )
    document.save(str(path))
    document.close()
    return path


def _block_p(index: int) -> str:
    """Адрес абзаца в нотации парсера: ``p`` и номер с ведущими нулями."""
    return f"p_{index:05d}"


def _violation(block_id, *, message: str = "Неверный шрифт.") -> SimpleNamespace:
    """Нарушение в той форме, в какой его отдаёт ``RuleEngine``."""
    return SimpleNamespace(
        code="font",
        severity="error",
        message=message,
        quote="Первый абзац",
        expected_text="Times New Roman, 14 pt",
        found_text="Arial, 12 pt",
        location=SimpleNamespace(block_id=block_id, page_start_est=1, page_end_est=1),
    )


def _comment_count(path: Path) -> int:
    """Сколько комментариев записано в ``word/comments.xml``."""
    with zipfile.ZipFile(path) as archive:
        if "word/comments.xml" not in archive.namelist():
            return 0
        xml = archive.read("word/comments.xml").decode("utf-8")
    return xml.count("<w:comment ")


def _load_cli():
    """Загружает CLI из ``manual_test/annotate.py``; без него тест пропускается."""
    if not CLI_PATH.is_file():
        pytest.skip("CLI manual_test/annotate.py отсутствует (каталог не в git)")
    spec = importlib.util.spec_from_file_location("annotation_cli", CLI_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ----------------------------------------------------------------------
# Фасад: DOCX и PDF
# ----------------------------------------------------------------------
def test_annotate_document_docx_writes_comments(tmp_path: Path) -> None:
    """DOCX-путь: разбор, готовые нарушения, комментарии и единый результат."""
    source = _docx(tmp_path / "rabota.docx")
    out_path = tmp_path / "rabota.annotated.docx"
    parsed = parse_document(source)

    result = annotate_document(
        str(source),
        str(out_path),
        parsed=parsed,
        violations=[_violation(_block_p(1))],
    )

    assert isinstance(result, AnnotationResult)
    assert result.out_path == str(out_path)
    assert out_path.is_file()
    assert result.comments_added == 1
    assert result.findings_total == 1
    assert result.findings_anchored == 1
    assert result.findings_unplaced == 0
    assert result.losses == 0 and result.is_complete
    assert len(result.groups) == 1
    assert _comment_count(out_path) == 1
    with zipfile.ZipFile(out_path) as archive:
        comments = archive.read("word/comments.xml").decode("utf-8")
    assert "Неверный шрифт." in comments
    assert "Нормоконтроль" in comments


def test_annotate_document_pdf_highlights_and_keeps_source(tmp_path: Path) -> None:
    """PDF-путь: подсветка на странице, исходник байт-в-байт не меняется."""
    pymupdf = pytest.importorskip("pymupdf")
    source = _pdf(tmp_path / "rabota.pdf")
    out_path = tmp_path / "rabota.annotated.pdf"
    before = source.read_bytes()
    parsed = parse_document(source)

    block_id = parsed.blocks[0].block_id
    result = annotate_document(
        str(source),
        str(out_path),
        parsed=parsed,
        violations=[_violation(block_id)],
    )

    assert out_path.is_file()
    assert result.comments_added >= 1
    assert result.findings_anchored == 1
    assert result.findings_unplaced == 0
    assert result.is_complete
    assert source.read_bytes() == before, "исходный PDF не должен меняться"
    with pymupdf.open(out_path) as annotated:
        annotations = list(annotated[0].annots() or [])
    assert annotations, "на первой странице должна быть хотя бы одна аннотация"


def test_annotate_document_reuses_parsed_json_without_reparsing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Готовый разбор из JSON не запускает парсер повторно."""
    source = _docx(tmp_path / "rabota.docx")
    out_path = tmp_path / "rabota.annotated.docx"
    parsed = parse_document(source)
    restored = ParsedDocument.model_validate_json(parsed.model_dump_json())

    def forbidden(*args, **kwargs):  # noqa: ANN002, ANN003
        raise AssertionError("parse_document не должен вызываться при готовом разборе")

    monkeypatch.setattr("services.annotation.parse_document", forbidden)

    result = annotate_document(
        str(source),
        str(out_path),
        parsed=restored,
        violations=[_violation(_block_p(1))],
    )

    assert out_path.is_file()
    assert result.findings_total == result.findings_anchored == 1
    assert result.is_complete


def test_annotate_document_runs_engine_when_violations_not_given(tmp_path: Path) -> None:
    """Без готовых нарушений фасад сам загружает набор правил и считает движком."""
    source = _docx(tmp_path / "rabota.docx")
    out_path = tmp_path / "rabota.annotated.docx"

    result = annotate_document(
        str(source),
        str(out_path),
        ruleset="base",
        options=options_from_mapping({"granularity": "table"}),
    )

    assert out_path.is_file()
    assert result.findings_total == result.findings_anchored + result.findings_unplaced
    assert result.losses == 0
    assert result.is_complete


def test_annotate_document_accepts_empty_violations(tmp_path: Path) -> None:
    """Пустой список — законное «нарушений нет», а не сигнал запускать движок."""
    source = _docx(tmp_path / "rabota.docx")
    out_path = tmp_path / "rabota.annotated.docx"

    result = annotate_document(str(source), str(out_path), violations=[])

    assert out_path.is_file()
    assert result.findings_total == 0
    assert result.comments_added == 0
    assert result.is_complete


def test_annotate_document_rejects_unsupported_format(tmp_path: Path) -> None:
    """Фасад объясняет, какие форматы поддерживаются, вместо тихого копирования."""
    source = tmp_path / "rabota.txt"
    source.write_text("не документ", encoding="utf-8")

    with pytest.raises(AnnotationError, match="не поддерживается"):
        annotate_document(str(source), str(tmp_path / "out.txt"))


def test_annotate_rejects_doc_with_conversion_hint(tmp_path: Path) -> None:
    """Старый .doc не читается: обе точки входа советуют сохранить файл в .docx."""
    source = tmp_path / "старая_работа.doc"
    source.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1")

    with pytest.raises(AnnotationError) as facade_error:
        annotate_document(str(source), str(tmp_path / "out.doc"))
    facade_message = str(facade_error.value)
    assert "формат .doc не поддерживается" in facade_message
    assert "сконвертируйте" in facade_message
    assert ".docx" in facade_message

    with pytest.raises(AnnotationError) as public_error:
        annotate(str(source))
    assert str(public_error.value) == facade_message


# ----------------------------------------------------------------------
# Набор правил
# ----------------------------------------------------------------------
def test_resolve_ruleset_aliases_profiles_and_path() -> None:
    """base/default, профиль вуза и путь к JSON ведут к загруженным наборам."""
    base = resolve_ruleset("base")
    assert base.ruleset_id == "vkr-rule-engine-test"
    # Молчаливого base больше нет: отсутствие выбора — явная ошибка.
    with pytest.raises(RulesetResolutionError) as excinfo:
        resolve_ruleset(None)
    assert excinfo.value.code == "ruleset_not_selected"
    assert resolve_ruleset("default").ruleset_id == base.ruleset_id

    urgpu = resolve_ruleset("urgpu")
    assert urgpu.ruleset_id == "urgpu-vkr-profile"

    path_ruleset = resolve_ruleset(DEFAULT_RULESET_PATH)
    assert path_ruleset.ruleset_id == base.ruleset_id

    assert resolve_ruleset(urgpu) is urgpu


def test_resolve_ruleset_unknown_name_lists_available_profiles() -> None:
    """Неизвестное имя — ошибка с подсказкой, а не молчаливый базовый набор."""
    with pytest.raises(AnnotationError) as excinfo:
        resolve_ruleset("нет-такого-профиля")
    message = str(excinfo.value)
    assert "base" in message and "urgpu" in message


# ----------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------
def test_cli_annotates_document_and_prints_counters(tmp_path: Path, capsys) -> None:
    """CLI проходит весь путь и печатает счётчики прогона."""
    cli = _load_cli()
    source = _docx(tmp_path / "rabota.docx")
    out_path = tmp_path / "rabota.annotated.docx"

    exit_code = cli.main([str(source), "-o", str(out_path), "--ruleset", "base"])

    captured = capsys.readouterr()
    assert exit_code == 0
    assert out_path.is_file()
    assert "Нарушений:" in captured.out
    assert "Комментариев/аннотаций:" in captured.out
    assert "Потерь: 0" in captured.out
    assert str(out_path) in captured.out


def test_cli_reads_prepared_parsed_json(tmp_path: Path, capsys) -> None:
    """``--parsed-json`` избавляет CLI от повторного разбора документа."""
    cli = _load_cli()
    source = _docx(tmp_path / "rabota.docx")
    parsed = parse_document(source)
    parsed_json = tmp_path / "rabota.json"
    parsed_json.write_text(parsed.model_dump_json(indent=2), encoding="utf-8")
    out_path = tmp_path / "rabota.annotated.docx"

    exit_code = cli.main(
        [str(source), "-o", str(out_path), "--parsed-json", str(parsed_json), "--ruleset", "base"]
    )

    assert exit_code == 0
    assert out_path.is_file()
    captured = capsys.readouterr()
    assert "Документ: rabota.docx" in captured.out


def test_cli_reports_missing_document(tmp_path: Path, capsys) -> None:
    """Отсутствующий файл — код 2 и сообщение, без трассировки."""
    cli = _load_cli()

    exit_code = cli.main([str(tmp_path / "нет.docx")])

    captured = capsys.readouterr()
    assert exit_code == 2
    assert "не найден" in captured.err


def test_cli_prints_unplaced_reasons(tmp_path: Path, capsys) -> None:
    """Замечания без адреса печатаются с причинами, а не просто числом."""
    cli = _load_cli()
    source = _docx(tmp_path / "rabota.docx")
    out_path = tmp_path / "rabota.annotated.docx"

    cli.main([str(source), "-o", str(out_path), "--ruleset", "urgpu"])

    captured = capsys.readouterr()
    if "Без точного места: 0" not in captured.out:
        assert "причины:" in captured.out


# ----------------------------------------------------------------------
# Импорт без офисного окружения
# ----------------------------------------------------------------------
def test_facade_import_does_not_load_office_libraries() -> None:
    """Фасад импортируется в воркере, где нет python-docx и PyMuPDF."""
    code = (
        "import sys, services.annotation; "
        "print(','.join(m for m in ('docx', 'fitz', 'pymupdf') if m in sys.modules))"
    )
    completed = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(BACKEND_ROOT),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == ""


def test_annotation_result_counts_are_consistent(tmp_path: Path) -> None:
    """Табличная группировка не теряет находки и считает группы, а не находки."""
    source = _docx(tmp_path / "rabota.docx")
    out_path = tmp_path / "rabota.annotated.docx"
    parsed = parse_document(source)
    violations = [
        _violation(_block_p(1), message="Первое."),
        _violation(_block_p(1), message="Второе."),
        _violation(_block_p(2), message="Третье."),
    ]

    result = annotate_document(
        str(source),
        str(out_path),
        parsed=parsed,
        violations=violations,
        options=options_from_mapping({"granularity": "block"}),
    )

    assert result.findings_total == 3
    assert result.findings_anchored == 3
    assert result.findings_unplaced == 0
    assert len(result.groups) == 2
    assert result.comments_added == 2
    assert result.is_complete
