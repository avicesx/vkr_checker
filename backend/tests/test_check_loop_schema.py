"""Тесты схемы очереди проверок и таблицы находок.

Каждый тест работает на отдельной временной базе, созданной рядом с
TEST_DATABASE_URL, и удаляет её после проверки: основная тестовая база не
меняется. Без TEST_DATABASE_URL тесты пропускаются.
"""

from __future__ import annotations

import os
import re
from uuid import uuid4

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import ProgrammingError

from app.database import create_database_engine
from app.migrations import apply_migrations, build_alembic_config

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="Для тестов схемы задайте TEST_DATABASE_URL PostgreSQL",
)

BASELINE_REVISION = "95f6b91fcc64"
HEAD_REVISION = "c9d4e8a72f10"

BASELINE_UPLOAD_CHECK_COLUMNS = [
    "id",
    "status",
    "created_at",
    "thesis_filename",
    "thesis_path",
    "guidelines_filename",
    "guidelines_path",
]

TIMESTAMP_COLUMNS = ("queued_at", "started_at", "finished_at", "next_attempt_at")
VARCHAR_COLUMNS = {
    "error_code": 64,
    "stage": 32,
    "parse_mode": 32,
    "ruleset_id": 64,
    "thesis_pdf_path": 1024,
}
TEXT_COLUMNS = ("error_message", "report_path", "annotated_path")
COUNTER_COLUMNS = (
    "attempts",
    "total_findings",
    "error_count",
    "warning_count",
    "advice_count",
    "unchecked_count",
)

NEW_UPLOAD_CHECK_COLUMNS = (
    TIMESTAMP_COLUMNS + tuple(VARCHAR_COLUMNS) + TEXT_COLUMNS + COUNTER_COLUMNS
)

FINDING_COLUMNS = [
    "id",
    "check_id",
    "rule_key",
    "code",
    "kind",
    "severity",
    "evidence",
    "confidence",
    "message",
    "expected_text",
    "found_text",
    "block_id",
    "container_type",
    "page_start",
    "page_end",
    "section",
    "char_start",
    "char_end",
    "snippet",
    "position",
    "created_at",
]

FINDING_INDEXES = {
    "ix_finding_check_id_kind": ["check_id", "kind"],
    "ix_finding_code": ["code"],
}


def _temporary_database_urls(base_url: str) -> tuple[str, str, str]:
    """Возвращает URL временной базы, её имя и URL служебной базы postgres."""
    url = make_url(base_url)
    if not url.database:
        pytest.skip("TEST_DATABASE_URL не содержит имени базы")
    name = f"{url.database}_loop_{uuid4().hex[:8]}"
    if not re.fullmatch(r"[a-z0-9_]+", name):
        pytest.skip("Имя базы из TEST_DATABASE_URL не подходит для временной")
    temporary_url = url.set(database=name).render_as_string(hide_password=False)
    admin_url = url.set(database="postgres").render_as_string(hide_password=False)
    return temporary_url, name, admin_url


@pytest.fixture()
def empty_database_url() -> str:
    """Создаёт пустую временную базу и удаляет её после теста."""
    temporary_url, name, admin_url = _temporary_database_urls(TEST_DATABASE_URL or "")
    admin_engine = create_database_engine(admin_url).execution_options(
        isolation_level="AUTOCOMMIT"
    )
    try:
        try:
            with admin_engine.connect() as connection:
                connection.execute(text(f'CREATE DATABASE "{name}"'))
        except ProgrammingError as exc:
            pytest.skip(f"Нет прав на создание временной базы: {exc}")
        yield temporary_url
    finally:
        with admin_engine.connect() as connection:
            connection.execute(
                text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = :name AND pid <> pg_backend_pid() "
                    "AND backend_type = 'client backend'"
                ),
                {"name": name},
            )
            connection.execute(text(f'DROP DATABASE IF EXISTS "{name}"'))
        admin_engine.dispose()


