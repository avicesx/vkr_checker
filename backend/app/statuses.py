"""Статусы проверки и таймауты фоновой обработки.

Единый источник правды для API, RQ-задач и пайплайна: строки статусов
попадают в ``upload_check.status`` и в ответы API, поэтому меняются только
здесь. Очередь — RQ поверх Redis, а ``upload_check`` остаётся хранилищем
состояния и точкой fencing по номеру попытки.
"""

from __future__ import annotations

#: Состояния записи ``upload_check``.
STATUS_UPLOADED = "uploaded"
STATUS_QUEUED = "queued"
STATUS_PROCESSING = "processing"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"

#: Терминальные состояния: дальше задачу двигает только новая постановка.
TERMINAL_STATUSES = frozenset({STATUS_COMPLETED, STATUS_FAILED})

#: Состояния, из которых RQ-задача имеет право начать новую попытку.
RUNNABLE_STATUSES = frozenset({STATUS_QUEUED, STATUS_FAILED})

#: Сколько секунд задача может оставаться в ``processing`` до вмешательства.
DEFAULT_PROCESSING_TIMEOUT = 600.0

#: Ограничение времени одной проверки внутри пайплайна (для логов и политики).
DEFAULT_CHECK_TIMEOUT = 300.0

#: Сколько выдач задачи допускается: первая и два повтора RQ.
MAX_ATTEMPTS = 3

#: Задержки повторов RQ в секундах: 1-я и 2-я повторные попытки.
RETRY_INTERVALS = (60, 180)

#: Машиночитаемый код ошибки задачи, не уложившейся в отведённое время.
STALE_ERROR_CODE = "timeout"

#: Понятные пользователю названия статусов для сообщений и логов.
STATUS_LABELS = {
    STATUS_UPLOADED: "загружена",
    STATUS_QUEUED: "в очереди",
    STATUS_PROCESSING: "обрабатывается",
    STATUS_COMPLETED: "завершена",
    STATUS_FAILED: "завершилась ошибкой",
}


def attempts_word(count: int) -> str:
    """Склоняет «попытка» для числа ``count`` (1 попытку, 3 попытки)."""
    remainder_100 = count % 100
    remainder_10 = count % 10
    if 11 <= remainder_100 <= 14:
        return "попыток"
    if remainder_10 == 1:
        return "попытку"
    if remainder_10 in (2, 3, 4):
        return "попытки"
    return "попыток"


def timeout_error_message(
    timeout: float = DEFAULT_PROCESSING_TIMEOUT,
    attempts: int = MAX_ATTEMPTS,
) -> str:
    """Текст терминальной ошибки для задачи, зависшей в ``processing``."""
    seconds = int(round(timeout))
    return (
        "Проверка не завершилась за отведённое время "
        f"({seconds} с) и исчерпала {attempts} {attempts_word(attempts)} обработки"
    )
