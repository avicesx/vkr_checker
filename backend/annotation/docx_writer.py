"""DOCX-писатель аннотаций: комментарии Word в местах нарушений.

Модуль ставит комментарии штатным API python-docx 1.2
(``Document.add_comment`` → ``Run.mark_comment_range``), поэтому в документ
попадают обычные ``w:commentRangeStart`` / ``w:commentRangeEnd`` /
``w:commentReference`` и запись в ``word/comments.xml``: файл открывается в
Word и LibreOffice как обычный документ с примечаниями, без «нечитаемого
содержимого».

Откуда берутся нарушения
------------------------

Контракт писателя (``annotation/__init__.py``) передаёт только пути и
``options``, поэтому список нарушений писатель добывает сам, по порядку:

1. явный аргумент ``violations=`` — для прямых вызовов и тестов;
2. ``violations`` у объекта ``parsed`` — так работает штатный путь через
   фасад: ``annotate_docx(src, out, parsed=report)``, где ``report`` —
   ``RuleCheckReport`` движка;
3. ``parsed`` с блоками парсера (``ParsedDocument`` или
   ``SimpleNamespace(document=parsed_document, violations=[...])``) — движок
   проверяет уже разобранный документ, второй разбор не нужен;
4. ничего не передали — писатель сам разбирает файл и гоняет набор правил по
   умолчанию (``DEFAULT_RULESET_PATH``), чтобы ``annotate_docx(src)`` работал
   без подготовки.

Профиль правил (например, УрГПУ) выбирает вызывающий: он передаёт готовый
отчёт движка в ``parsed``. Писатель правила не выбирает.

Куда ставится комментарий
-------------------------

Адрес блока переводит ``DocxLocator`` (``annotation/docx_locator.py``).
Комментарий цепляется ко всем ``w:r`` с текстом у абзаца-адресата — тогда
подсвечен весь абзац, а не первое слово. Ран без ``w:t`` в диапазон не
попадает: иначе диапазон получается нулевой длины, комментарий виден в панели
рецензирования, но не подсвечивает ни одного символа. Если у абзаца текста нет
вообще, берётся следующий абзац с текстом — в том же блоке, в исходной ячейке
вертикального объединения или в блоке после адреса.

Два комментария на одних и тех же ранах дают перекрещивание диапазонов
(``start₁ … start₂ … end₁ … end₂``), которое Word показывает как наложение.
Поэтому, если абзац-адресат уже занят другой группой, его последний текстовый
ран делится по границе текста: первый комментарий остаётся на голове, второй
получает хвост. Текст документа при этом не меняется (сумма ``w:t`` та же), а
диапазоны становятся непересекающимися — комментарий остаётся на своём месте,
вместо того чтобы уехать в другой абзац или потеряться. Если текст поделить
нельзя (один символ на весь абзац), группа переезжает на следующий свободный
абзац того же контейнера, а когда и такого нет — находка уходит в сводку с
причиной ``empty_anchor``. Молча ничего не теряется: писатель проверяет
инвариант ``anchored + unplaced == total``.

Сводка в начале документа размещается по ``options.summary_mode``:
``COMMENT_ON_FIRST`` — комментарий к первому абзацу тела с ранами (текст
документа не меняется); ``INSERT_BLOCK`` — служебный абзац перед первым
элементом тела со стилем ``SUMMARY_STYLE_NAME`` (видно без панели
комментариев, но страницы сдвигаются).

Повторная аннотация
-------------------

``options.existing_comments``:

* ``skip`` (по умолчанию) — если в документе уже есть комментарии автора
  ``options.author``, файл копируется без изменений, а в ``warnings``
  попадает предупреждение;
* ``replace`` — удаляются только свои диапазоны
  (``commentRangeStart``/``commentRangeEnd``/``commentReference``) и свои
  записи из ``comments.xml``; чужие комментарии и их диапазоны остаются на
  месте. Служебный абзац сводки удаляется вместе со своими комментариями.

Поиск существующих комментариев идёт через
``document.part.part_related_by(RT.COMMENTS)``, а не через ``document.comments``:
второй создаёт пустую часть ``comments.xml`` даже при чтении.
"""
from __future__ import annotations

