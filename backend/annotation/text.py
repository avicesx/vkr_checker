"""Тексты комментариев: строгость, проверка, ожидание/факт, адрес, требование.

Один комментарий описывает группу находок (см. ``grouping``). Шаблон:

    Ошибка. Шрифт текста
    В работе использован шрифт Times New Roman 12 пт.
    Ожидается: Times New Roman, 14 пт.
    Фактически: Times New Roman, 12 пт.
    Стр. 3, блок p_42
    Требование: «…»

Для находок в таблице адрес звучит как «Стр. 3, таблица 1, строка 2,
колонка 4» — без «блок», иначе проверяющему придётся искать ячейку по
непрозрачному идентификатору. Если в группе несколько находок, полный шаблон
получает первая, остальные — краткую строку с номером, кодом и своим адресом:
один комментарий на таблицу не должен вырастать в километровую простыню.

Названия проверок берутся из каталога ``app.rule_types`` по коду, чтобы
комментарий читался по-русски («Шрифт текста», а не ``font``). Импорт каталога
ленивый: ``app.rule_types`` тянет SQLAlchemy, а пакет ``annotation`` должен
импортироваться в лёгком окружении. Если каталог недоступен, остаётся сам код —
комментарий хуже, но не падает.

Длина комментария ограничена ``max_comment_chars``: длинные цитаты и сообщения
обрезаются по границе слова с многоточием. Пока текст помещается целиком,
обрезка не срабатывает и адрес не страдает.
"""
from __future__ import annotations

import re
from typing import Any, Dict, Mapping, Optional

from .models import (
    AnnotationGroup,
    AnnotationOptions,
    block_id_of,
    code_of,
    message_of,
    page_of,
    text_value,
)
from .grouping import table_key_for

__all__ = [
    "ELLIPSIS",
    "KIND_LABELS",
    "cell_coordinates",
    "count_kinds",
    "finding_kind",
    "format_finding_block",
    "format_group_comment",
    "format_location",
    "kind_label",
    "rule_name",
    "table_number",
    "truncate_comment",
]

#: Многоточие обрезки. Именно один знак: два знака съедают бюджет и выглядят
#: как опечатка в узких комментариях к ячейкам.
ELLIPSIS = "…"

#: Подписи типа находки в шапке комментария: «Ошибка», «Предупреждение»,
#: «Совет». Неизвестный тип не выдумываем, а показываем как предупреждение.
KIND_LABELS: Dict[str, str] = {
    "error": "Ошибка",
    "warning": "Предупреждение",
    "advice": "Совет",
}

#: Координаты ячейки в адресе: DOCX ``_r0_c1`` и PDF ``_r0c1``.
_CELL_RE = re.compile(r"r(\d+)_?c(\d+)")
_TRAILING_DIGITS_RE = re.compile(r"(\d+)$")

_RULE_NAMES: Optional[Dict[str, str]] = None


def rule_name(code: str, rule_names: Optional[Mapping[str, str]] = None) -> str:
    """Русское название проверки по коду; при отсутствии — сам код.

    :param code: код вида проверки (``font``, ``indent``, …).
    :param rule_names: явный каталог ``{code: name}``; нужен, чтобы тесты не
        зависели от глобального каталога. Если не задан, используется
        ``app.rule_types.RULE_TYPE_CATALOGUE``.
    """
    plain_code = text_value(code).strip()
    if not plain_code:
        return "Проверка"
    if rule_names is not None:
        return text_value(rule_names.get(plain_code)) or plain_code
    catalogue = _rule_names()
    return catalogue.get(plain_code) or plain_code


def _rule_names() -> Dict[str, str]:
    """Ленивая копия каталога проверок; при ошибке импорта — пустой словарь без кэша."""
    global _RULE_NAMES
    if _RULE_NAMES is not None:
        return _RULE_NAMES
    try:
        from app.rule_types import RULE_TYPE_CATALOGUE
    except Exception:  # noqa: BLE001 - каталог не должен ронять аннотацию
        return {}
    _RULE_NAMES = {
        text_value(spec.code): text_value(spec.name)
        for spec in RULE_TYPE_CATALOGUE
        if text_value(spec.code)
    }
    return _RULE_NAMES


