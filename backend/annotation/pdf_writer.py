"""PDF-писатель аннотаций: подсветка нарушений и стикер-сводка.

Писатель получает готовый разбор и нарушения (или сам достаёт их из отчёта
движка), раскладывает находки по группам ядром ``annotation.grouping`` и ставит
на каждую группу highlight-аннотацию PyMuPDF:

* прямоугольники берутся у ``PdfLocator`` — это может быть один блок, несколько
  страниц разорванного абзаца или строка оглавления;
* цвет подсветки зависит от типа находки: ``error`` — красный, ``warning`` —
  жёлтый, ``advice`` — светло-голубой;
* текст аннотации собирает ``annotation.text`` (первая находка группы получает
  полный шаблон, остальные — нумерованные краткие блоки);
* автор и инициалы берутся из ``AnnotationOptions``.

Находки без адреса (документные проверки и неразрешимые ссылки) не теряются:
сводка «Замечания без точного места: N из M» ставится одним Text-стикером на
первой странице. Второй блок той же сводки — «Не проверено в PDF: N правил»:
правила, которые формат не позволяет проверить или в документе нечего
проверять. Подсветки у них нет, только список. Режим
``SummaryMode.INSERT_BLOCK`` для PDF не вставляет текст (это сдвинуло бы
страницы) — стикер ставится в любом случае.

Существующие аннотации автора: в режиме ``skip`` (по умолчанию) файл не
аннотируется — он копируется без изменений, а в ``warnings`` попадает
предупреждение с подсказкой про ``replace``; в режиме ``replace`` свои
аннотации удаляются через ``page.delete_annot`` и ставятся заново, чужие не
трогаются.

Сохранение — ``doc.save(out, garbage=3, deflate=True)``; исходный файл не
меняется, текстовый слой и число страниц сохраняются.
"""
from __future__ import annotations

import copy
import os
import re
import shutil
from dataclasses import replace
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import pymupdf

from .grouping import group_violations
from .models import (
    EXISTING_COMMENTS_REPLACE,
    AnnotationGroup,
    AnnotationOptions,
    AnnotationResult,
    REASON_EMPTY_ANCHOR,
    REASON_UNRESOLVED_ADDRESS,
    UnplacedFinding,
    block_id_of,
    code_of,
    message_of,
    page_of,
    text_value,
)
from .pdf_locator import PdfLocator
from .summary import build_unplaced_summary, collect_unchecked
from .text import count_kinds, finding_kind, format_group_comment

__all__ = [
    "KIND_COLORS",
    "NO_TEXT_LAYER_WARNING",
    "PdfWriter",
    "WRITER",
    "write",
]

#: Предупреждение для скана без текстового слоя.
NO_TEXT_LAYER_WARNING = "нет текстового слоя: аннотации не добавлены"
#: Предупреждение о режиме вставки блока: в PDF текст не вставляется.
INSERT_BLOCK_WARNING = (
    "режим вставки блока недоступен в PDF: сводка добавлена стикером на первой странице"
)
#: Предупреждение о цифровой подписи: сохранение копии её аннулирует.
SIGNED_DOCUMENT_WARNING = (
    "в документе есть цифровая подпись: сохранение копии может её аннулировать"
)

#: Цвет подсветки по типу находки — в долях RGB, как ждёт PyMuPDF.
#: Ошибка — красный, предупреждение (в том числе измеренное) — жёлтый,
#: совет — светло-голубой: на белом листе текст под ним остаётся читаемым.
KIND_COLORS: Dict[str, Tuple[float, float, float]] = {
    "error": (1.0, 0.0, 0.0),
    "warning": (1.0, 0.62, 0.0),
    "advice": (0.68, 0.85, 0.95),
}
_DEFAULT_COLOR = KIND_COLORS["warning"]
_KIND_RANK = {"advice": 1, "warning": 2, "error": 3}
#: Минимум символов текста на странице, чтобы считать её текстовой: одна-две
#: цифры колонтитула или штампа скана текстового слоя не образуют.
_MIN_TEXT_CHARS = 10
#: Отступ стикера от правого верхнего угла первой страницы, пункты.
_STICKER_MARGIN_PT = 30.0
#: Шаг между заметками в правом нижнем углу страницы, пункты.
_PAGE_NOTE_STEP_PT = 22.0