import shutil
from copy import deepcopy
from pathlib import Path
from typing import Any, Iterable, Iterator, List, Optional, Sequence, Set, Tuple

from docx.enum.style import WD_STYLE_TYPE
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.text.paragraph import Paragraph
from docx.text.run import Run

from .docx_locator import (
    DocxLocator,
    element_text,
    has_visible_text,
    local_name,
    own_run_elements,
)
from .grouping import AnnotationGroup, group_violations
from .models import (
    EXISTING_COMMENTS_REPLACE,
    REASON_EMPTY_ANCHOR,
    AnnotationOptions,
    AnnotationResult,
    SummaryMode,
    UncheckedRule,
    UnplacedFinding,
    code_of,
    message_of,
    page_of,
)
from .summary import SummaryPayload, build_unplaced_summary, collect_unchecked
from .text import count_kinds, format_group_comment

__all__ = [
    "SUMMARY_HEADING_PREFIX",
    "SUMMARY_STYLE_ID",
    "SUMMARY_STYLE_NAME",
    "DocxWriter",
    "get_writer",
    "write",
]

#: Имя стиля служебного абзаца сводки (видно в списке стилей Word).
SUMMARY_STYLE_NAME = "Нормоконтроль. Сводка"
#: Идентификатор стиля — латиницей, чтобы не зависеть от локали Word.
SUMMARY_STYLE_ID = "NormokontrolSummary"
#: Начало текста сводки: страховка для поиска служебного абзаца без стиля.
SUMMARY_HEADING_PREFIX = "Замечания без точного места:"

#: Теги, которыми Word связывает текст с записью в comments.xml.
_COMMENT_RANGE_TAGS = ("commentRangeStart", "commentRangeEnd", "commentReference")


def _comment_anchor_paragraphs(element: Any) -> Tuple[Any, ...]:
    """Абзацы, к которым можно прицепить комментарий внутри блока.

    Для ``w:p`` — сам абзац. Для ячейки или таблицы — их абзацы в порядке
    документа, кроме вложенных в другие абзацы (абзацы надписей
    ``w:txbxContent`` живут в своей графической части, и диапазон через их
    границу делать не нужно).
    """
    if local_name(element) == "p":
        return (element,)
    paragraphs = []
    for paragraph in element.iter(qn("w:p")):
        if any(local_name(ancestor) == "p" for ancestor in paragraph.iterancestors()):
            continue
        paragraphs.append(paragraph)
    return tuple(paragraphs)


def _runs_with_text(paragraph: Any) -> Tuple[Any, ...]:
    """Раны абзаца, в которых есть текст (``w:t``).

    Ран без ``w:t`` (например, ``<w:r><w:rPr/></w:r>``) диапазон не образует:
    комментарий к нему Word показывает в панели рецензирования, но не
    подсвечивает ни одного символа. Такие раны отбрасываются — это и есть
    исправление нулевых диапазонов (дефект D-2).
    """
    return tuple(
        run for run in own_run_elements(paragraph) if any(True for _ in run.iter(qn("w:t")))
    )


def _paragraph_run_proxies(paragraph: Any) -> Tuple[Run, ...]:
    """Раны абзаца в обёртках python-docx: голые lxml-элементы API не принимает.

    Возвращаются только раны, в которых есть ``w:t`` (в том числе из одних
    пробелов — такой диапазон непустой). Пустой результат означает «этот абзац
    комментарий не удержит».
    """
    runs = _runs_with_text(paragraph)
    if not runs:
        return ()
    proxy = Paragraph(paragraph, None)
    return tuple(Run(run, proxy) for run in runs)


def _block_paragraph_candidates(block_id: str, locator: DocxLocator) -> Iterator[Any]:
    """Абзацы-кандидаты для адреса в порядке предпочтения.

    Сначала абзацы самого блока (для ячейки и таблицы — все их абзацы в
    порядке документа), затем исходная ячейка вертикального объединения (если
    адрес — её продолжение), затем блоки, идущие после адреса в том же
    контейнере. Выбор подходящего абзаца и учёт занятых — за ``_anchor_runs``.
    """
    element = locator.element_for(block_id)
    if element is None:
        return
    yield from _comment_anchor_paragraphs(element)
    origin = locator.origin_cell_id(block_id)
    if origin and origin != block_id:
        origin_element = locator.element_for(origin)
        if origin_element is not None:
            yield from _comment_anchor_paragraphs(origin_element)
    for block in locator.following_blocks(block_id):
        yield from _comment_anchor_paragraphs(block)


