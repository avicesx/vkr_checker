import os
from urllib.parse import parse_qs, urlsplit

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import sessionmaker

DEFAULT_TIMEZONE = "UTC"
"""Зона соединения с PostgreSQL: всё время в API и воркерах ведётся в UTC."""


def _utc_connect_args(database_url: str) -> dict[str, str]:
    """Возвращает аргументы подключения psycopg с зоной сессии UTC.

    PostgreSQL отдаёт ``timestamptz`` в зоне сессии, а сессия наследует зону
    сервера или хоста: на машине вне UTC одно и то же поле читалось как
    ``+05:00`` и не совпадало с только что созданным значением ``…Z``. Зона
    фиксируется при подключении, поэтому UTC получают и API, и воркеры, и
    тестовые движки, а не только отдельная Pydantic-схема.
    """
    options = f"-c timezone={DEFAULT_TIMEZONE}"
    # Не теряем options, если они уже заданы в URL: добавляем свою настройку
    # последней, чтобы она имела приоритет.
    existing = parse_qs(urlsplit(database_url).query).get("options", [""])[0].strip()
    if existing:
        options = f"{existing} {options}"
    return {"options": options}


def create_database_engine(database_url: str) -> Engine:
    """Создаёт engine только для PostgreSQL с зоной соединения UTC."""
    if database_url.startswith("postgres://"):
        database_url = database_url.replace(
            "postgres://", "postgresql+psycopg://", 1
        )
    elif database_url.startswith("postgresql://"):
        database_url = database_url.replace(
            "postgresql://", "postgresql+psycopg://", 1
        )
    elif not database_url.startswith("postgresql+psycopg://"):
        raise ValueError("Поддерживается только PostgreSQL с драйвером psycopg")
    return create_engine(
        database_url,
        pool_pre_ping=True,
        connect_args=_utc_connect_args(database_url),
    )


def create_session_factory(engine: Engine) -> sessionmaker:
    """Создаёт фабрику SQLAlchemy-сессий для приложения."""
    return sessionmaker(autocommit=False, autoflush=False, bind=engine)