#: Проверки, у которых адрес — страница или документ целиком. Подсветка
#: первого абзаца для них бессмысленна (например, номер страницы оказывался
#: на шапке титульного листа), поэтому находка показывается заметкой в углу.
PAGE_LEVEL_CODES = frozenset(
    {
        "document_volume",
        "margin",
        "page_format",
        "page_number_position",
        "page_orientation",
    }
)


class PdfWriter:
    """Писатель PDF: ``write(src, out, parsed=..., options=...)``."""

    def write(
        self,
        src_path: str,
        out_path: str,
        *,
        parsed: Any = None,
        options: Optional[AnnotationOptions] = None,
        violations: Optional[Iterable[Any]] = None,
    ) -> AnnotationResult:
        """Аннотирует PDF и возвращает общий для форматов ``AnnotationResult``.

        :param src_path: исходный PDF; не изменяется.
        :param out_path: путь копии; родительские каталоги создаются.
        :param parsed: ``ParsedDocument``, отчёт движка (``.violations``) или
            объект с полями ``document`` и ``violations``.
        :param options: параметры аннотации; по умолчанию ``AnnotationOptions()``.
        :param violations: явный список нарушений — для прямых вызовов и тестов.
        """
        options = options or AnnotationOptions()
        source = str(src_path)
        target = str(out_path)
        document_model, findings, assessments = _resolve_inputs(source, parsed, violations)
        parse_mode = text_value(getattr(document_model, "parse_mode", "")).strip() or "pdf_only"
        unchecked = collect_unchecked(assessments, parse_mode)
        kind_counts = count_kinds(findings)

        pdf = pymupdf.open(source)
        try:
            if not _has_text_layer(pdf):
                pdf.close()
                pdf = None
                _copy_unchanged(source, target)
                unplaced = [
                    UnplacedFinding(
                        code=code_of(violation),
                        message=message_of(violation),
                        page=page_of(violation),
                        reason=REASON_UNRESOLVED_ADDRESS,
                    )
                    for violation in findings
                ]
                return AnnotationResult(
                    out_path=target,
                    comments_added=0,
                    findings_anchored=0,
                    findings_unplaced=len(unplaced),
                    findings_total=len(findings),
                    unplaced=unplaced,
                    warnings=[NO_TEXT_LAYER_WARNING],
                    kind_counts=kind_counts,
                    unchecked=list(unchecked),
                    parse_mode=parse_mode,
                )

            warnings: List[str] = []
            if _signed(pdf):
                warnings.append(SIGNED_DOCUMENT_WARNING)

            existing = _existing_author_annots(pdf, options.author)
            if existing and options.existing_comments != EXISTING_COMMENTS_REPLACE:
                # Как и в DOCX: повторная аннотация в режиме skip не выполняется,
                # иначе каждый прогон дублировал бы все подсветки.
                pdf.close()
                pdf = None
                _copy_unchanged(source, target)
                return AnnotationResult(
                    out_path=target,
                    comments_added=0,
                    findings_total=0,
                    warnings=[
                        "в документе уже есть "
                        f"{len(existing)} аннотаций автора «{options.author}»; "
                        "режим skip — файл скопирован без изменений, аннотация "
                        "не выполнялась. Для переаннотации выберите "
                        "existing_comments='replace'."
                    ],
                )
            if existing:
                _delete_annots(existing)
                warnings.append(
                    f"режим replace: удалены свои аннотации ({len(existing)}) "
                    "и поставлены заново; чужие аннотации не тронуты"
                )

            locator = PdfLocator(document_model, pdf)
            grouping = group_violations(findings, locator.resolver(), options)

            groups: List[AnnotationGroup] = []
            unplaced: List[UnplacedFinding] = list(grouping.unplaced)
            comments_added = 0
            page_note_slot = 0
            for group in grouping.groups:
                per_page = _group_rects(locator, group)
                if not per_page:
                    unplaced.extend(
                        UnplacedFinding(
                            code=code_of(finding),
                            message=message_of(finding),
                            page=page_of(finding),
                            reason=REASON_EMPTY_ANCHOR,
                        )
                        for finding in group.findings
                    )
                    continue
                content = _group_content(group, options, per_page)
                if code_of(group.findings[0]) in PAGE_LEVEL_CODES:
                    page_index = sorted(per_page)[0]
                    page = pdf[page_index]
                    point = pymupdf.Point(
                        page.rect.x1 - _STICKER_MARGIN_PT,
                        page.rect.y1
                        - _STICKER_MARGIN_PT
                        - _PAGE_NOTE_STEP_PT * page_note_slot,
                    )
                    note = page.add_text_annot(point, content, icon="Note")
                    if note is not None:
                        note.set_info(
                            title=options.author,
                            subject=options.initials,
                            content=content,
                        )
                        note.update()
                        comments_added += 1
                        page_note_slot += 1
                    groups.append(group)
                    continue
                color = KIND_COLORS.get(_group_kind(group), _DEFAULT_COLOR)
                for page_index in sorted(per_page):
                    page = pdf[page_index]
                    annot = page.add_highlight_annot(per_page[page_index])
                    if annot is None:
                        continue
                    annot.set_info(
                        title=options.author,
                        subject=options.initials,
                        content=content,
                    )
                    annot.set_colors(stroke=color)
                    annot.update()
                    comments_added += 1
                groups.append(group)

            payload = build_unplaced_summary(
                unplaced,
                grouping.findings_total,
                options,
                unchecked=unchecked,
                parse_mode=parse_mode,
            )
            if payload.has_content:
                page = pdf[0]
                point = pymupdf.Point(
                    page.rect.x1 - _STICKER_MARGIN_PT,
                    page.rect.y0 + _STICKER_MARGIN_PT,
                )
                sticker = page.add_text_annot(point, payload.text, icon="Note")
                if sticker is not None:
                    sticker.set_info(
                        title=options.author,
                        subject=options.initials,
                        content=payload.text,
                    )
                    sticker.update()
                    comments_added += 1
                if text_value(options.summary_mode) == "insert_block":
                    warnings.append(INSERT_BLOCK_WARNING)

            findings_anchored = sum(len(group.findings) for group in groups)
            result = AnnotationResult(
                out_path=target,
                comments_added=comments_added,
                findings_anchored=findings_anchored,
                findings_unplaced=len(unplaced),
                findings_total=grouping.findings_total,
                groups=groups,
                unplaced=unplaced,
                warnings=warnings,
                kind_counts=kind_counts,
                unchecked=list(unchecked),
                parse_mode=parse_mode,
            )
            _save(pdf, source, target)
            return result
        finally:
            if pdf is not None:
                pdf.close()