def _preferred_paragraph(block_id: str, locator: DocxLocator) -> Optional[Any]:
    """Первый абзац-адресат с видимым текстом; абзац из пробелов — только фолбэк.

    Подсветка пробелов ничего не показывает, поэтому абзац, в котором есть
    только ``w:t`` из пробелов, уступает следующему абзацу с настоящим текстом
    (дефект D-2: «абзац из пробелов/маркеров»).
    """
    whitespace_only: Optional[Any] = None
    for paragraph in _block_paragraph_candidates(block_id, locator):
        runs = _runs_with_text(paragraph)
        if not runs:
            continue
        if element_text(paragraph).strip():
            return paragraph
        if whitespace_only is None:
            whitespace_only = paragraph
    return whitespace_only


def _split_position(text: str) -> int:
    """Граница деления текста: середина, по возможности по границе слова."""
    middle = len(text) // 2
    if middle <= 0:
        return 0
    space = text.rfind(" ", 0, middle)
    return space + 1 if space > 0 else middle


def _insertion_point(run: Any) -> Any:
    """Элемент, после которого вставляется новый ран.

    Это сам ран, если на нём ещё нет маркеров комментария; иначе — последний из
    ``w:commentRangeEnd``/``w:r`` с ``w:commentReference``: новый диапазон должен
    начаться после конца предыдущего, иначе диапазоны пересекутся.
    """
    target = run
    for sibling in run.itersiblings():
        name = local_name(sibling)
        if name == "commentRangeEnd":
            target = sibling
            continue
        if name == "r" and sibling.find(qn("w:commentReference")) is not None:
            target = sibling
            continue
        break
    return target


def _split_tail_run(paragraph: Any) -> Optional[Run]:
    """Отделяет хвост текста последнего рана абзаца в новый ран.

    Word не поддерживает пересекающиеся диапазоны: два комментария на одних и
    тех же ранах дают перекрещивание (``start₁ … start₂ … end₁ … end₂``). Поэтому
    при повторном обращении к абзацу его последний текстовый ран делится по
    границе текста: первый комментарий остаётся на голове, второй получает
    хвост. Диапазоны становятся непересекающимися, а текст документа не меняется
    — сумма ``w:t`` та же.

    Возвращает ран-хвост или ``None``, если текст абзаца поделить нельзя
    (например, в ране один символ).
    """
    runs = _runs_with_text(paragraph)
    if not runs:
        return None
    run = runs[-1]
    children = [child for child in run if local_name(child) != "rPr"]
    text_index: Optional[int] = None
    for index, child in enumerate(children):
        if local_name(child) == "t" and (child.text or ""):
            text_index = index
    if text_index is None:
        return None
    text_node = children[text_index]
    text = text_node.text or ""
    cut = _split_position(text)
    if cut <= 0 or cut >= len(text):
        return None
    properties = run.find(qn("w:rPr"))
    tail = OxmlElement("w:r")
    if properties is not None:
        tail.append(deepcopy(properties))
    moved = OxmlElement("w:t")
    moved.set(qn("xml:space"), "preserve")
    moved.text = text[cut:]
    tail.append(moved)
    for child in children[text_index + 1 :]:
        run.remove(child)
        tail.append(child)
    text_node.text = text[:cut]
    _insertion_point(run).addnext(tail)
    return Run(tail, Paragraph(paragraph, None))