def _columns(engine: Engine, table: str) -> dict[str, dict]:
    return {column["name"]: column for column in inspect(engine).get_columns(table)}


def _current_revision(engine: Engine) -> str:
    with engine.connect() as connection:
        return connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()


def _insert_upload_check(engine: Engine, check_id: str) -> None:
    """Вставляет запись, зная только колонки baseline-схемы."""
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO upload_check (id, status, created_at, thesis_filename, "
                "thesis_path, guidelines_filename, guidelines_path) VALUES "
                "(:id, 'uploaded', now(), 'thesis.pdf', '/data/thesis.pdf', "
                "'guide.pdf', '/data/guide.pdf')"
            ),
            {"id": check_id},
        )


def test_migration_goes_up_down_and_up_again(empty_database_url: str) -> None:
    """Ревизия поднимается, откатывается до baseline и снова поднимается."""
    engine = create_database_engine(empty_database_url)
    try:
        apply_migrations(engine)
        head = ScriptDirectory.from_config(
            build_alembic_config(empty_database_url)
        ).get_current_head()
        assert head == HEAD_REVISION
        assert _current_revision(engine) == HEAD_REVISION
        assert set(_columns(engine, "upload_check")) == set(
            BASELINE_UPLOAD_CHECK_COLUMNS + list(NEW_UPLOAD_CHECK_COLUMNS)
        )
        assert inspect(engine).has_table("finding")

        config = build_alembic_config(empty_database_url)
        command.downgrade(config, BASELINE_REVISION)

        assert _current_revision(engine) == BASELINE_REVISION
        assert not inspect(engine).has_table("finding")
        assert list(_columns(engine, "upload_check")) == BASELINE_UPLOAD_CHECK_COLUMNS

        command.upgrade(config, "head")

        assert _current_revision(engine) == HEAD_REVISION
        assert inspect(engine).has_table("finding")
        assert set(_columns(engine, "upload_check")) == set(
            BASELINE_UPLOAD_CHECK_COLUMNS + list(NEW_UPLOAD_CHECK_COLUMNS)
        )
        assert list(_columns(engine, "finding")) == FINDING_COLUMNS
    finally:
        engine.dispose()


def test_migration_normalizes_legacy_uploaded_status(
    empty_database_url: str,
) -> None:
    """Ревизия переводит старые строки uploaded в queued и заполняет queued_at."""
    engine = create_database_engine(empty_database_url)
    try:
        config = build_alembic_config(empty_database_url)
        command.upgrade(config, "a1f4c7d92b60")
        check_id = str(uuid4())
        _insert_upload_check(engine, check_id)
        with engine.begin() as connection:
            connection.execute(
                text(
                    "UPDATE upload_check SET status = 'uploaded', "
                    "queued_at = NULL WHERE id = :id"
                ),
                {"id": check_id},
            )

        command.upgrade(config, "head")

        with engine.connect() as connection:
            status, queued_at = connection.execute(
                text(
                    "SELECT status, queued_at FROM upload_check WHERE id = :id"
                ),
                {"id": check_id},
            ).one()
        assert status == "queued"
        assert queued_at is not None
    finally:
        engine.dispose()


def test_upload_check_queue_columns_and_defaults(empty_database_url: str) -> None:
    """Новые колонки upload_check имеют нужный тип, nullable и DEFAULT 0."""
    engine = create_database_engine(empty_database_url)
    try:
        apply_migrations(engine)
        columns = _columns(engine, "upload_check")

        for name in TIMESTAMP_COLUMNS:
            assert columns[name]["nullable"] is True, name
            assert columns[name]["type"].timezone is True, name

        for name, length in VARCHAR_COLUMNS.items():
            assert columns[name]["nullable"] is True, name
            assert columns[name]["type"].length == length, name

        for name in TEXT_COLUMNS:
            assert columns[name]["nullable"] is True, name

        for name in COUNTER_COLUMNS:
            assert columns[name]["nullable"] is False, name
            assert str(columns[name]["default"]) == "0", name

        # Значения по умолчанию работают и на уровне БД, а не только в модели.
        check_id = str(uuid4())
        _insert_upload_check(engine, check_id)
        with engine.connect() as connection:
            row = connection.execute(
                text(
                    f"SELECT {', '.join(COUNTER_COLUMNS)} FROM upload_check "
                    "WHERE id = :id"
                ),
                {"id": check_id},
            ).one()
        assert tuple(int(value) for value in row) == (0,) * len(COUNTER_COLUMNS)
    finally:
        engine.dispose()