def finding_kind(violation: Any) -> str:
    """Тип находки: ``error``/``warning``/``advice``.

    Сначала читается готовое свойство ``Violation.kind`` (движок вычислил его
    из строгости и достоверности). Для объектов без ``kind`` (сериализованные
    копии, синтетика в тестах) тип восстанавливается: ``measured`` — это
    предупреждение, ``none`` — непроверенное, иначе тип следует строгости.
    """
    kind = text_value(getattr(violation, "kind", "")).strip().lower()
    if kind in KIND_LABELS:
        return kind
    severity = text_value(getattr(violation, "severity", "")).strip().lower()
    evidence = text_value(getattr(violation, "evidence", "exact")).strip().lower() or "exact"
    try:
        from rule_engine.verification import kind_for

        return kind_for(severity, evidence)  # type: ignore[arg-type]
    except Exception:  # pragma: no cover - лёгкое окружение без движка
        if severity == "error":
            return "error"
        if severity == "info":
            return "advice"
        return "warning"


def kind_label(kind: Any) -> str:
    """Подпись типа находки для шапки комментария."""
    return KIND_LABELS.get(text_value(kind).strip().lower(), KIND_LABELS["warning"])


def count_kinds(findings: Any) -> Dict[str, int]:
    """Счётчики находок по типу: ``{"error": N, "warning": M, "advice": K}``."""
    counts: Dict[str, int] = {kind: 0 for kind in KIND_LABELS}
    for finding in findings:
        kind = finding_kind(finding)
        counts[kind] = counts.get(kind, 0) + 1
    return counts


def table_number(table_id: Optional[str]) -> str:
    """Номер таблицы из адреса: ``tbl_0001`` → ``1``, иначе исходный суффикс."""
    plain = text_value(table_id).strip()
    if not plain:
        return "?"
    match = _TRAILING_DIGITS_RE.search(plain)
    if match is not None:
        return str(int(match.group(1)))
    return plain.removeprefix("tbl_") or plain


def cell_coordinates(block_id: Optional[str], table_id: Optional[str]) -> tuple[Optional[int], Optional[int]]:
    """Координаты ячейки (строка, колонка) из адреса блока, если они есть.

    Возвращает нулевые индексы, как в адресе; для текста они превращаются в
    человеческие «строка 1, колонка 1». Для адреса самой таблицы — ``(None, None)``.
    """
    plain = text_value(block_id).strip()
    table = text_value(table_id).strip()
    if not plain:
        return None, None
    remainder = plain[len(table):] if table and plain.startswith(table) else plain
    match = _CELL_RE.search(remainder)
    if match is None:
        return None, None
    return int(match.group(1)), int(match.group(2))


def format_location(violation: Any, table_id: Optional[str] = None) -> str:
    """Адрес находки в человеческом виде.

    Для ячейки таблицы: «Стр. 3, таблица 1, строка 2, колонка 4». Для абзаца
    тела: «Стр. 3, блок p_42». Если страница неизвестна (документные
    проверки), пишется «Стр. ?», а не выдуманная единица.
    """
    block_id = block_id_of(violation) or ""
    table = table_id if table_id is not None else table_key_for(block_id)
    page = page_of(violation)
    page_part = f"Стр. {page}" if page is not None else "Стр. ?"
    if table:
        row, column = cell_coordinates(block_id, table)
        parts = [page_part, f"таблица {table_number(table)}"]
        if row is not None and column is not None:
            parts.append(f"строка {row + 1}, колонка {column + 1}")
        return ", ".join(parts)
    if block_id:
        return f"{page_part}, блок {block_id}"
    return f"{page_part}, место не указано"


