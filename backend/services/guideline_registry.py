"""Персистентность извлечённых рулсетов и выбор готового набора по методичке.

Модуль связывает три слоя, которые раньше жили раздельно:

* извлечение возвращает контрактный JSON ``{"ruleset": ..., "extraction": ...}``;
* админка работает с таблицами ``guideline``, ``ruleset`` и ``rule``;
* движок проверяет неизменяемый ``rule_engine.rules.RuleSet``.

Новых таблиц и колонок нет: используются существующие поля ERD. Идентификатор
методички для привязки — нормализованный SHA-256 её текста (``text_hash``).
Повторная регистрация того же содержимого идемпотентна по содержимому правил:
возвращается уже сохранённая строка, а не новая версия. Изменённое содержимое
получает следующую версию ``max(version) + 1`` в рамках той же методички.

Все функции, принимающие ``Session``, не делают ``commit``: вызывающий код
объединяет регистрацию с другими изменениями в одну транзакцию. Для
PostgreSQL регистрация берёт транзакционную advisory-блокировку по хешу, чтобы
два одновременных воркера не создали дубликаты.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import case, func, select, text as sql_text, update
from sqlalchemy.orm import Session

from app.models import Guideline, Rule, RuleSet, RuleType
from app.rule_types import DEFAULT_SCOPE_BY_CODE, seed_rule_types
from app.rules_from_db import (
    DEFAULT_COMPILED_STATUSES,
    RuleSetCompilationError,
    compile_ruleset,
)
from rule_engine.rules import CODE_ALLOWED_SCOPES, RuleSet as EngineRuleSet

__all__ = [
    "DEFAULT_REGISTRATION_STATUS",
    "READY_RULESET_STATUSES",
    "RulesetRegistryError",
    "RulesetPersistenceError",
    "compile_registered_ruleset",
    "find_ready_ruleset_by_guideline_hash",
    "find_ready_ruleset_by_guideline_text",
    "get_ruleset_by_id",
    "guideline_text_hash",
    "normalize_guideline_text",
    "register_extracted_ruleset",
    "resolve_ready_ruleset_by_guideline_hash",
    "save_extracted_ruleset",
]

#: Статус, с которым извлечённый набор попадает на проверку администратором.
DEFAULT_REGISTRATION_STATUS = "review"

#: Статусы набора, который уже можно выбирать для проверки.
READY_RULESET_STATUSES: tuple[str, ...] = ("active", "approved", "confirmed")

_REGISTRABLE_STATUSES = frozenset({"review", "approved", "active"})
_STRICTNESS_VALUES = frozenset({"error", "warning", "info"})
_WHITESPACE_RE = re.compile(r"\s+")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class RulesetRegistryError(RuntimeError):
    """Ошибка реестра рулсетов с машинным ``code`` для API и воркера."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


#: Совместимые говорящие имена для вызывающего кода.
RulesetPersistenceError = RulesetRegistryError


def _now() -> datetime:
    return datetime.now(timezone.utc)


def normalize_guideline_text(value: str) -> str:
    """Нормализует текст так же, как конвейер извлечения перед хешированием.

    Unicode приводится к NFC, любые последовательности пробельных символов
    схлопываются в один пробел, края обрезаются. Регистр сохраняется.
    """
    if not isinstance(value, str):
        raise RulesetRegistryError("invalid_guideline_text", "Текст методички должен быть строкой")
    return _WHITESPACE_RE.sub(" ", unicodedata.normalize("NFC", value)).strip()


def guideline_text_hash(value: str) -> str:
    """SHA-256 нормализованного текста методички (64 hex-символа)."""
    normalized = normalize_guideline_text(value)
    if not normalized:
        raise RulesetRegistryError("empty_guideline_text", "Текст методички пуст")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _normalize_supplied_hash(value: str) -> str:
    if not isinstance(value, str):
        raise RulesetRegistryError("invalid_text_hash", "text_hash должен быть строкой")
    normalized = value.strip().lower()
    if not _SHA256_RE.fullmatch(normalized):
        raise RulesetRegistryError(
            "invalid_text_hash", "text_hash должен быть SHA-256 в hex (64 символа)"
        )
    return normalized


