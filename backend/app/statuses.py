"""Статусы проверки, их русские подписи и таймауты фоновой обработки.

Единый источник правды для API, RQ-задач и пайплайна: строки статусов
попадают в ``upload_check.status`` и в ответы API, поэтому меняются только
здесь. Очередь — RQ поверх Redis, а ``upload_check`` остаётся хранилищем
состояния и точкой fencing по номеру попытки.

Состояния ровно четыре: ``queued``, ``processing``, ``completed`` и
``failed``. Пятое состояние прежних версий ``uploaded`` больше не
используется: POST сразу ставит проверку в ``queued``. Старые строки
``uploaded`` переводятся в ``queued`` миграцией ``b7e2d4c9f1a3``, а на
чтении дополнительно нормализуются через :func:`normalize_status`, чтобы
API не отдавал неизвестный статус даже на непромигрированной базе.
"""

from __future__ import annotations

#: Состояния записи ``upload_check``.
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

#: Как часто воркер проверок запускает реапер зависших строк, в секундах.
DEFAULT_REAPER_INTERVAL = 60.0

#: Машиночитаемый код ошибки задачи, не уложившейся в отведённое время.
STALE_ERROR_CODE = "timeout"

#: Статус прежних версий: запись создавалась до постановки в очередь.
LEGACY_STATUS_UPLOADED = "uploaded"

#: Легаси-статусы, которые на чтении считаются актуальными.
LEGACY_STATUS_ALIASES = {LEGACY_STATUS_UPLOADED: STATUS_QUEUED}

#: Понятные пользователю подписи статусов (их показывает API и веб-интерфейс).
STATUS_LABELS = {
    STATUS_QUEUED: "в очереди",
    STATUS_PROCESSING: "в работе",
    STATUS_COMPLETED: "готово",
    STATUS_FAILED: "ошибка",
}

#: Подпись для статуса, которого нет в текущей схеме.
UNKNOWN_STATUS_LABEL = "неизвестный статус"


def normalize_status(value: str) -> str:
    """Приводит статус к актуальному набору состояний.

    Единственное легаси-значение — ``uploaded``; оно трактуется как
    ``queued``. Неизвестные строки возвращаются как есть, чтобы API мог
    показать их без падения.
    """
    raw = str(value or "").strip()
    return LEGACY_STATUS_ALIASES.get(raw, raw)


def status_label(value: str | None) -> str:
    """Русская подпись статуса; для неизвестного значения — нейтральный текст."""
    return STATUS_LABELS.get(normalize_status(value or ""), UNKNOWN_STATUS_LABEL)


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
        "Проверка заняла слишком много времени: обработка не завершилась за "
        f"{seconds} с и исчерпала {attempts} {attempts_word(attempts)}. "
        "Попробуйте отправить документ ещё раз."
    )


def reaper_timeout_message(
    timeout: float = DEFAULT_PROCESSING_TIMEOUT,
    attempts: int = 1,
) -> str:
    """Текст ошибки, которой реапер закрывает зависшую ``processing``-строку.

    Сообщение не утверждает, что попытки исчерпаны: реапер закрывает и первую
    попытку, если воркер перестал отвечать (например, упал с
    ``AbandonedJobError``).
    """
    seconds = int(round(timeout))
    attempts_word_value = attempts_word(attempts)
    return (
        "Проверка зависла в работе: воркер не завершил обработку за "
        f"{seconds} с (попыток: {attempts} {attempts_word_value}). "
        "Задача закрыта как timeout — отправьте документ ещё раз."
    )
