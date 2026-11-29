"""Фасад аннотаций для API и воркера: разбор → правила → форматный писатель.

Сервис — единственная точка входа для слоёв, которые не должны знать, DOCX перед
ними или PDF. Он сам выбирает режим разбора по суффиксу, сам загружает набор
правил (профиль вуза, базовый набор или JSON-файл) и передаёт писателю готовую
пару «разбор + нарушения». Обратно всегда возвращается один и тот же
``AnnotationResult``: счётчики, группы, сводка и предупреждения не зависят от
формата.

Готовые данные можно передать снаружи — это нужно API, когда разбор уже лежит в
JSON, и тестам, когда нарушения сконструированы вручную:

* ``parsed`` — ``ParsedDocument`` или отчёт движка (``RuleCheckReport``); из
  отчёта берутся нарушения, а документ при необходимости разбирается заново;
* ``violations`` — явный список находок; тогда движок не запускается вовсе.

Офисные библиотеки (python-docx, PyMuPDF) здесь не импортируются: писатель
подключается лениво внутри ``annotation.annotate``, поэтому фасад импортируется
в воркере без офисного окружения.
"""
from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterable, Mapping, Optional, Tuple, Union

from annotation import annotate, unsupported_format_message
from annotation.models import (
    AnnotationError,
    AnnotationOptions,
    AnnotationResult,
    Granularity,
    SummaryMode,
)
from parser.core.schema import ParsedDocument
from rule_engine import DEFAULT_RULESET_PATH, RuleEngine, load_ruleset
from rule_engine.rules import RuleSet, available_profiles, load_profile_ruleset
from services.document_parsing import parse_document

__all__ = [
    "AnnotationError",
    "AnnotationOptions",
    "AnnotationResult",
    "Granularity",
    "SummaryMode",
    "annotate_document",
    "options_from_mapping",
    "resolve_ruleset",
]

logger = logging.getLogger(__name__)

#: Суффикс → режим разбора, которым фасад готовит документ по умолчанию.
_PARSE_MODE_BY_SUFFIX = {".docx": "docx_only", ".pdf": "pdf_only"}

#: Имена, которыми CLI и API обозначают базовый набор (не профиль вуза).
_BASE_RULESET_ALIASES = frozenset({"base", "default", "vkr_test", "vkr_test_rules"})

#: Что принимает ``ruleset=``: идентификатор профиля, путь к JSON или готовый набор.
RulesetSpec = Union[str, Path, RuleSet]


def annotate_document(
    src_path: str,
    out_path: Optional[str] = None,
    *,
    parsed: Any = None,
    violations: Optional[Iterable[Any]] = None,
    ruleset: Optional[RulesetSpec] = None,
    parse_mode: Optional[str] = None,
    options: Optional[AnnotationOptions] = None,
) -> AnnotationResult:
    """Аннотирует DOCX или PDF и возвращает результат прогона.

    :param src_path: исходный ``.docx`` или ``.pdf``; формат выбирается по
        суффиксу.
    :param out_path: путь копии; по умолчанию ``<имя>.annotated.<суффикс>``
        рядом с исходником.
    :param parsed: готовый ``ParsedDocument`` или отчёт движка с
        ``.violations``. Если не передан, документ разбирается здесь.
    :param violations: явный список нарушений; при передаче движок не
        запускается (пустой список — законный «нарушений нет»).
    :param ruleset: профиль (``urgpu``, ``mpgu``, ``urfu``), ``base``/``default``,
        путь к JSON набора или готовый ``RuleSet``; по умолчанию базовый набор.
    :param parse_mode: режим разбора (``docx_only``/``pdf_only``/``auto``); по
        умолчанию выводится из суффикса.
    :param options: параметры аннотации; ``None`` — значения по умолчанию
        (``TABLE`` + комментарий-сводка на первом абзаце).
    :return: ``AnnotationResult`` с едиными для форматов счётчиками.
    :raises AnnotationError: формат не поддержан, набор правил неизвестен или
        писатель недоступен.
    """
    source = Path(src_path)
    suffix = source.suffix.lower()
    if suffix not in _PARSE_MODE_BY_SUFFIX:
        raise AnnotationError(unsupported_format_message(suffix))

    document = _parsed_document(parsed)
    if document is None:
        mode = parse_mode or _PARSE_MODE_BY_SUFFIX[suffix]
        logger.info("Аннотация: разбор %s в режиме %s", source.name, mode)
        document = parse_document(source, mode=mode)

    findings = _findings_from(parsed, violations)
    if findings is None:
        active_ruleset = resolve_ruleset(ruleset)
        logger.info(
            "Аннотация: правила %s %s",
            active_ruleset.ruleset_id,
            active_ruleset.ruleset_version,
        )
        findings = tuple(RuleEngine(active_ruleset).check(document).violations)

    # Писатель получает и разбор, и готовые нарушения: DOCX-писателю нужен
    # только список, PDF-писателю ещё и документ для геометрии подсветки.
    bundle = SimpleNamespace(document=document, violations=tuple(findings))
    return annotate(str(source), out_path, parsed=bundle, options=options)