def _advisory_xact_lock(session: Session, text_hash: str) -> None:
    """Сериализует регистрацию одной методички до конца транзакции."""
    bind = session.get_bind()
    if bind.dialect.name != "postgresql":
        return
    key = int.from_bytes(bytes.fromhex(text_hash[:16]), "big", signed=True)
    session.execute(sql_text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})


def _split_result(result: Mapping[str, Any]) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
    if not isinstance(result, Mapping):
        raise RulesetRegistryError("ruleset_invalid", "Результат извлечения должен быть объектом")
    nested = result.get("ruleset")
    if isinstance(nested, Mapping):
        meta = result.get("extraction")
        return nested, meta if isinstance(meta, Mapping) else {}
    if "rules" in result:
        meta = result.get("extraction")
        return result, meta if isinstance(meta, Mapping) else {}
    raise RulesetRegistryError("ruleset_invalid", "В результате извлечения нет объекта ruleset")


def _optional_text(raw: Mapping[str, Any], key: str, *, max_length: int | None = None) -> str | None:
    value = raw.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise RulesetRegistryError("ruleset_invalid", f"Поле правила {key!r} должно быть строкой")
    # Схема движка не ограничивает длину message/служебных подписей, а колонки
    # ERD это делают. Усечение сохраняет правило и не роняет всё извлечение.
    return value[:max_length] if max_length is not None else value


def _normalize_rule(
    raw: Mapping[str, Any],
    *,
    index: int,
    default_origin: str,
    default_status: str,
) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise RulesetRegistryError("ruleset_invalid", f"Правило #{index + 1} должно быть объектом")
    code = raw.get("code")
    if not isinstance(code, str) or not code.strip():
        raise RulesetRegistryError("ruleset_invalid", f"Правило #{index + 1}: не задан code")
    code = code.strip()
    message = raw.get("message", raw.get("name"))
    if not isinstance(message, str) or not message.strip():
        raise RulesetRegistryError("ruleset_invalid", f"Правило #{index + 1}: не задан message")
    message = message.strip()[:255]
    params = raw.get("params") or {}
    if not isinstance(params, Mapping):
        raise RulesetRegistryError("ruleset_invalid", f"Правило #{index + 1}: params должен быть объектом")
    try:
        params = json.loads(json.dumps(dict(params), ensure_ascii=False))
    except (TypeError, ValueError) as exc:
        raise RulesetRegistryError(
            "ruleset_invalid", f"Правило #{index + 1}: params не сериализуется в JSON: {exc}"
        ) from exc
    target = raw.get("target")
    scope: str | None = None
    if isinstance(target, Mapping):
        target_scope = target.get("scope")
        if isinstance(target_scope, str) and target_scope.strip():
            scope = target_scope.strip()
    raw_scope = raw.get("scope")
    if scope is None and isinstance(raw_scope, str) and raw_scope.strip():
        scope = raw_scope.strip()
    if scope is None:
        scope = DEFAULT_SCOPE_BY_CODE.get(code)
    if not scope:
        raise RulesetRegistryError(
            "ruleset_invalid", f"Правило #{index + 1}: не задана область проверки для {code!r}"
        )
    strictness = raw.get("strictness") or "error"
    if strictness not in _STRICTNESS_VALUES:
        raise RulesetRegistryError(
            "ruleset_invalid", f"Правило #{index + 1}: недопустимый strictness {strictness!r}"
        )
    confidence = raw.get("confidence")
    if confidence is not None:
        if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
            raise RulesetRegistryError(
                "ruleset_invalid", f"Правило #{index + 1}: confidence должен быть числом"
            )
        confidence = float(confidence)
    origin = raw.get("origin") or default_origin
    if not isinstance(origin, str) or not origin.strip():
        origin = default_origin
    return {
        "code": code,
        "params": params,
        "scope": scope,
        "message": message,
        "strictness": strictness,
        "quote": _optional_text(raw, "quote"),
        "quote_location": _optional_text(raw, "quote_location", max_length=255),
        "confidence": confidence,
        "target_element": _optional_text(raw, "target_element", max_length=50),
        "verification_method": _optional_text(raw, "verification_method", max_length=50),
        "origin": origin[:50],
        "status": default_status,
    }


