"""Выбор набора правил для загруженной проверки без молчаливого base.

Модуль связывает API загрузки, строку ``upload_check`` и воркер с реестром
подтверждённых наборов правил. Канонический селектор хранится в
``upload_check.ruleset_id``: ``base`` — только явно запрошенный базовый набор,
имя/идентификатор профиля, либо ``db-<id>`` — подтверждённый или активный набор
из таблицы ``ruleset``. Для автоматического режима методичка разбирается,
хешируется и сопоставляется с готовым набором по ``guideline.text_hash``;
если готового набора нет — возвращается явная ошибка, базовый набор не
подставляется.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from rule_engine.rules import RuleSet as EngineRuleSet
from sqlalchemy.orm import Session

from app.models import Guideline
from services.guideline_registry import (
    READY_RULESET_STATUSES,
    RulesetRegistryError,
    compile_registered_ruleset,
    find_ready_ruleset_by_guideline_hash,
    get_ruleset_by_id,
    guideline_text_hash,
)
from services.rulesets import (
    BASE_RULESET_ALIASES,
    RulesetResolutionError,
    resolve_base_ruleset,
    resolve_ruleset,
)

__all__ = [
    "AUTO_SELECTORS",
    "ResolvedCheckRuleset",
    "parse_upload_selector",
    "resolve_check_ruleset",
    "resolve_upload_ruleset",
]

#: Значения формы, означающие «подобрать подтверждённый набор по методичке».
AUTO_SELECTORS = frozenset({"", "auto", "guideline", "registered"})
_READY = frozenset(READY_RULESET_STATUSES)


@dataclass(frozen=True)
class ResolvedCheckRuleset:
    """Движковый набор и сведения о его привязке к проверке."""

    engine: EngineRuleSet
    selector: str
    mode: str
    registry_ruleset_id: Optional[int] = None
    guideline_id: Optional[int] = None
    guideline_text_hash: Optional[str] = None

    @property
    def ruleset_id(self) -> str:
        return self.engine.ruleset_id

    @property
    def ruleset_version(self) -> str:
        return self.engine.ruleset_version


def _registry_selector(value: str) -> Optional[int]:
    """Разбирает ``db-12`` или ``12``; прочие значения — не registry-id."""
    text = value.strip()
    if text.casefold().startswith("db-"):
        text = text[3:]
    if not text.isdigit() or int(text) <= 0:
        return None
    return int(text)


def _registered(session: Session, ruleset_id: int) -> ResolvedCheckRuleset:
    row = get_ruleset_by_id(session, ruleset_id)
    if row is None:
        raise RulesetRegistryError(
            "ruleset_not_found", f"Набор правил db-{ruleset_id} не найден"
        )
    status = (row.status or "draft").strip().casefold()
    if status not in _READY:
        raise RulesetRegistryError(
            "ruleset_not_ready",
            f"Набор правил db-{ruleset_id} ещё не подтверждён (статус {row.status or 'draft'})",
        )
    engine = compile_registered_ruleset(session, ruleset_id)
    guideline = session.get(Guideline, row.guideline_id)
    return ResolvedCheckRuleset(
        engine=engine,
        selector=engine.ruleset_id,
        mode="registered",
        registry_ruleset_id=row.id,
        guideline_id=row.guideline_id,
        guideline_text_hash=guideline.text_hash if guideline is not None else None,
    )


def _builtin(selector: str) -> ResolvedCheckRuleset:
    text = selector.strip()
    if "/" in text or "\\" in text or text.lower().endswith(".json"):
        raise RulesetResolutionError(
            "ruleset_unknown", "Выбор набора правил по пути к файлу недоступен"
        )
    engine = resolve_ruleset(text)
    return ResolvedCheckRuleset(
        engine=engine,
        selector=engine.ruleset_id,
        mode="base" if text.casefold() in BASE_RULESET_ALIASES else "profile",
    )


def parse_upload_selector(ruleset_id: Any = None, ruleset_mode: Any = None) -> str:
    """Нормализует поля формы загрузки в один селектор.

    ``ruleset_mode=base`` без ``ruleset_id`` — явный запрос базовых правил.
    Конфликт режима и идентификатора отклоняется, чтобы нельзя было случайно
    получить base вместо выбранного набора.
    """
    identifier = str(ruleset_id or "").strip()
    mode = str(ruleset_mode or "").strip().casefold()
    if mode in {"base", "basic"}:
        if identifier and identifier.casefold() not in BASE_RULESET_ALIASES:
            raise RulesetRegistryError(
                "ruleset_invalid_selection",
                "Режим base несовместим с выбранным идентификатором набора правил",
            )
        return "base"
    if mode in {"auto", "guideline", "registered"}:
        if identifier and identifier.casefold() != "auto" and mode == "auto":
            raise RulesetRegistryError(
                "ruleset_invalid_selection",
                "Режим auto несовместим с явным идентификатором набора правил",
            )
        return identifier or mode
    if mode and mode not in {"profile", "ruleset", "manual"}:
        raise RulesetRegistryError(
            "ruleset_invalid_selection", f"Неизвестный режим выбора набора правил: {ruleset_mode!r}"
        )
    if mode in {"profile", "ruleset", "manual"} and not identifier:
        raise RulesetRegistryError(
            "ruleset_invalid_selection",
            f"Для режима {mode} укажите идентификатор набора правил или профиля",
        )
    if mode and identifier.casefold() in BASE_RULESET_ALIASES:
        raise RulesetRegistryError(
            "ruleset_invalid_selection",
            f"Режим {mode} несовместим с явным выбором базовых правил",
        )
    return identifier or "auto"


def _auto_by_guideline(
    session: Session, *, guideline_path: Optional[Path], guideline_text: Optional[str]
) -> ResolvedCheckRuleset:
    text = guideline_text
    if text is None:
        if guideline_path is None:
            raise RulesetRegistryError(
                "ruleset_not_selected", "Не передана методичка для подбора набора правил"
            )
        # Импорт ленивый: runner тянет ML-адаптер парсера методичек.
        from extraction.errors import ExtractionError
        from extraction.runner import parse_guidelines

        try:
            text = parse_guidelines(guideline_path)
        except ExtractionError as exc:
            raise RulesetRegistryError(
                getattr(exc, "error_code", "parse_error"), str(exc)
            ) from exc
        except Exception as exc:  # noqa: BLE001 — ошибка разбора не должна ронять API
            raise RulesetRegistryError(
                "parse_error", f"Не удалось разобрать методичку: {exc}"
            ) from exc
    digest = guideline_text_hash(text)
    row = find_ready_ruleset_by_guideline_hash(session, digest)
    if row is None:
        raise RulesetRegistryError(
            "ruleset_not_ready",
            "Для загруженной методички нет подтверждённого или активного набора правил; "
            "дождитесь проверки извлечённого набора или явно выберите базовые правила",
        )
    resolved = _registered(session, row.id)
    return ResolvedCheckRuleset(
        engine=resolved.engine,
        selector=resolved.selector,
        mode="auto_hash",
        registry_ruleset_id=resolved.registry_ruleset_id,
        guideline_id=resolved.guideline_id,
        guideline_text_hash=digest,
    )


def resolve_upload_ruleset(
    session: Session,
    ruleset_id: Any = None,
    *,
    ruleset_mode: Any = None,
    guideline_path: Optional[Path] = None,
    guideline_text: Optional[str] = None,
) -> ResolvedCheckRuleset:
    """Выбирает набор на этапе загрузки проверки.

    Без явного селектора (или с ``auto``) ищет готовый набор по хешу текста
    загруженной методички. Явные ``base``/профиль/``db-<id>`` разрешены, путь к
    JSON через API запрещён. Ошибки — ``RulesetRegistryError`` с ``code``.
    """
    selector = parse_upload_selector(ruleset_id, ruleset_mode)
    if selector.casefold() in AUTO_SELECTORS:
        return _auto_by_guideline(
            session, guideline_path=guideline_path, guideline_text=guideline_text
        )
    registry_id = _registry_selector(selector)
    if registry_id is not None:
        return _registered(session, registry_id)
    return _builtin(selector)


def resolve_check_ruleset(
    session: Session,
    *,
    explicit: Any = None,
    stored: Any = None,
) -> ResolvedCheckRuleset:
    """Выбирает набор для воркера: явный аргумент важнее строки проверки.

    ``explicit`` может быть готовым ``RuleSet``, путём к JSON (доверенный
    CLI-вызов) или селектором. Сохранённый ``db-<id>`` перепроверяется на
    статус готовности; ``None``/пустая строка — ошибка
    ``ruleset_not_selected``, а не base.
    """
    if isinstance(explicit, EngineRuleSet):
        return ResolvedCheckRuleset(
            engine=explicit, selector=explicit.ruleset_id, mode="explicit"
        )
    if explicit is not None:
        raw: Any = explicit
        source = "explicit"
    else:
        raw = stored
        source = "stored"
    if raw is None:
        raise RulesetResolutionError(
            "ruleset_not_selected",
            "в проверке не выбран набор правил; укажите методичку или явно выберите base",
        )
    if isinstance(raw, Path):
        engine = resolve_ruleset(raw)
        return ResolvedCheckRuleset(
            engine=engine, selector=engine.ruleset_id, mode="explicit_path"
        )
    text = str(raw).strip()
    if not text:
        raise RulesetResolutionError(
            "ruleset_not_selected",
            "в проверке не выбран набор правил; укажите методичку или явно выберите base",
        )
    registry_id = _registry_selector(text)
    if registry_id is not None:
        return _registered(session, registry_id)
    if source == "stored":
        if "/" in text or "\\" in text or text.lower().endswith(".json"):
            raise RulesetResolutionError(
                "ruleset_not_selected",
                "сохранённый набор правил не может быть путём к файлу; выберите набор заново",
            )
    return _builtin(text)
