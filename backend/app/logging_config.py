"""Настройка логирования: обычный текст или структурированный JSON.

По умолчанию формат логов не меняется (его задают uvicorn и воркер). Если
задан ``LOG_JSON=1``, все записи корневого логгера выводятся одной JSON-строкой
с полями ``ts``, ``level``, ``logger``, ``message`` и структурированными
дополнениями (``check_id``, ``stage``, ``duration``, ``status``, ``error_code``
и другие). Внешние зависимости для этого не нужны.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from datetime import datetime, timezone
from typing import Any, Mapping

#: Поля, которые добавляются в JSON, если код передал их через ``extra``.
STRUCTURED_FIELDS = (
    "check_id",
    "extraction_id",
    "stage",
    "duration",
    "status",
    "attempts",
    "rules_count",
    "error_code",
    "timeout",
    "total_findings",
    "event",
)

_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})


def json_logs_enabled() -> bool:
    """Включён ли JSON-формат переменной окружения ``LOG_JSON``."""
    return os.environ.get("LOG_JSON", "").strip().lower() in _TRUE_VALUES


class JsonFormatter(logging.Formatter):
    """Форматирует запись лога в одну JSON-строку с русским текстом как есть."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(
                record.created, tz=timezone.utc
            ).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for name in STRUCTURED_FIELDS:
            value = getattr(record, name, None)
            if value is not None:
                payload[name] = value
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


def configure_logging(
    level: str | int | None = None,
    *,
    json_logs: bool | None = None,
) -> logging.Handler | None:
    """Включает JSON-логи, если они запрошены; иначе ничего не меняет.

    Возвращает установленный обработчик или ``None``, когда формат остался
    прежним. Повторный вызов не создаёт дублей: прежний JSON-обработчик
    заменяется новым.
    """
    enabled = json_logs_enabled() if json_logs is None else json_logs
    if not enabled:
        return None

    root = logging.getLogger()
    configured_level = level or os.environ.get("LOG_LEVEL", "INFO")
    try:
        root.setLevel(configured_level)
    except (TypeError, ValueError):
        root.setLevel(logging.INFO)
        configured_level = "INFO"

    for handler in list(root.handlers):
        if getattr(handler, "_dsh_json", False):
            root.removeHandler(handler)
            handler.close()

    handler = logging.StreamHandler(sys.stdout)
    handler._dsh_json = True  # type: ignore[attr-defined]
    handler.setFormatter(JsonFormatter())
    root.addHandler(handler)
    return handler


def structured_extra(**fields: Any) -> Mapping[str, Any]:
    """Оставляет только непустые структурированные поля для ``logger.*(extra=...)``."""
    return {key: value for key, value in fields.items() if value is not None}