def test_finding_table_shape_indexes_and_foreign_key(
    empty_database_url: str,
) -> None:
    """Таблица finding создана с нужными колонками, индексами и FK."""
    engine = create_database_engine(empty_database_url)
    try:
        apply_migrations(engine)
        inspector = inspect(engine)

        columns = _columns(engine, "finding")
        assert list(columns) == FINDING_COLUMNS

        nullable = {
            "id": False,
            "check_id": False,
            "rule_key": False,
            "code": False,
            "kind": False,
            "severity": True,
            "evidence": False,
            "confidence": True,
            "message": False,
            "expected_text": True,
            "found_text": True,
            "block_id": True,
            "container_type": True,
            "page_start": True,
            "page_end": True,
            "section": True,
            "char_start": True,
            "char_end": True,
            "snippet": True,
            "position": False,
            "created_at": False,
        }
        for name, expected in nullable.items():
            assert columns[name]["nullable"] is expected, name

        assert str(columns["id"]["type"]).upper() == "BIGINT"
        assert columns["confidence"]["type"].__class__.__name__ == "NUMERIC"
        assert columns["created_at"]["type"].timezone is True
        assert str(columns["created_at"]["default"]) == "now()"

        assert inspector.get_pk_constraint("finding")["constrained_columns"] == ["id"]

        foreign_keys = inspector.get_foreign_keys("finding")
        assert len(foreign_keys) == 1
        assert foreign_keys[0]["constrained_columns"] == ["check_id"]
        assert foreign_keys[0]["referred_table"] == "upload_check"
        assert foreign_keys[0]["referred_columns"] == ["id"]
        assert (foreign_keys[0].get("options") or {}).get("ondelete") == "CASCADE"

        indexes = {index["name"]: index for index in inspector.get_indexes("finding")}
        for name, expected_columns in FINDING_INDEXES.items():
            assert indexes[name]["column_names"] == expected_columns, name
            assert indexes[name]["unique"] is False, name
        assert set(indexes) == set(FINDING_INDEXES)
        assert "ix_finding_check_id" not in indexes
    finally:
        engine.dispose()


def test_finding_is_removed_with_upload_check(empty_database_url: str) -> None:
    """ON DELETE CASCADE уносит находки вместе с записью загрузки."""
    engine = create_database_engine(empty_database_url)
    try:
        apply_migrations(engine)
        check_id = str(uuid4())
        _insert_upload_check(engine, check_id)

        with engine.begin() as connection:
            for position in (1, 2):
                connection.execute(
                    text(
                        "INSERT INTO finding (check_id, rule_key, code, kind, "
                        "evidence, message, position) VALUES "
                        "(:check_id, :rule_key, :code, 'violation', 'text', "
                        "'сообщение', :position)"
                    ),
                    {
                        "check_id": check_id,
                        "rule_key": f"rule-{position}",
                        "code": f"1.{position}",
                        "position": position,
                    },
                )
            created_at = connection.execute(
                text("SELECT created_at FROM finding WHERE check_id = :id"),
                {"id": check_id},
            ).scalars().all()
        assert len(created_at) == 2
        assert all(value is not None for value in created_at)

        with engine.begin() as connection:
            connection.execute(
                text("DELETE FROM upload_check WHERE id = :id"), {"id": check_id}
            )
            left = connection.execute(
                text("SELECT count(*) FROM finding WHERE check_id = :id"),
                {"id": check_id},
            ).scalar_one()
        assert left == 0
    finally:
        engine.dispose()
