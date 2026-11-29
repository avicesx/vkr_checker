"""Группировка нарушений в комментарии: по блоку или по таблице.

Модуль ничего не знает о формате документа. Правду о том, находится ли адрес
в документе, сообщает резолвер, который передаёт форматный слой:

    resolver(block_id) -> truthy | falsy

Это может быть ``DocxLocator.element_for`` (возвращает XML-элемент или
``None``) либо готовая функция ``lambda block_id: ...``. Неразрешённым адрес
считается, только если резолвер вернул ``None`` или именно ``False``: пустой
XML-элемент в lxml формально ложен, но он существует, и терять его адрес
нельзя — писатель сам решит, есть ли в блоке текст для комментария.

Режимы (``Granularity``):

* ``BLOCK`` — ключ группы равен ``block_id``: один комментарий на абзац или
  ячейку. Для ячеек ``table_id`` всё равно заполняется, чтобы текст комментария
  мог сказать «таблица N, строка R, колонка C».
* ``TABLE`` (по умолчанию) — для адресов вида ``tbl_0001_r0_c1_p0`` ключ равен
  ``tbl_0001`` (префикс до ``_r``), для абзацев тела — их собственный
  ``block_id``. Находки одной таблицы получают один комментарий.

Порядок групп — порядок первого появления в списке нарушений: движок отдаёт
нарушения в порядке обхода документа, поэтому отдельная сортировка не нужна и
не должна перемешивать одинаковые страницы.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from .models import (
    REASON_NO_BLOCK_ID,
    REASON_UNRESOLVED_ADDRESS,
    AnnotationGroup,
    AnnotationOptions,
    Granularity,
    UnplacedFinding,
    block_id_of,
    code_of,
    message_of,
    page_of,
)

__all__ = [
    "AddressResolver",
    "GroupingResult",
    "group_key_for",
    "group_violations",
    "table_key_for",
]

#: Резолвер адресуемости, который передаёт форматный слой.
AddressResolver = Callable[[str], Any]

#: Адрес таблицы: ``tbl_0001`` в начале, дальше ячейка или вложенная таблица.
_TABLE_ADDRESS_RE = re.compile(r"^(?P<table>tbl_\d+)(?:_|$)", re.IGNORECASE)


def table_key_for(block_id: Optional[str]) -> Optional[str]:
    """Ключ таблицы для адреса ``tbl_NNNN...`` или ``None`` для абзаца тела.

    Для ``tbl_0001_r0_c1_p0`` возвращает ``tbl_0001``: это ровно «префикс до
    ``_r``». Для самой таблицы (``tbl_0001``) и для вложенной таблицы
    (``tbl_0001_r0_c1_tbl0_r0_c0``) ключом остаётся внешняя таблица — так
    находки не расползаются по вложенным таблицам.
    """
    if not block_id:
        return None
    match = _TABLE_ADDRESS_RE.match(block_id)
    if match is None:
        return None
    return match.group("table")


def group_key_for(block_id: str, granularity: Granularity) -> str:
    """Ключ группы для адреса при выбранной гранулярности."""
    if granularity is Granularity.BLOCK:
        return block_id
    return table_key_for(block_id) or block_id


@dataclass(frozen=True)
class GroupingResult:
    """Результат группировки: размещённые группы и ``unplaced``-находки.

    ``findings_anchored`` равно сумме находок во всех группах, поэтому
    ``findings_anchored + len(unplaced) == findings_total`` — это и есть проверка
    отсутствия потерь на уровне ядра.
    """

    groups: Tuple[AnnotationGroup, ...]
    unplaced: Tuple[UnplacedFinding, ...]
    findings_total: int

    @property
    def findings_anchored(self) -> int:
        """Сколько находок попало в группы (получат комментарий)."""
        return sum(len(group.findings) for group in self.groups)

    @property
    def comment_groups(self) -> int:
        """Сколько комментариев (групп) нужно поставить."""
        return len(self.groups)

    @property
    def is_complete(self) -> bool:
        """True, если каждая находка либо в группе, либо в ``unplaced``."""
        return self.findings_anchored + len(self.unplaced) == self.findings_total


def group_violations(
    violations: Iterable[Any],
    resolver: AddressResolver,
    options: Optional[AnnotationOptions] = None,
) -> GroupingResult:
    """Делит нарушения на группы комментариев и ``unplaced``-находки.

    :param violations: последовательность ``rule_engine.findings.Violation``
        (или совместимых объектов) в порядке обхода документа.
    :param resolver: резолвер адресуемости из форматного слоя; вызывается один
        раз на уникальный ``block_id``. ``None`` или ``False`` означают «адреса
        нет», любой другой объект (включая пустой XML-элемент) — «есть».
    :param options: параметры аннотации; важен ``granularity``. По умолчанию
        используются значения ``AnnotationOptions`` (``TABLE``).
    :return: группы в порядке первого появления и список ненайденных адресов.
    """
    options = options or AnnotationOptions()
    violations = tuple(violations)
    cache: Dict[str, bool] = {}
    buckets: Dict[str, _Bucket] = {}
    unplaced: List[UnplacedFinding] = []

    for violation in violations:
        block_id = block_id_of(violation)
        if not block_id:
            unplaced.append(_unplaced(violation, REASON_NO_BLOCK_ID))
            continue
        if not _is_resolvable(block_id, resolver, cache):
            unplaced.append(_unplaced(violation, REASON_UNRESOLVED_ADDRESS))
            continue

        key = group_key_for(block_id, options.granularity)
        bucket = buckets.get(key)
        if bucket is None:
            bucket = _Bucket(key=key, anchor_block_id=block_id)
            buckets[key] = bucket
        bucket.findings.append(violation)

    groups = tuple(
        AnnotationGroup(
            key=bucket.key,
            anchor_block_id=bucket.anchor_block_id,
            findings=tuple(bucket.findings),
            granularity=options.granularity,
            table_id=table_key_for(bucket.key),
        )
        for bucket in buckets.values()
    )
    return GroupingResult(
        groups=groups,
        unplaced=tuple(unplaced),
        findings_total=len(violations),
    )


@dataclass
class _Bucket:
    """Накопитель находок одной группы до сборки ``AnnotationGroup``."""

    key: str
    anchor_block_id: str
    findings: List[Any] = field(default_factory=list)


def _is_resolvable(block_id: str, resolver: AddressResolver, cache: Dict[str, bool]) -> bool:
    """Проверяет адрес через резолвер, кэшируя ответ по ``block_id``."""
    try:
        return cache[block_id]
    except KeyError:
        resolved = resolver(block_id)
        found = resolved is not None and resolved is not False
        cache[block_id] = found
        return found


def _unplaced(violation: Any, reason: str) -> UnplacedFinding:
    """Собирает запись сводки по находке, которой не нашлось места."""
    return UnplacedFinding(
        code=code_of(violation),
        message=message_of(violation),
        page=page_of(violation),
        reason=reason,
    )
