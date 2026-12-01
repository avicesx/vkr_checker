"""Выбор набора правил для API, воркера и аннотаций.

Набор правил задаётся по-разному: псевдоним базового набора (``base``),
идентификатор профиля вуза (``urgpu``, ``mpgu``, ``urfu``), канонический
``ruleset_id`` из JSON (``vkr-rule-engine-test``, ``urgpu-vkr-profile``) или путь
к JSON-файлу. Воркер сохраняет канонический ``ruleset_id`` в ``upload_check``,
поэтому при повторном запуске проверки нужно уметь разрешить и его — иначе
идемпотентный перезапуск сломался бы на собственном же значении из базы.

Модуль не импортирует офисные библиотеки: его безопасно подключать в воркере и
API, где разбор документа ещё не начинался.
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional, Union

from annotation.models import AnnotationError
from rule_engine import DEFAULT_RULESET_PATH, load_ruleset
from rule_engine.rules import RuleSet, available_profiles, load_profile_ruleset

__all__ = [
    "BASE_RULESET_ALIASES",
    "RulesetSpec",
    "resolve_ruleset",
    "resolve_ruleset_for_check",
]

#: Имена, которыми CLI и API обозначают базовый набор (не профиль вуза).
BASE_RULESET_ALIASES = frozenset({"base", "default", "vkr_test", "vkr_test_rules"})

#: Что принимает ``ruleset=``: идентификатор профиля, путь к JSON или готовый набор.
RulesetSpec = Union[str, Path, RuleSet]


def _base_ruleset() -> RuleSet:
    return load_ruleset(DEFAULT_RULESET_PATH)


def resolve_ruleset(spec: Optional[RulesetSpec] = None) -> RuleSet:
    """Загружает набор правил по имени профиля, псевдониму, id или пути.

    :param spec: ``None``/``"base"``/``"default"`` — базовый набор; имя профиля
        из ``available_profiles()``; канонический ``ruleset_id``; путь к
        JSON-файлу; готовый ``RuleSet``.
    :raises AnnotationError: имя неизвестно и файла по такому пути нет.
    """
    if spec is None:
        return _base_ruleset()
    if isinstance(spec, RuleSet):
        return spec

    text = str(spec).strip()
    if not text:
        return _base_ruleset()
    alias = text.casefold()
    if alias in BASE_RULESET_ALIASES:
        return _base_ruleset()

    profiles = available_profiles()
    if alias in profiles:
        return load_profile_ruleset(alias)

    path = Path(text)
    if path.is_file():
        return load_ruleset(path)

    base = _base_ruleset()
    if alias == base.ruleset_id.casefold():
        return base
    for profile in profiles:
        profile_ruleset = load_profile_ruleset(profile)
        if alias == profile_ruleset.ruleset_id.casefold():
            return profile_ruleset

    known = ", ".join(("base", *profiles))
    raise AnnotationError(
        f"неизвестный набор правил {spec!r}; известны: {known} или путь к JSON-набору"
    )


def resolve_ruleset_for_check(
    explicit: Optional[RulesetSpec] = None,
    stored: Optional[str] = None,
) -> RuleSet:
    """Выбирает набор для конкретной проверки.

    Явный аргумент важнее сохранённого в ``upload_check.ruleset_id`` (профиль
    могли выбрать при постановке в очередь), а без обоих используется базовый
    набор. Пустая строка в базе равнозначна отсутствию значения.
    """
    if explicit is not None:
        return resolve_ruleset(explicit)
    if stored and str(stored).strip():
        return resolve_ruleset(stored)
    return resolve_ruleset()