#: Готовый писатель для фасада ``annotation.annotate_pdf``.
WRITER = PdfWriter()


def write(
    src_path: str,
    out_path: str,
    *,
    parsed: Any = None,
    options: Optional[AnnotationOptions] = None,
    violations: Optional[Iterable[Any]] = None,
) -> AnnotationResult:
    """Функциональная обёртка над ``WRITER.write`` — для прямых вызовов."""
    return WRITER.write(
        src_path, out_path, parsed=parsed, options=options, violations=violations
    )


# ----------------------------------------------------------------------
# Входные данные: разбор и нарушения
# ----------------------------------------------------------------------
def _resolve_inputs(
    src_path: str, parsed: Any, violations: Optional[Iterable[Any]]
) -> Tuple[Any, List[Any], List[Any]]:
    """Достаёт разбор документа, нарушения и оценки правил.

    Порядок: явные ``violations`` → ``parsed.violations`` → прогон движка по
    разбору. Разбор берётся из ``parsed.document`` (отчёт), из самого ``parsed``
    (``ParsedDocument``) либо собирается из ``src_path``, если его нет. Оценки
    (``assessments``) нужны для списка непроверенного: они приходят из отчёта
    или из того же прогона движка, что и нарушения.
    """
    document = _document_of(parsed)
    findings: Optional[List[Any]] = None
    assessments: List[Any] = []
    if parsed is not None and not _is_document(parsed):
        candidate = getattr(parsed, "assessments", None)
        if candidate is not None:
            assessments = list(candidate)
    if violations is not None:
        findings = list(violations)
    elif parsed is not None and not _is_document(parsed):
        candidate = getattr(parsed, "violations", None)
        if candidate is not None:
            findings = list(candidate)

    if not _is_document(document):
        document = _parse_pdf_document(src_path)

    if findings is None:
        report = _run_default_engine(document)
        findings = list(getattr(report, "violations", None) or [])
        assessments = list(getattr(report, "assessments", None) or [])
    return document, findings, assessments