def _anchor_runs(
    block_id: str,
    locator: DocxLocator,
    used: Optional[Set[int]] = None,
) -> Optional[Tuple[Run, ...]]:
    """Ищет раны для адреса: предпочтительный абзац, при занятости — его хвост.

    ``used`` — идентификаторы абзацев, уже занятых комментариями этого
    прогона. Абзац-адресат не должен получать второй полный диапазон: два
    диапазона на одних и тех же ранах перекрещиваются (дефект D-8), поэтому
    повторная группа забирает хвост текста абзаца (``_split_tail_run``), а если
    текст уже неделим — следующий свободный абзац того же контейнера.

    Возвращает ``None``, если прицепиться не к чему; вызывающая сторона тогда
    отправляет находки в сводку с причиной ``empty_anchor``.
    """
    taken = used if used is not None else set()
    paragraph = _preferred_paragraph(block_id, locator)
    if paragraph is None:
        return None
    if id(paragraph) not in taken:
        taken.add(id(paragraph))
        runs = _paragraph_run_proxies(paragraph)
        if runs:
            return runs
    tail = _split_tail_run(paragraph)
    if tail is not None:
        return (tail,)
    for candidate in _block_paragraph_candidates(block_id, locator):
        if id(candidate) in taken:
            continue
        runs = _paragraph_run_proxies(candidate)
        if not runs:
            continue
        taken.add(id(candidate))
        return runs
    return None


