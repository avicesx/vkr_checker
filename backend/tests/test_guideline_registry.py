"""Интеграционные тесты реестра извлечённых рулсетов на PostgreSQL.

Проверяются сохранение результата извлечения, привязка к хешу текста
методички, идемпотентность регистрации, выбор версии для проверки, сборка
движкового набора, явные ошибки отсутствия готового набора и запрет
молчаливой подстановки base.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.engine import make_url

from app.database import create_database_engine, create_session_factory
from app.migrations import apply_migrations
from app.models import Guideline, Rule, RuleSet, RuleType
from app.rule_types import DEFAULT_SCOPE_BY_CODE
from services.guideline_registry import (
    RulesetRegistryError,
    compile_registered_ruleset,
    find_ready_ruleset_by_guideline_hash,
    find_ready_ruleset_by_guideline_text,
    get_ruleset_by_id,
    guideline_text_hash,
    register_extracted_ruleset,
    resolve_ready_ruleset_by_guideline_hash,
    save_extracted_ruleset,
)
from services.rulesets import (
    RulesetResolutionError,
    resolve_base_ruleset,
    resolve_ruleset,
    resolve_ruleset_for_check,
)

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="Для тестов реестра рулсетов задайте TEST_DATABASE_URL PostgreSQL",
)


@pytest.fixture()
def database_url() -> Iterator[str]:
    """Отдельная временная база с актуальными миграциями на каждый тест."""
    url = make_url(TEST_DATABASE_URL or "")
    name = f"{url.database}_registry_{os.urandom(4).hex()}"
    if not re.fullmatch(r"[a-z0-9_]+", name):
        pytest.skip("Имя базы из TEST_DATABASE_URL не подходит для временной")
    temporary_url = url.set(database=name).render_as_string(hide_password=False)
    admin_url = url.set(database="postgres").render_as_string(hide_password=False)
    admin_engine = create_database_engine(admin_url).execution_options(
        isolation_level="AUTOCOMMIT"
    )
    try:
        with admin_engine.connect() as connection:
            connection.exec_driver_sql(f'CREATE DATABASE "{name}"')
        apply_migrations(temporary_url)
        yield temporary_url
    finally:
        with admin_engine.connect() as connection:
            connection.exec_driver_sql(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                f"WHERE datname = '{name}' AND pid <> pg_backend_pid() "
                "AND backend_type = 'client backend'"
            )
            connection.exec_driver_sql(f'DROP DATABASE IF EXISTS "{name}"')
        admin_engine.dispose()


@pytest.fixture()
def session_factory(database_url: str):
    engine = create_database_engine(database_url)
    factory = create_session_factory(engine)
    try:
        yield factory
    finally:
        engine.dispose()


def _result(
    *,
    ruleset_id: str = "fake-guideline",
    size_pt: int = 14,
    margin_left_mm: int = 30,
    message: str | None = None,
) -> dict[str, Any]:
    return {
        "extraction": {"model": "fake-extractor", "source_file": "guidelines.docx"},
        "ruleset": {
            "ruleset_id": ruleset_id,
            "ruleset_version": "0.1.0",
            "description": "Требования методички",
            "rules": [
                {
                    "rule_id": "ext-font",
                    "code": "font",
                    "params": {"family": "Times New Roman", "size_pt": size_pt},
                    "strictness": "warning",
                    "message": message
                    or "Требование: основной текст Times New Roman 14 пт",
                    "quote": "1. Шрифт Times New Roman, 14 пт",
                    "quote_location": "п. 1",
                    "target": {"scope": DEFAULT_SCOPE_BY_CODE["font"]},
                },
                {
                    "rule_id": "ext-margin",
                    "code": "margin",
                    "params": {"left_mm": margin_left_mm},
                    "message": "Требование: левое поле 30 мм",
                    "quote": "Поля: левое 30 мм",
                },
            ],
        },
    }


def _approve(factory, ruleset_id: int, *, ruleset_status: str = "approved") -> None:
    with factory.begin() as session:
        session.execute(
            update(RuleSet).where(RuleSet.id == ruleset_id).values(status=ruleset_status)
        )
        session.execute(
            update(Rule).where(Rule.ruleset_id == ruleset_id).values(status="approved")
        )


def _snapshot(factory, ruleset_id: int) -> dict[str, Any]:
    with factory() as session:
        ruleset = session.get(RuleSet, ruleset_id)
        assert ruleset is not None
        rows = session.execute(
            select(Rule, RuleType.code)
            .join(RuleType, RuleType.id == Rule.rule_type_id)
            .where(Rule.ruleset_id == ruleset_id)
            .order_by(Rule.id)
        ).all()
        return {
            "name": ruleset.name,
            "version": ruleset.version,
            "status": ruleset.status,
            "guideline_id": ruleset.guideline_id,
            "parent_ruleset_id": ruleset.parent_ruleset_id,
            "generation_method": ruleset.generation_method,
            "rules": [
                {
                    "id": rule.id,
                    "code": code,
                    "name": rule.name,
                    "params": rule.params,
                    "scope": rule.scope,
                    "quote": rule.quote,
                    "quote_location": rule.quote_location,
                    "strictness": rule.strictness,
                    "status": rule.status,
                    "origin": rule.origin,
                }
                for rule, code in rows
            ],
        }


def test_round_trip_registration_and_hash_lookup(session_factory) -> None:
    text = "Правила оформления ВКР\n1. Шрифт Times New Roman, 14 пт\nПоля: левое 30 мм"
    result = _result()

    with session_factory.begin() as session:
        ruleset = register_extracted_ruleset(
            session,
            result,
            guideline_text=text,
            guideline_title="Методичка кафедры",
            guideline_source="extraction",
            guideline_file_path="/uploads/guidelines.docx",
        )
        ruleset_id = ruleset.id

    assert ruleset_id is not None
    snap = _snapshot(session_factory, ruleset_id)
    assert snap["name"] == "fake-guideline"
    assert snap["version"] == 1
    assert snap["status"] == "review"
    assert snap["generation_method"] == "extraction"
    assert snap["parent_ruleset_id"] is None
    assert [rule["code"] for rule in snap["rules"]] == ["font", "margin"]
    font, margin = snap["rules"]
    assert font["name"] == "Требование: основной текст Times New Roman 14 пт"
    assert font["params"] == {"family": "Times New Roman", "size_pt": 14}
    assert font["scope"] == DEFAULT_SCOPE_BY_CODE["font"]
    assert font["strictness"] == "warning"
    assert font["quote"] == "1. Шрифт Times New Roman, 14 пт"
    assert font["quote_location"] == "п. 1"
    assert font["status"] == "review"
    assert font["origin"] == "llm"
    # Область и strictness по умолчанию восстановлены из каталога/контракта.
    assert margin["scope"] == DEFAULT_SCOPE_BY_CODE["margin"]
    assert margin["strictness"] == "error"

    with session_factory() as session:
        guideline = session.scalar(
            select(Guideline).where(Guideline.text_hash == guideline_text_hash(text))
        )
        assert guideline is not None
        assert guideline.title == "Методичка кафедры"
        assert guideline.source == "extraction"
        assert guideline.file_path == "/uploads/guidelines.docx"
        assert guideline.confirmed is False
        assert guideline.raw_text == text
        assert get_ruleset_by_id(session, ruleset_id).id == ruleset_id
        assert get_ruleset_by_id(session, str(ruleset_id)).id == ruleset_id
        assert get_ruleset_by_id(session, "not-an-id") is None

    # До подтверждения набор не выбирается для проверки.
    with session_factory() as session:
        digest = guideline_text_hash(text)
        assert find_ready_ruleset_by_guideline_hash(session, digest) is None
        with pytest.raises(RulesetRegistryError) as exc_info:
            compile_registered_ruleset(session, ruleset_id)
        assert exc_info.value.code == "ruleset_not_ready"
        with pytest.raises(RulesetRegistryError) as exc_info:
            resolve_ready_ruleset_by_guideline_hash(session, digest)
        assert exc_info.value.code == "ruleset_not_ready"

    _approve(session_factory, ruleset_id)

    with session_factory() as session:
        digest = guideline_text_hash(text)
        found = find_ready_ruleset_by_guideline_hash(session, digest)
        assert found is not None and found.id == ruleset_id
        found_by_text = find_ready_ruleset_by_guideline_text(session, text)
        assert found_by_text is not None and found_by_text.id == ruleset_id
        compiled = compile_registered_ruleset(session, ruleset_id)
        assert compiled.ruleset_id == f"db-{ruleset_id}"
        assert compiled.ruleset_version == "1"
        assert [rule.code for rule in compiled.rules] == ["font", "margin"]
        assert compiled.rules[0].message == font["name"]
        assert compiled.rules[0].params.model_dump()["family"] == font["params"]["family"]
        assert compiled.rules[0].params.model_dump()["size_pt"] == font["params"]["size_pt"]
        assert compiled.rules[0].strictness == "warning"
        assert compiled.rules[1].strictness == "error"
        resolved = resolve_ready_ruleset_by_guideline_hash(session, digest)
        assert resolved.ruleset_id == f"db-{ruleset_id}"
        assert len(resolved.rules) == 2

    # Тот же текст с другим форматированием и то же содержимое правил:
    # возвращается существующая строка, дублей нет.
    same_text = "  Правила   оформления ВКР\t1. Шрифт Times New Roman, 14 пт  Поля: левое 30 мм  "
    assert guideline_text_hash(same_text) == guideline_text_hash(text)
    with session_factory.begin() as session:
        again = save_extracted_ruleset(
            session, result, guideline_text=same_text, guideline_title="Другое имя"
        )
        assert again.id == ruleset_id

    with session_factory() as session:
        assert session.scalar(select(func.count(Guideline.id))) == 1
        assert session.scalar(select(func.count(RuleSet.id))) == 1
        assert session.scalar(select(func.count(Rule.id))) == 2
        # Идемпотентность не откатывает подтверждение и не плодит версии.
        assert _snapshot(session_factory, ruleset_id)["status"] == "approved"


def test_long_rule_message_is_truncated_without_losing_extraction(session_factory) -> None:
    """Длинный message усекается до rules.name и не валит всю регистрацию."""
    text = "Методичка с очень длинной формулировкой требования"
    long_message = "Требование: " + "шрифт Times New Roman 14 пт; " * 30
    with session_factory.begin() as session:
        ruleset = register_extracted_ruleset(
            session, _result(message=long_message), guideline_text=text
        )
        ruleset_id = ruleset.id
    snapshot = _snapshot(session_factory, ruleset_id)
    assert len(snapshot["rules"]) == 2
    assert snapshot["rules"][0]["name"] == long_message.strip()[:255]


def test_changed_content_gets_next_version_and_selection_prefers_active(session_factory) -> None:
    text = "Уникальная методичка для проверки версий"
    with session_factory.begin() as session:
        first = register_extracted_ruleset(session, _result(size_pt=14), guideline_text=text)
        first_id = first.id
    _approve(session_factory, first_id)

    with session_factory.begin() as session:
        second = register_extracted_ruleset(session, _result(size_pt=12), guideline_text=text)
        second_id = second.id
    assert second_id != first_id
    second_snap = _snapshot(session_factory, second_id)
    assert second_snap["version"] == 2
    assert second_snap["parent_ruleset_id"] == first_id
    assert second_snap["status"] == "review"

    # v1 подтверждена и остаётся выбираемой, пока v2 на проверке.
    with session_factory() as session:
        ready = find_ready_ruleset_by_guideline_hash(session, guideline_text_hash(text))
        assert ready is not None and ready.id == first_id

    # Повторная регистрация старого содержимого возвращает v1, а не создаёт v3.
    with session_factory.begin() as session:
        repeated = register_extracted_ruleset(session, _result(size_pt=14), guideline_text=text)
        assert repeated.id == first_id
    with session_factory() as session:
        assert session.scalar(select(func.count(RuleSet.id))) == 2

    _approve(session_factory, second_id, ruleset_status="active")
    with session_factory() as session:
        ready = find_ready_ruleset_by_guideline_hash(session, guideline_text_hash(text))
        assert ready is not None and ready.id == second_id
        # Активная v2 важнее подтверждённой v1.
        compiled = resolve_ready_ruleset_by_guideline_hash(session, guideline_text_hash(text))
        assert compiled.ruleset_version == "2"
        assert compiled.rules[0].params.size_pt == 12

    # Новая активная версия архивирует предыдущую активную.
    with session_factory.begin() as session:
        third = register_extracted_ruleset(
            session,
            _result(size_pt=13),
            guideline_text=text,
            status="active",
        )
        third_id = third.id
    third_snap = _snapshot(session_factory, third_id)
    assert third_snap["version"] == 3
    assert third_snap["status"] == "active"
    assert [rule["status"] for rule in third_snap["rules"]] == ["approved", "approved"]
    assert _snapshot(session_factory, second_id)["status"] == "archived"
    with session_factory() as session:
        ready = find_ready_ruleset_by_guideline_hash(session, guideline_text_hash(text))
        assert ready is not None and ready.id == third_id


def test_missing_and_unconfirmed_sets_are_explicit_errors_without_base(session_factory) -> None:
    unknown_hash = "0" * 64
    with session_factory() as session:
        assert find_ready_ruleset_by_guideline_hash(session, unknown_hash) is None
        with pytest.raises(RulesetRegistryError) as exc_info:
            resolve_ready_ruleset_by_guideline_hash(session, unknown_hash)
        assert exc_info.value.code == "guideline_not_found"
        with pytest.raises(RulesetRegistryError) as exc_info:
            compile_registered_ruleset(session, 999_999)
        assert exc_info.value.code == "ruleset_not_found"

    # Набор активен, но правила ещё не подтверждены: это не готовый набор.
    text = "Методичка с неподтверждёнными правилами"
    with session_factory.begin() as session:
        ruleset = register_extracted_ruleset(session, _result(), guideline_text=text)
        ruleset_id = ruleset.id
        ruleset.status = "active"
    with session_factory() as session:
        with pytest.raises(RulesetRegistryError) as exc_info:
            resolve_ready_ruleset_by_guideline_hash(session, guideline_text_hash(text))
        assert exc_info.value.code == "ruleset_not_ready"

        # Явный выбор base/профиля работает, отсутствие выбора — ошибка.
        base = resolve_base_ruleset()
        assert resolve_ruleset("base").ruleset_id == base.ruleset_id
        assert resolve_ruleset_for_check("base", "ignored").ruleset_id == base.ruleset_id
        assert resolve_ruleset("default").ruleset_id == base.ruleset_id
        assert resolve_ruleset_for_check(None, "base").ruleset_id == base.ruleset_id
        for bad in (None, "", "   "):
            with pytest.raises(RulesetResolutionError) as exc_info:
                resolve_ruleset(bad)
            assert exc_info.value.code == "ruleset_not_selected"
            assert isinstance(exc_info.value, Exception)
        with pytest.raises(RulesetResolutionError) as exc_info:
            resolve_ruleset_for_check()
        assert exc_info.value.code == "ruleset_not_selected"
        with pytest.raises(RulesetResolutionError) as exc_info:
            resolve_ruleset_for_check(None, "  ")
        assert exc_info.value.code == "ruleset_not_selected"
        with pytest.raises(RulesetResolutionError) as exc_info:
            resolve_ruleset("no-such-profile-or-id")
        assert exc_info.value.code == "ruleset_unknown"
        with pytest.raises(RulesetResolutionError) as exc_info:
            resolve_ruleset_for_check(explicit="", stored="base")
        assert exc_info.value.code == "ruleset_not_selected"


def test_invalid_registration_is_rejected_atomically(session_factory) -> None:
    text = "Методичка для ошибочных данных"
    breakers: list[tuple[str, dict[str, Any]]] = []
    empty_rules = _result()
    empty_rules["ruleset"]["rules"] = []
    breakers.append(("ruleset_invalid", empty_rules))
    unknown_code = _result()
    unknown_code["ruleset"]["rules"][0]["code"] = "no_such_code"
    breakers.append(("ruleset_invalid", unknown_code))
    bad_scope = _result()
    bad_scope["ruleset"]["rules"][0]["target"] = {"scope": "definitely_not_a_scope"}
    breakers.append(("ruleset_invalid", bad_scope))
    bad_strictness = _result()
    bad_strictness["ruleset"]["rules"][0]["strictness"] = "fatal"
    breakers.append(("ruleset_invalid", bad_strictness))

    for expected_code, payload in breakers:
        with pytest.raises(RulesetRegistryError) as exc_info:
            with session_factory.begin() as session:
                register_extracted_ruleset(session, payload, guideline_text=text)
        assert exc_info.value.code == expected_code

    with pytest.raises(RulesetRegistryError) as exc_info:
        with session_factory.begin() as session:
            register_extracted_ruleset(session, _result(), guideline_text=text, status="draft")
    assert exc_info.value.code == "invalid_ruleset_status"

    with pytest.raises(RulesetRegistryError) as exc_info:
        with session_factory.begin() as session:
            register_extracted_ruleset(session, _result(), guideline_text=text, text_hash="a" * 64)
    assert exc_info.value.code == "text_hash_mismatch"

    with pytest.raises(RulesetRegistryError) as exc_info:
        with session_factory.begin() as session:
            register_extracted_ruleset(session, _result())
    assert exc_info.value.code == "text_hash_required"

    with session_factory() as session:
        assert session.scalar(select(func.count(Guideline.id))) == 0
        assert session.scalar(select(func.count(RuleSet.id))) == 0
        assert session.scalar(select(func.count(Rule.id))) == 0