def _document_of(parsed: Any) -> Any:
    """Разбор внутри переданного объекта: ``parsed.document`` или сам объект."""
    if parsed is None:
        return None
    document = getattr(parsed, "document", None)
    if _is_document(document):
        return document
    if _is_document(parsed):
        return parsed
    return document


def _is_document(candidate: Any) -> bool:
    """Похож ли объект на ``ParsedDocument``: у него есть непустой ``blocks``."""
    return candidate is not None and getattr(candidate, "blocks", None) is not None


def _parse_pdf_document(src_path: str) -> Any:
    """Разбирает PDF тем же конвейером, что и приложение (``pdf_only``)."""
    from services.document_parsing import parse_document

    return parse_document(Path(src_path), mode="pdf_only")


def _run_default_engine(document: Any) -> Any:
    """Прогон движка по базовому ruleset — когда нарушений не передали."""
    from rule_engine import DEFAULT_RULESET_PATH, RuleEngine, load_ruleset

    return RuleEngine(load_ruleset(DEFAULT_RULESET_PATH)).check(document)


# ----------------------------------------------------------------------
# Геометрия групп и цвета
# ----------------------------------------------------------------------
def _group_rects(
    locator: PdfLocator, group: AnnotationGroup
) -> Dict[int, List[pymupdf.Rect]]:
    """Полосы подсветки группы по страницам, без повторов.

    Локатор отдаёт по полосе на каждую строку текста: PyMuPDF строит quad на
    каждый прямоугольник, поэтому подсветка идёт по строкам, как в Word, а не
    одним раздутым прямоугольником на весь абзац (находка F1 ревью). Для
    адресов без текстового слоя берётся адресный прямоугольник.
    """
    per_page: Dict[int, List[pymupdf.Rect]] = {}
    for block_id in _unique(group.block_ids):
        rects = locator.highlight_rects_for(block_id) or locator.rects_for(block_id)
        for page_index, rect in rects:
            page_rects = per_page.setdefault(page_index, [])
            if not any(_same_rect(existing, rect) for existing in page_rects):
                page_rects.append(rect)
    return {page: rects for page, rects in per_page.items() if rects}


#: Адрес записи оглавления: ``toc_NNNN_eNNN``.
_TOC_ENTRY_ADDRESS = re.compile(r"^toc_\d+_e\d+$")


def _group_content(
    group: AnnotationGroup,
    options: AnnotationOptions,
    per_page: Dict[int, List[pymupdf.Rect]],
) -> str:
    """Текст комментария группы с уточнённой страницей для записей оглавления.

    Движок ставит записи оглавления страницу начала контейнера, а сама строка
    может лежать на следующей странице (оглавление на две страницы). Тогда в
    комментарии нужна страница подсветки, иначе «Стр. 5» указывает не туда.
    """
    adjusted = _with_highlight_page(group, per_page)
    return format_group_comment(adjusted, options)


def _with_highlight_page(
    group: AnnotationGroup, per_page: Dict[int, List[pymupdf.Rect]]
) -> AnnotationGroup:
    """Копия группы, где у записей оглавления страница взята из подсветки."""
    if not per_page:
        return group
    page = min(per_page) + 1
    findings: List[Any] = []
    changed = False
    for finding in group.findings:
        address = block_id_of(finding) or ""
        if _TOC_ENTRY_ADDRESS.match(address) and page_of(finding) != page:
            findings.append(_with_page(finding, page))
            changed = True
        else:
            findings.append(finding)
    if not changed:
        return group
    return replace(group, findings=tuple(findings))


def _with_page(finding: Any, page: int) -> Any:
    """Копия нарушения с другой страницей адреса (модели и SimpleNamespace)."""
    location = getattr(finding, "location", None)
    if location is None:
        return finding
    model_copy = getattr(location, "model_copy", None)
    if callable(model_copy):
        location = model_copy(
            update={"page_start_est": page, "page_end_est": page}
        )
    else:
        try:
            location = copy.copy(location)
            location.page_start_est = page
            location.page_end_est = page
        except Exception:  # pragma: no cover - защита от неизменяемых объектов
            return finding
    finding_copy = getattr(finding, "model_copy", None)
    if callable(finding_copy):
        return finding_copy(update={"location": location})
    try:
        copied = copy.copy(finding)
        copied.location = location
        return copied
    except Exception:  # pragma: no cover - защита от неизменяемых объектов
        return finding