class DocxWriter:
    """Писатель DOCX: комментарии Word на группы находок и сводку.

    Объект без состояния — параметры приходят в ``write``; список нарушений
    можно зафиксировать в конструкторе (``DocxWriter(violations=[...])``), это
    удобно для API и воркера, где отчёт движка уже посчитан.
    """

    def __init__(self, *, violations: Optional[Iterable[Any]] = None) -> None:
        """Создаёт писателя; ``violations`` — необязательный готовый список."""
        self._violations = tuple(violations) if violations is not None else None

    # ---------------------------------------------------------------- запись

    def write(
        self,
        src_path: str,
        out_path: str,
        *,
        parsed: Any = None,
        options: Optional[AnnotationOptions] = None,
        violations: Optional[Iterable[Any]] = None,
    ) -> AnnotationResult:
        """Пишет аннотированную копию ``src_path`` в ``out_path``.

        :param src_path: исходный ``.docx`` (не изменяется).
        :param out_path: путь копии с комментариями.
        :param parsed: ``RuleCheckReport`` или ``ParsedDocument`` — источник
            нарушений (см. модульный docstring); ``None`` — писатель проверит
            файл набором правил по умолчанию.
        :param options: параметры аннотации; ``None`` — значения по умолчанию.
        :param violations: явный список нарушений; приоритетнее ``parsed``.
        :return: ``AnnotationResult`` с числом комментариев, размещёнными
            группами, сводкой и предупреждениями.
        :raises AnnotationError: не удалось получить список нарушений.
        """
        options = options or AnnotationOptions()
        source = Path(src_path)
        target = Path(out_path)
        findings, assessments = self._resolve_inputs(source, parsed, violations)
        unchecked = collect_unchecked(assessments, "docx_only")
        kind_counts = count_kinds(findings)
        locator = DocxLocator(str(source))
        document = locator.document

        own_ids = _own_comment_ids(document, options.author)
        if own_ids and options.existing_comments != EXISTING_COMMENTS_REPLACE:
            _copy_without_changes(source, target)
            return AnnotationResult(
                out_path=str(target),
                comments_added=0,
                findings_total=0,
                warnings=[
                    "в документе уже есть комментарии автора "
                    f"«{options.author}» ({len(own_ids)}); режим skip — файл скопирован "
                    "без изменений, аннотация не выполнялась. "
                    "Для переаннотации выберите existing_comments='replace'."
                ],
            )

        warnings: List[str] = []
        if own_ids:
            removed = _remove_own_comments(document, own_ids)
            warnings.append(
                f"режим replace: удалены свои комментарии ({removed} записей) "
                "и их диапазоны; чужие комментарии не тронуты"
            )

        grouping = group_violations(findings, locator.element_for, options)
        placed: List[AnnotationGroup] = []
        unplaced: List[UnplacedFinding] = list(grouping.unplaced)
        comments_added = 0
        used: Set[int] = set()
        for group in grouping.groups:
            runs = _anchor_runs(group.anchor_block_id, locator, used)
            if not runs:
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
            document.add_comment(
                runs,
                text=format_group_comment(group, options),
                author=options.author,
                initials=options.initials,
            )
            placed.append(group)
            comments_added += 1

        summary_comments, summary_warning = self._place_summary(
            locator, unplaced, grouping.findings_total, options, used, unchecked
        )
        comments_added += summary_comments
        if summary_warning:
            warnings.append(summary_warning)

        anchored = sum(len(group.findings) for group in placed)
        findings_total = int(grouping.findings_total)
        result = AnnotationResult(
            out_path=str(target),
            comments_added=comments_added,
            findings_anchored=anchored,
            findings_unplaced=len(unplaced),
            findings_total=findings_total,
            groups=placed,
            unplaced=unplaced,
            warnings=warnings,
            kind_counts=kind_counts,
            unchecked=list(unchecked),
            parse_mode="docx_only",
        )
        if not result.is_complete:  # страховка: находка не должна исчезать молча
            raise AnnotationError(
                "внутренняя ошибка аннотации DOCX: "
                f"размещено {anchored} + в сводке {len(unplaced)} != всего {findings_total}"
            )
        target.parent.mkdir(parents=True, exist_ok=True)
        document.save(str(target))
        return result

    # -------------------------------------------------------------- нарушения

    def _resolve_inputs(
        self,
        source: Path,
        parsed: Any,
        violations: Optional[Iterable[Any]],
    ) -> Tuple[List[Any], List[Any]]:
        """Достаёт нарушения и оценки правил: аргументы, отчёт или свой прогон.

        Оценки (``assessments``) нужны для списка непроверенного; если
        нарушения передали явно, оценок нет — придумывать непроверенное для
        чужого списка нельзя.
        """
        if violations is not None:
            return list(violations), _assessments_of(parsed)
        if self._violations is not None:
            return list(self._violations), []
        if parsed is not None:
            found = getattr(parsed, "violations", None)
            if found is not None:
                return list(found), _assessments_of(parsed)
            if isinstance(parsed, (list, tuple)):
                return list(parsed), []
            document = getattr(parsed, "document", parsed)
            if getattr(document, "blocks", None) is not None:
                report = _check_parsed(document)
                return list(getattr(report, "violations", None) or []), list(
                    getattr(report, "assessments", None) or []
                )
        report = _check_source(source)
        return list(getattr(report, "violations", None) or []), list(
            getattr(report, "assessments", None) or []
        )

    # ----------------------------------------------------------------- сводка

    def _place_summary(
        self,
        locator: DocxLocator,
        unplaced: Sequence[UnplacedFinding],
        findings_total: int,
        options: AnnotationOptions,
        used: Set[int],
        unchecked: Sequence[UncheckedRule] = (),
    ) -> Tuple[int, Optional[str]]:
        """Размещает сводку; возвращает (комментариев, предупреждение).

        Сводка состоит из двух блоков: находки без точного места и правила,
        которые не проверены в этом режиме разбора. Она не создаётся, если
        обоих блоков нет, и не дублирует комментарий группы — у сводки свой
        якорь. ``used`` — абзацы, занятые комментариями групп: сводка встаёт на
        свободный, чтобы её диапазон не перекрещивался с чужим.
        """
        payload = build_unplaced_summary(
            unplaced,
            findings_total,
            options,
            unchecked=unchecked,
            parse_mode="docx_only",
        )
        if not payload.has_content:
            return 0, None
        if options.summary_mode == SummaryMode.INSERT_BLOCK:
            return self._place_summary_block(locator, payload, options)
        return self._place_summary_comment(locator, payload, options, used)

    def _place_summary_comment(
        self,
        locator: DocxLocator,
        payload: SummaryPayload,
        options: AnnotationOptions,
        used: Set[int],
    ) -> Tuple[int, Optional[str]]:
        """Комментарий-сводка на первом свободном абзаце тела с текстом."""
        document = locator.document
        whitespace_only: Optional[Tuple[Run, ...]] = None
        for element in locator.body_blocks():
            if local_name(element) != "p":
                continue
            if id(element) in used:
                continue
            runs = _paragraph_run_proxies(element)
            if not runs:
                continue
            if has_visible_text(element):
                document.add_comment(
                    runs,
                    text=payload.text,
                    author=options.author,
                    initials=options.initials,
                )
                used.add(id(element))
                return 1, None
            if whitespace_only is None:
                whitespace_only = runs
        if whitespace_only is not None:
            document.add_comment(
                whitespace_only,
                text=payload.text,
                author=options.author,
                initials=options.initials,
            )
            return 1, (
                "сводка размещена на абзаце без видимого текста: свободного "
                "абзаца с текстом в теле не нашлось"
            )
        return 0, (
            "сводку некуда разместить: в теле нет свободного абзаца с ранами "
            f"({payload.heading})"
        )

    def _place_summary_block(
        self,
        locator: DocxLocator,
        payload: SummaryPayload,
        options: AnnotationOptions,
    ) -> Tuple[int, Optional[str]]:
        """Служебный абзац-сводка перед первым элементом тела плюс комментарий к нему."""
        document = locator.document
        body = locator.body

        # Старый служебный абзац мог остаться от прогона с replace: тогда свои
        # комментарии уже удалены, а текст сводки — нет.
        _remove_summary_paragraphs(body)

        style_id = _ensure_summary_style(document)
        paragraph = _build_summary_paragraph(payload.text, style_id)
        body.insert(0, paragraph)
        runs = _paragraph_run_proxies(paragraph)
        if not runs:
            return 0, (
                "абзац-сводка вставлен, но комментарий к нему не создан: "
                "в абзаце нет ранов"
            )
        if payload.has_unplaced:
            note = f"{payload.heading}. Полный список — в тексте абзаца."
        else:
            note = f"{payload.heading}. Список правил — в тексте абзаца."
        document.add_comment(
            runs,
            text=note,
            author=options.author,
            initials=options.initials,
        )
        return 1, None


