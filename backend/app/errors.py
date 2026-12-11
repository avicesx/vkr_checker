"""Ошибки очереди проверок и подготовка понятных пользователю сообщений.

Модуль не зависит от пайплайна на уровне импорта: ``services.check_pipeline``
сам импортирует ``app.statuses``/``app.errors``, поэтому санитайзер путей
подгружается лениво, а при недоступности пайплайна работает локальный
резервный вариант.
"""

from __future__ import annotations

import logging
import re

LOGGER = logging.getLogger(__name__)

#: Код ошибки, когда проверку не удалось поставить в Redis.
QUEUE_UNAVAILABLE_CODE = "queue_unavailable"

#: Понятный пользователю текст недоступности очереди (отдаётся в HTTP 503).
QUEUE_UNAVAILABLE_MESSAGE = (
    "Очередь обработки временно недоступна: сервис Redis не отвечает. "
    "Проверка не поставлена в очередь — попробуйте отправить её позже."
)

#: Резервное выражение для путей, если санитайзер пайплайна недоступен.
_WINDOWS_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s'\"]+")
_POSIX_PATH_RE = re.compile(r"(?<![\w.])/(?:[^\s'\"/]+/)*[^\s'\"/]+")


class OwnershipLostError(RuntimeError):
    """Исполнитель потерял право писать результат проверки.

    Номер попытки из ``app.jobs.start_attempt`` — это fencing-токен: пока
    строка остаётся в ``processing`` с тем же ``attempts``, исполнитель
    владеет задачей. Повторная выдача (после таймаута или из RQ) увеличивает
    ``attempts``, после чего старый исполнитель обязан прекратить работу и не
    трогать находки и артефакты нового владельца.
    """


class QueueUnavailableError(RuntimeError):
    """Очередь Redis недоступна: задачу не удалось поставить в RQ."""

    code = QUEUE_UNAVAILABLE_CODE
    error_message = QUEUE_UNAVAILABLE_MESSAGE


class CheckNotFoundError(LookupError):
    """Записи ``upload_check`` с таким идентификатором нет."""


def failure_details(exc: BaseException) -> tuple[str, str]:
    """Возвращает код и текст ошибки пайплайна для терминального ``failed``."""
    code = getattr(exc, "error_code", None) or getattr(exc, "code", None)
    message = getattr(exc, "error_message", None) or str(exc) or exc.__class__.__name__
    if not code:
        code = "pipeline_unavailable" if isinstance(exc, ImportError) else "internal_error"
    return str(code), str(message)


def sanitize_failure_message(
    message: str,
    *,
    source=None,
    storage_dir=None,
) -> str:
    """Убирает абсолютные и внутренние пути из текста ошибки для API.

    Основную работу делает санитайзер пайплайна (он знает про каталоги
    хранилища); если модуль недоступен, используется локальное резервное
    правило, оставляющее только имя файла.
    """
    try:
        from services.check_pipeline import sanitize_error_message

        return sanitize_error_message(
            message,
            source=source,
            storage_dir=storage_dir,
        )
    except Exception:  # pragma: no cover - защита от сбоя импорта пайплайна
        LOGGER.debug("Санитайзер пайплайна недоступен", exc_info=True)
        value = " ".join(str(message or "").split())
        if not value:
            return "Не удалось выполнить проверку"
        value = _WINDOWS_PATH_RE.sub(lambda match: _basename(match.group(0)), value)
        value = _POSIX_PATH_RE.sub(lambda match: _basename(match.group(0)), value)
        return " ".join(value.split())


def _basename(path: str) -> str:
    """Возвращает последний сегмент пути, сохраняя понятное имя файла."""
    return re.split(r"[\\/]", path.rstrip("\\/"))[-1]