def _canonical_rule(rule: Mapping[str, Any]) -> tuple[Any, ...]:
    return (
        rule["code"],
        json.dumps(rule.get("params") or {}, sort_keys=True, ensure_ascii=False, separators=(",", ":")),
        rule["scope"],
        rule["message"],
        rule.get("strictness") or "error",
        rule.get("quote"),
        rule.get("quote_location"),
        None if rule.get("confidence") is None else float(rule["confidence"]),
        rule.get("target_element"),
        rule.get("verification_method"),
    )


def _stored_rule_canonical(
    session: Session, ruleset_id: int, types_by_id: Mapping[int, RuleType]
) -> list[tuple[Any, ...]]:
    rows = session.execute(
        select(Rule, RuleType)
        .outerjoin(RuleType, RuleType.id == Rule.rule_type_id)
        .where(Rule.ruleset_id == ruleset_id)
        .order_by(Rule.id)
    ).all()
    result: list[tuple[Any, ...]] = []
    for rule, rule_type in rows:
        code = rule_type.code if rule_type is not None else None
        result.append(
            _canonical_rule(
                {
                    "code": code,
                    "params": rule.params or {},
                    "scope": rule.scope,
                    "message": rule.name,
                    "strictness": rule.strictness or "error",
                    "quote": rule.quote,
                    "quote_location": rule.quote_location,
                    "confidence": rule.confidence,
                    "target_element": rule.target_element,
                    "verification_method": rule.verification_method,
                }
            )
        )
    return result