def _own_comment_ids(document: Any, author: str) -> Tuple[str, ...]:
    """Идентификаторы комментариев автора ``author`` (без ``w:val``-нормализации).

    Часть ``comments.xml`` читается напрямую: ``document.comments`` создаёт её
    при отсутствии, а нам нужно различать «комментариев нет» и «комментарии
    чужие».
    """
    comments = _comments_element(document)
    if comments is None:
        return ()
    wanted = (author or "").strip()
    ids: List[str] = []
    for comment in comments.findall(qn("w:comment")):
        if (comment.get(qn("w:author")) or "").strip() != wanted:
            continue
        identifier = (comment.get(qn("w:id")) or "").strip()
        if identifier:
            ids.append(identifier)
    return tuple(ids)


def _comments_element(document: Any) -> Optional[Any]:
    """Корневой ``w:comments`` или ``None``, если части с комментариями нет."""
    try:
        part = document.part.part_related_by(RT.COMMENTS)
    except KeyError:
        return None
    element = getattr(part, "element", None)
    if element is None or local_name(element) != "comments":
        return None
    return element


def _remove_own_comments(document: Any, ids: Iterable[str]) -> int:
    """Удаляет свои комментарии и их диапазоны; возвращает число записей.

    Диапазоны вычищаются по всему телу: ``commentRangeStart``/``commentRangeEnd``
    стоят рядом с ранами, а ``commentReference`` — внутри своего рана. Опустевший
    ран удаляется целиком, чтобы в документе не копились пустые ``w:r``.
    """
    wanted = {str(identifier).strip() for identifier in ids if str(identifier).strip()}
    removed = 0
    comments = _comments_element(document)
    if comments is not None:
        for comment in list(comments.findall(qn("w:comment"))):
            if (comment.get(qn("w:id")) or "").strip() in wanted:
                comments.remove(comment)
                removed += 1
    body = document.element.body
    for tag in _COMMENT_RANGE_TAGS:
        for element in list(body.iter(qn(f"w:{tag}"))):
            if (element.get(qn("w:id")) or "").strip() not in wanted:
                continue
            parent = element.getparent()
            if parent is None:
                continue
            parent.remove(element)
            _drop_empty_run(parent)
    return removed


def _drop_empty_run(run: Any) -> None:
    """Удаляет ран, от которого остались только свойства."""
    if local_name(run) != "r":
        return
    if any(local_name(child) not in ("rPr", "commentReference") for child in run):
        return
    parent = run.getparent()
    if parent is not None:
        parent.remove(run)


def _summary_paragraph_style(paragraph: Any) -> str:
    """``w:val`` стиля абзаца или пустая строка."""
    properties = paragraph.find(qn("w:pPr"))
    if properties is None:
        return ""
    style = properties.find(qn("w:pStyle"))
    if style is None:
        return ""
    return (style.get(qn("w:val")) or "").strip()