def truncate_comment(text: str, limit: int) -> str:
    """Обрезает комментарий до ``limit`` знаков, добавляя многоточие.

    Режет по последнему пробелу или переводу строки в последней четверти
    бюджета, чтобы не рвать слова; если границы нет, режет по символу. Предел
    меньше двух знаков бессмыслен (многоточие само занимает один), поэтому
    возвращается пустая строка.
    """
    if limit < 2:
        return ""
    if len(text) <= limit:
        return text
    budget = limit - len(ELLIPSIS)
    head = text[:budget]
    cut = max(head.rfind("\n"), head.rfind(" "))
    if cut >= budget * 3 // 4:
        head = head[:cut]
    return head.rstrip() + ELLIPSIS


def _header(violation: Any, rule_names: Optional[Mapping[str, str]]) -> str:
    """Шапка «Тип находки. Название проверки»."""
    return f"{kind_label(finding_kind(violation))}. {rule_name(code_of(violation), rule_names)}"


def _expected_found(violation: Any) -> str:
    """Строки «Ожидается»/«Фактически», если движок их подготовил."""
    lines = []
    expected = text_value(getattr(violation, "expected_text", "")).strip()
    found = text_value(getattr(violation, "found_text", "")).strip()
    if expected:
        lines.append(f"Ожидается: {expected}.")
    if found:
        lines.append(f"Фактически: {found}.")
    return "\n".join(lines)


def _quote(violation: Any) -> str:
    """Строка «Требование: «цитата»», обрезанная до 200 знаков."""
    quote = text_value(getattr(violation, "quote", "")).strip()
    if not quote:
        return ""
    if len(quote) > 200:
        quote = quote[:199].rstrip() + ELLIPSIS
    return f"Требование: «{quote}»"


def format_finding_block(
    violation: Any,
    *,
    header: Optional[str] = None,
    table_id: Optional[str] = None,
    brief: bool = False,
    rule_names: Optional[Mapping[str, str]] = None,
) -> str:
    """Один блок комментария по находке: шапка, сообщение, адрес, требование.

    Полный блок нужен первой находке группы; ``brief=True`` оставляет шапку,
    сообщение и адрес — для остальных находок, чтобы не повторять ожидание и
    требование, если они совпадают по смыслу проверки.
    """
    title = header or _header(violation, rule_names)
    lines = [title]
    message = message_of(violation)
    if message:
        lines.append(message)
    if not brief:
        expected_found = _expected_found(violation)
        if expected_found:
            lines.append(expected_found)
    else:
        # Без «Фактически» краткая строка не отличает находки одного кода:
        # две проверки нумерации страниц выглядели как случайный дубль.
        found = text_value(getattr(violation, "found_text", "")).strip()
        if found:
            lines.append(f"Фактически: {found}.")
    lines.append(format_location(violation, table_id=table_id))
    if not brief:
        quote = _quote(violation)
        if quote:
            lines.append(quote)
    return "\n".join(lines)


def format_group_comment(
    group: AnnotationGroup,
    options: Optional[AnnotationOptions] = None,
    *,
    rule_names: Optional[Mapping[str, str]] = None,
) -> str:
    """Текст комментария на группу находок, обрезанный до ``max_comment_chars``.

    Полный шаблон получает первая находка, остальные — пронумерованные краткие
    блоки «2) Строгость. Проверка / сообщение / адрес». Нумерация начинается с
    единицы и сохраняет порядок движка, чтобы «Проверка 2» в комментарии
    соответствовала второй находке в отчёте.
    """
    options = options or AnnotationOptions()
    findings = tuple(group.findings)
    blocks = []
    for index, violation in enumerate(findings):
        if index == 0:
            blocks.append(
                format_finding_block(
                    violation,
                    header=_header(violation, rule_names),
                    table_id=group.table_id,
                    rule_names=rule_names,
                )
            )
            continue
        brief = format_finding_block(
            violation,
            header=f"{index + 1}) {_header(violation, rule_names)}",
            table_id=group.table_id,
            brief=True,
            rule_names=rule_names,
        )
        blocks.append(brief)
    text = "\n\n".join(blocks)
    return truncate_comment(text, options.max_comment_chars)