def register_extracted_ruleset(
    session: Session,
    result: Mapping[str, Any],
    *,
    guideline_text: str | None = None,
    text_hash: str | None = None,
    guideline_title: str | None = None,
    guideline_source: str = "extraction",
    guideline_file_path: str | None = None,
    raw_text: str | None = None,
    status: str = DEFAULT_REGISTRATION_STATUS,
    origin: str = "llm",
) -> RuleSet:
    """Сохраняет извлечённый набор в ``guideline``/``ruleset``/``rule``.

    :param session: сессия SQLAlchemy; коммит остаётся на вызывающем коде.
    :param result: контрактный ``{"ruleset": ..., "extraction": ...}`` либо
        непосредственно объект набора с ``rules``.
    :param guideline_text: исходный текст методички; из него считается
        ``text_hash``. Нужен хотя бы один из ``guideline_text``/``text_hash``.
    :param status: ``review`` (по умолчанию, на проверку), ``approved``
        (правила уже подтверждены) или ``active`` (сразу активный набор).
    :returns: существующая или новая строка ``RuleSet``.
    :raises RulesetRegistryError: неверная нагрузка (код ``ruleset_invalid``).
    """
    payload, meta = _split_result(result)
    if status not in _REGISTRABLE_STATUSES:
        raise RulesetRegistryError(
            "invalid_ruleset_status",
            f"Недопустимый статус регистрации {status!r}: {', '.join(sorted(_REGISTRABLE_STATUSES))}",
        )

    computed_hash: str | None = None
    if guideline_text is not None:
        computed_hash = guideline_text_hash(guideline_text)
    if text_hash is not None:
        supplied_hash = _normalize_supplied_hash(text_hash)
        if computed_hash is not None and supplied_hash != computed_hash:
            raise RulesetRegistryError(
                "text_hash_mismatch", "text_hash не совпадает с хешем переданного текста"
            )
        computed_hash = supplied_hash
    if computed_hash is None:
        raise RulesetRegistryError(
            "text_hash_required", "Для регистрации нужен guideline_text или text_hash"
        )

    raw_rules = payload.get("rules")
    if not isinstance(raw_rules, list) or not raw_rules:
        raise RulesetRegistryError("ruleset_invalid", "Набор не содержит правил")
    rule_status = "approved" if status in {"approved", "active"} else "review"
    normalized_rules = [
        _normalize_rule(
            raw,
            index=index,
            default_origin=origin,
            default_status=rule_status,
        )
        for index, raw in enumerate(raw_rules)
    ]
    external_id = payload.get("ruleset_id")
    external_id_text = external_id.strip() if isinstance(external_id, str) else ""
    if not external_id_text:
        description = payload.get("description")
        external_id_text = (
            description.strip()
            if isinstance(description, str) and description.strip()
            else f"extraction-{computed_hash[:12]}"
        )

    _advisory_xact_lock(session, computed_hash)
    seed_rule_types(session)
    types_by_code = {
        rule_type.code: rule_type
        for rule_type in session.scalars(select(RuleType)).all()
    }
    unknown_codes = sorted({rule["code"] for rule in normalized_rules} - set(types_by_code))
    if unknown_codes:
        raise RulesetRegistryError(
            "ruleset_invalid", f"Неизвестные виды проверок: {', '.join(unknown_codes)}"
        )
    for rule in normalized_rules:
        allowed_scopes = CODE_ALLOWED_SCOPES.get(rule["code"], frozenset())
        if rule["scope"] not in allowed_scopes:
            raise RulesetRegistryError(
                "ruleset_invalid",
                f"Область {rule['scope']!r} не применима к коду {rule['code']!r}",
            )

    guideline = session.scalar(
        select(Guideline).where(Guideline.text_hash == computed_hash)
    )
    if guideline is None:
        title = (guideline_title or "").strip() or f"Методичка {computed_hash[:12]}"
        guideline = Guideline(
            title=title[:255],
            source=(guideline_source or "extraction")[:50],
            file_path=(guideline_file_path or meta.get("source_file") or None),
            raw_text=guideline_text if guideline_text is not None else raw_text,
            text_hash=computed_hash,
            confirmed=False,
        )
        if guideline.file_path is not None:
            guideline.file_path = str(guideline.file_path)[:512]
        session.add(guideline)
        session.flush()
    else:
        # Не перезаписываем подтверждённую карточку, только заполняем пустые поля.
        if guideline.raw_text is None and (guideline_text is not None or raw_text is not None):
            guideline.raw_text = guideline_text if guideline_text is not None else raw_text
        if guideline.file_path is None and (guideline_file_path or meta.get("source_file")):
            guideline.file_path = str(guideline_file_path or meta.get("source_file"))[:512]
        session.flush()

    incoming_canonical = sorted(
        (_canonical_rule(rule) for rule in normalized_rules),
        key=lambda item: repr(item),
    )
    existing_rulesets = list(
        session.scalars(
            select(RuleSet)
            .where(RuleSet.guideline_id == guideline.id)
            .order_by(RuleSet.version.desc(), RuleSet.id.desc())
        )
    )
    for existing in existing_rulesets:
        stored_canonical = sorted(
            _stored_rule_canonical(session, existing.id, types_by_code),
            key=lambda item: repr(item),
        )
        if stored_canonical == incoming_canonical:
            return existing

    latest = existing_rulesets[0] if existing_rulesets else None
    next_version = max((row.version for row in existing_rulesets), default=0) + 1
    if status == "active":
        session.execute(
            update(RuleSet)
            .where(RuleSet.guideline_id == guideline.id, RuleSet.status == "active")
            .values(status="archived")
            .execution_options(synchronize_session=False)
        )
    ruleset = RuleSet(
        guideline_id=guideline.id,
        parent_ruleset_id=latest.id if latest is not None else None,
        name=external_id_text[:255],
        version=next_version,
        generation_method="extraction",
        status=status,
        confirmed_at=_now() if status == "active" else None,
    )
    session.add(ruleset)
    session.flush()

    for rule in normalized_rules:
        session.add(
            Rule(
                ruleset_id=ruleset.id,
                rule_type_id=types_by_code[rule["code"]].id,
                name=rule["message"],
                params=rule["params"],
                scope=rule["scope"],
                quote=rule["quote"],
                quote_location=rule["quote_location"],
                confidence=rule["confidence"],
                status=rule["status"],
                origin=rule["origin"],
                target_element=rule["target_element"],
                verification_method=rule["verification_method"],
                strictness=rule["strictness"],
            )
        )
    session.flush()
    return ruleset


#: Псевдоним для читателей, которым привычнее «сохранить результат».
save_extracted_ruleset = register_extracted_ruleset


def find_ready_ruleset_by_guideline_hash(
    session: Session,
    text_hash: str,
    *,
    statuses: Iterable[str] = READY_RULESET_STATUSES,
) -> RuleSet | None:
    """Находит готовый набор по хешу текста методички.

    Активный набор важнее просто подтверждённого; внутри статуса выбирается
    старшая версия. ``None`` означает, что готового набора нет (методичка
    могла быть ещё не извлечена или набор ждёт проверки/отклонён).
    """
    normalized = (text_hash or "").strip().lower()
    if not normalized:
        return None
    wanted = tuple(str(item) for item in statuses)
    if not wanted:
        return None
    status_rank = case(
        (RuleSet.status == "active", 0),
        (RuleSet.status.in_(("approved", "confirmed")), 1),
        else_=2,
    )
    return session.scalar(
        select(RuleSet)
        .join(Guideline, Guideline.id == RuleSet.guideline_id)
        .where(Guideline.text_hash == normalized, RuleSet.status.in_(wanted))
        .order_by(status_rank, RuleSet.version.desc(), RuleSet.id.desc())
        .limit(1)
    )