def _unique(values: Iterable[Any]) -> List[Any]:
    """Уникальные значения с сохранением порядка появления."""
    result: List[Any] = []
    for value in values:
        if value and value not in result:
            result.append(value)
    return result


def _same_rect(left: pymupdf.Rect, right: pymupdf.Rect) -> bool:
    """Прямоугольники совпадают с точностью до половины пункта."""
    return (
        abs(left.x0 - right.x0) < 0.5
        and abs(left.y0 - right.y0) < 0.5
        and abs(left.x1 - right.x1) < 0.5
        and abs(left.y1 - right.y1) < 0.5
    )


def _group_kind(group: AnnotationGroup) -> str:
    """Тип подсветки группы — самый тяжёлый тип её находок."""
    worst = "advice"
    for finding in group.findings:
        kind = finding_kind(finding)
        if _KIND_RANK.get(kind, 0) > _KIND_RANK.get(worst, 0):
            worst = kind
    return worst


# ----------------------------------------------------------------------
# Аннотации: поиск, удаление, сохранение
# ----------------------------------------------------------------------
def _existing_author_annots(pdf: Any, author: str) -> List[Tuple[int, Any, Any]]:
    """Аннотации документа с указанным автором: ``(страница, page, аннотация)``.

    Объект страницы возвращается вместе с аннотацией: PyMuPDF привязывает
    аннотацию к странице, и без живой ссылки на неё ``delete_annot`` падает
    с «Annot is not bound to a page».
    """
    expected = text_value(author).strip()
    if not expected:
        return []
    found: List[Tuple[int, Any, Any]] = []
    for page_index in range(pdf.page_count):
        page = pdf[page_index]
        for annot in page.annots() or []:
            info = annot.info or {}
            if text_value(info.get("title", "")).strip() == expected:
                found.append((page_index, page, annot))
    return found


def _delete_annots(annots: Sequence[Tuple[int, Any, Any]]) -> None:
    """Удаляет аннотации через ``page.delete_annot`` вместе с их страницами."""
    for _page_index, page, annot in annots:
        page.delete_annot(annot)


def _has_text_layer(pdf: Any) -> bool:
    """True, если текстовый слой есть хотя бы на половине страниц.

    Скан с проштампованными номерами страниц не считается текстовым: одна-две
    цифры на страницу не дают текстового слоя, по которому можно ставить
    осмысленную подсветку.
    """
    pages = int(pdf.page_count)
    if pages <= 0:
        return False
    with_text = 0
    for page_index in range(pages):
        if len(pdf[page_index].get_text("text").strip()) >= _MIN_TEXT_CHARS:
            with_text += 1
    return with_text * 2 >= pages


def _signed(pdf: Any) -> bool:
    """True, если в документе есть подписанные поля подписи."""
    try:
        flags = pdf.get_sigflags()
    except Exception:  # pragma: no cover - старые версии PyMuPDF
        return False
    return bool(flags and flags > 0)


def _save(pdf: Any, src_path: str, out_path: str) -> None:
    """Сохраняет копию с очисткой и сжатием; исходный файл не трогает."""
    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if _same_path(Path(src_path), target):
        temporary = target.with_name(f"{target.name}.tmp")
        pdf.save(str(temporary), garbage=3, deflate=True)
        os.replace(temporary, target)
        return
    pdf.save(str(target), garbage=3, deflate=True)


def _copy_unchanged(src_path: str, out_path: str) -> None:
    """Копирует файл как есть (скан без текстового слоя)."""
    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if _same_path(Path(src_path), target):
        return
    shutil.copyfile(src_path, target)


def _same_path(left: Path, right: Path) -> bool:
    """Один и тот же путь (без учёта регистра на Windows)."""
    if os.path.normcase(os.path.abspath(str(left))) == os.path.normcase(
        os.path.abspath(str(right))
    ):
        return True
    try:
        return left.exists() and right.exists() and left.samefile(right)
    except OSError:  # pragma: no cover - защита от странных ФС
        return False