def _is_summary_paragraph(paragraph: Any) -> bool:
    """Служебный абзац сводки: наш стиль или узнаваемое начало текста."""
    if _summary_paragraph_style(paragraph) == SUMMARY_STYLE_ID:
        return True
    return element_text(paragraph).strip().startswith(SUMMARY_HEADING_PREFIX)


def _remove_summary_paragraphs(body: Any) -> int:
    """Удаляет служебные абзацы сводки от прошлых прогонов."""
    removed = 0
    for paragraph in list(body.iter(qn("w:p"))):
        if not _is_summary_paragraph(paragraph):
            continue
        parent = paragraph.getparent()
        if parent is not None:
            parent.remove(paragraph)
            removed += 1
    return removed


def _ensure_summary_style(document: Any) -> str:
    """Возвращает идентификатор стиля сводки, создавая его при первом прогоне."""
    for style in document.styles:
        if getattr(style, "style_id", None) == SUMMARY_STYLE_ID:
            return SUMMARY_STYLE_ID
    style = document.styles.add_style(SUMMARY_STYLE_NAME, WD_STYLE_TYPE.PARAGRAPH)
    style.element.set(qn("w:styleId"), SUMMARY_STYLE_ID)
    style.font.italic = True
    return SUMMARY_STYLE_ID


def _build_summary_paragraph(text: str, style_id: str) -> Any:
    """Собирает ``w:p`` сводки: стиль-маркер и строки через ``w:br``."""
    paragraph = OxmlElement("w:p")
    properties = OxmlElement("w:pPr")
    style = OxmlElement("w:pStyle")
    style.set(qn("w:val"), style_id)
    properties.append(style)
    paragraph.append(properties)
    for index, line in enumerate(text.split("\n")):
        if index:
            paragraph.append(_summary_run("", line_break=True))
        paragraph.append(_summary_run(line))
    return paragraph


def _summary_run(text: str, *, line_break: bool = False) -> Any:
    """Один ``w:r`` сводки: текст (с сохранением пробелов) или перевод строки."""
    run = OxmlElement("w:r")
    if line_break:
        run.append(OxmlElement("w:br"))
        return run
    node = OxmlElement("w:t")
    node.set(qn("xml:space"), "preserve")
    node.text = text
    run.append(node)
    return run


def _check_source(path: Path) -> Any:
    """Разбирает файл и гоняет набор правил по умолчанию (фолбэк без ``parsed``)."""
    from rule_engine import RuleEngine
    from rule_engine.rules import DEFAULT_RULESET_PATH, load_ruleset
    from services.document_parsing import parse_document

    document = parse_document(str(path), mode="docx_only")
    return RuleEngine(load_ruleset(DEFAULT_RULESET_PATH)).check(document)


def _check_parsed(document: Any) -> Any:
    """Проверяет уже разобранный документ набором правил по умолчанию."""
    from rule_engine import RuleEngine
    from rule_engine.rules import DEFAULT_RULESET_PATH, load_ruleset

    return RuleEngine(load_ruleset(DEFAULT_RULESET_PATH)).check(document)


def _assessments_of(parsed: Any) -> List[Any]:
    """Оценки правил из отчёта/разбора; у простого списка нарушений их нет."""
    if parsed is None or isinstance(parsed, (list, tuple)):
        return []
    if getattr(parsed, "violations", None) is not None:
        return list(getattr(parsed, "assessments", None) or [])
    return []


def _copy_without_changes(source: Path, target: Path) -> None:
    """Кладёт копию исходника рядом (режим skip: содержимое не меняется)."""
    if source.resolve() == target.resolve():
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)


def get_writer() -> DocxWriter:
    """Писатель DOCX по умолчанию: фасад ищет именно ``get_writer()``."""
    return WRITER


def write(
    src_path: str,
    out_path: str,
    *,
    parsed: Any = None,
    options: Optional[AnnotationOptions] = None,
    violations: Optional[Iterable[Any]] = None,
) -> AnnotationResult:
    """Функциональная форма ``DocxWriter.write`` для прямых вызовов."""
    return DocxWriter(violations=violations).write(
        src_path, out_path, parsed=parsed, options=options
    )


#: Готовый писатель: модуль может отдать его как ``WRITER``.
WRITER = DocxWriter()