def resolve_ruleset(spec: Optional[RulesetSpec] = None) -> RuleSet:
    """Загружает набор правил по имени профиля, псевдониму базы или пути.

    :param spec: ``None``/``"base"``/``"default"`` — базовый набор; имя профиля
        из ``available_profiles()``; путь к JSON-файлу; готовый ``RuleSet``.
    :raises AnnotationError: имя неизвестно и файла по такому пути нет.
    """
    if spec is None:
        return load_ruleset(DEFAULT_RULESET_PATH)
    if isinstance(spec, RuleSet):
        return spec

    text = str(spec).strip()
    if not text:
        return load_ruleset(DEFAULT_RULESET_PATH)
    alias = text.casefold()
    if alias in _BASE_RULESET_ALIASES:
        return load_ruleset(DEFAULT_RULESET_PATH)
    profiles = available_profiles()
    if alias in profiles:
        return load_profile_ruleset(alias)

    path = Path(text)
    if path.is_file():
        return load_ruleset(path)

    known = ", ".join(("base", *profiles))
    raise AnnotationError(
        f"неизвестный набор правил {spec!r}; известны: {known} или путь к JSON-набору"
    )


def options_from_mapping(payload: Optional[Mapping[str, Any]]) -> AnnotationOptions:
    """Собирает ``AnnotationOptions`` из словаря запроса, игнорируя лишние ключи.

    API принимает JSON, где гранулярность и режим сводки приходят строками
    (``"table"``, ``"insert_block"``). Словарь с неизвестными ключами не должен
    валить запрос: лишнее отбрасывается, а неверные значения по-прежнему дают
    понятную ``ValueError`` из модели.
    """
    if not payload:
        return AnnotationOptions()
    known = {
        "granularity",
        "summary_mode",
        "author",
        "initials",
        "max_comment_chars",
        "existing_comments",
    }
    return AnnotationOptions(**{key: value for key, value in payload.items() if key in known})


def _parsed_document(parsed: Any) -> Optional[Any]:
    """Достаёт ``ParsedDocument`` из аргумента ``parsed`` (сам объект или ``.document``)."""
    if parsed is None:
        return None
    if _is_parsed_document(parsed):
        return parsed
    document = getattr(parsed, "document", None)
    if _is_parsed_document(document):
        return document
    return None


def _is_parsed_document(candidate: Any) -> bool:
    """Похож ли объект на разбор: у ``ParsedDocument`` всегда есть ``blocks``."""
    return isinstance(candidate, ParsedDocument) or (
        candidate is not None and getattr(candidate, "blocks", None) is not None
    )


def _findings_from(parsed: Any, violations: Optional[Iterable[Any]]) -> Optional[Tuple[Any, ...]]:
    """Готовые нарушения из ``violations=`` или из отчёта в ``parsed``."""
    if violations is not None:
        return tuple(violations)
    if parsed is not None and not _is_parsed_document(parsed):
        candidate = getattr(parsed, "violations", None)
        if candidate is not None:
            return tuple(candidate)
    return None