def find_ready_ruleset_by_guideline_text(
    session: Session,
    text: str,
    *,
    statuses: Iterable[str] = READY_RULESET_STATUSES,
) -> RuleSet | None:
    """То же, что :func:`find_ready_ruleset_by_guideline_hash`, но по тексту."""
    try:
        digest = guideline_text_hash(text)
    except RulesetRegistryError:
        return None
    return find_ready_ruleset_by_guideline_hash(session, digest, statuses=statuses)


def get_ruleset_by_id(session: Session, ruleset_id: int | str) -> RuleSet | None:
    """Возвращает строку набора по целочисленному id или ``None``."""
    try:
        identifier = int(ruleset_id)
    except (TypeError, ValueError):
        return None
    return session.get(RuleSet, identifier)


def compile_registered_ruleset(
    session: Session,
    ruleset_id: int | str,
    *,
    statuses: Iterable[str] | None = DEFAULT_COMPILED_STATUSES,
) -> EngineRuleSet:
    """Собирает движковый ``RuleSet`` из сохранённой строки.

    По умолчанию в проверку попадают только правила со статусом
    ``approved``/``confirmed`` (существующая семантика :func:`compile_ruleset`).
    ``RulesetRegistryError.code`` различает отсутствие строки
    (``ruleset_not_found``), отсутствие подтверждённых правил
    (``ruleset_not_ready``) и ошибку данных (``ruleset_compilation_failed``).
    """
    ruleset = get_ruleset_by_id(session, ruleset_id)
    if ruleset is None:
        raise RulesetRegistryError("ruleset_not_found", f"Набор правил {ruleset_id} не найден")
    allowed = None if statuses is None else {str(item) for item in statuses}
    compile_statuses = None if allowed is None else tuple(sorted(allowed))
    try:
        return compile_ruleset(session, ruleset.id, statuses=compile_statuses)
    except RuleSetCompilationError as exc:
        eligible = session.scalar(
            select(func.count(Rule.id)).where(Rule.ruleset_id == ruleset.id)
        )
        if allowed is not None and eligible is not None:
            approved = session.scalar(
                select(func.count(Rule.id)).where(
                    Rule.ruleset_id == ruleset.id, Rule.status.in_(allowed)
                )
            )
            if not approved:
                raise RulesetRegistryError(
                    "ruleset_not_ready", f"Набор {ruleset.id} не подтверждён: {exc}"
                ) from exc
        raise RulesetRegistryError(
            "ruleset_compilation_failed", f"Набор {ruleset.id} не компилируется: {exc}"
        ) from exc


def resolve_ready_ruleset_by_guideline_hash(
    session: Session,
    text_hash: str,
    *,
    statuses: Iterable[str] = READY_RULESET_STATUSES,
    rule_statuses: Iterable[str] | None = DEFAULT_COMPILED_STATUSES,
) -> EngineRuleSet:
    """Возвращает готовый движковый набор для текста методички.

    :raises RulesetRegistryError: ``guideline_not_found`` — методички с таким
        хешем нет; ``ruleset_not_ready`` — карточка есть, но подтверждённого
        набора нет; ``ruleset_compilation_failed`` — данные не компилируются.
        Базовый набор здесь никогда не подставляется.
    """
    normalized = (text_hash or "").strip().lower()
    guideline = session.scalar(select(Guideline).where(Guideline.text_hash == normalized))
    if guideline is None:
        raise RulesetRegistryError(
            "guideline_not_found", "Методичка с указанным text_hash не найдена"
        )
    ruleset = find_ready_ruleset_by_guideline_hash(session, normalized, statuses=statuses)
    if ruleset is None:
        raise RulesetRegistryError(
            "ruleset_not_ready",
            "Для методички нет подтверждённого или активного набора правил",
        )
    return compile_registered_ruleset(session, ruleset.id, statuses=rule_statuses)
