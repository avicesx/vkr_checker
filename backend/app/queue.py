"""Очередь проверок в таблице ``upload_check``.

Модуль не управляет транзакциями: каждая функция получает открытую
SQLAlchemy-сессию, а вызывающий код сам решает, когда зафиксировать изменения.
Для ``claim_next`` это принципиально: строка блокируется ``FOR UPDATE`` до
конца транзакции, поэтому воркер фиксирует захват сразу после получения
задачи и не держит блокировку на время пайплайна.

Состояния записи: ``uploaded`` (файлы загружены), ``queued`` (ждёт воркера),
``processing`` (забрана воркером), ``completed`` и ``failed`` (терминальные).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session

from .models import UploadedCheck

#: Сколько раз задача может быть выдана воркеру, прежде чем станет терминальной.
MAX_ATTEMPTS = 3

#: Базовая пауза перед повтором и её предел (экспоненциальная выдержка).
BASE_RETRY_DELAY = timedelta(seconds=30)
MAX_RETRY_DELAY = timedelta(minutes=10)

#: Машиночитаемый код ошибки для задачи, не уложившейся в отведённое время.
STALE_ERROR_CODE = "timeout"

STATUS_UPLOADED = "uploaded"
STATUS_QUEUED = "queued"
STATUS_PROCESSING = "processing"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
TERMINAL_STATUSES = frozenset({STATUS_COMPLETED, STATUS_FAILED})


class OwnershipLostError(RuntimeError):
    """Исполнитель потерял право писать результат проверки.

    Номер попытки из ``claim_next`` — это fencing-токен: пока строка остаётся
    в ``processing`` с тем же ``attempts``, исполнитель владеет задачей.
    Возврат зависшей задачи в очередь или повторный захват меняют ``attempts``,
    после чего старый исполнитель обязан прекратить работу и не трогать
    находки и артефакты нового владельца.
    """


@dataclass(frozen=True)
class ClaimedCheck:
    """Задача, выданная воркеру одним захватом очереди."""

    id: str
    thesis_path: str
    guidelines_path: str
    attempts: int


@dataclass(frozen=True)
class StaleRecovery:
    """Итог возврата зависших задач: кого вернули в очередь и кого закрыли."""

    requeued: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()


def retry_delay(attempts: int) -> timedelta:
    """Возвращает паузу перед повтором после указанного числа попыток.

    Выдержка удваивается с каждой попыткой и ограничена ``MAX_RETRY_DELAY``.
    Для первой попытки это ``BASE_RETRY_DELAY``.
    """
    exponent = max(attempts - 1, 0)
    delay = BASE_RETRY_DELAY * (2**exponent)
    return min(delay, MAX_RETRY_DELAY)


def enqueue(session: Session, check_id: str) -> bool:
    """Ставит проверку в очередь и сбрасывает следы прошлых запусков.

    Возвращает ``True``, если запись существует и обновлена, и ``False``,
    если проверки с таким идентификатором нет.
    """
    result = session.execute(
        update(UploadedCheck)
        .where(UploadedCheck.id == check_id)
        .values(
            status=STATUS_QUEUED,
            queued_at=func.now(),
            next_attempt_at=None,
            started_at=None,
            finished_at=None,
            stage=None,
            error_code=None,
            error_message=None,
            total_findings=0,
            error_count=0,
            warning_count=0,
            advice_count=0,
            unchecked_count=0,
            report_path=None,
            annotated_path=None,
            parse_mode=None,
            ruleset_id=None,
            attempts=0,
        )
    )
    return result.rowcount > 0


def claim_next(session: Session) -> ClaimedCheck | None:
    """Забирает самую старую готовую задачу и переводит её в ``processing``.

    Выборка идёт с ``FOR UPDATE SKIP LOCKED``: два воркера одновременно не
    получат одну строку, а занятая строка не блокирует остальные. Счётчик
    попыток увеличивается здесь же, поэтому ``attempts`` отражает число
    фактических выдач задачи.
    """
    available = or_(
        UploadedCheck.next_attempt_at.is_(None),
        UploadedCheck.next_attempt_at <= func.now(),
    )
    statement = (
        select(UploadedCheck)
        .where(UploadedCheck.status == STATUS_QUEUED, available)
        .order_by(UploadedCheck.created_at)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    check = session.scalars(statement).first()
    if check is None:
        return None

    attempts = (check.attempts or 0) + 1
    check.status = STATUS_PROCESSING
    check.started_at = func.now()
    check.finished_at = None
    check.next_attempt_at = None
    check.stage = None
    check.error_code = None
    check.error_message = None
    check.attempts = attempts
    session.flush()

    return ClaimedCheck(
        id=check.id,
        thesis_path=check.thesis_path,
        guidelines_path=check.guidelines_path,
        attempts=attempts,
    )


def mark_completed(
    session: Session,
    check_id: str,
    *,
    expected_attempt: int | None = None,
    total_findings: int | None = None,
    error_count: int | None = None,
    warning_count: int | None = None,
    advice_count: int | None = None,
    unchecked_count: int | None = None,
    report_path: str | None = None,
    annotated_path: str | None = None,
    parse_mode: str | None = None,
    ruleset_id: str | None = None,
) -> bool:
    """Переводит проверку в ``completed`` и записывает итог пайплайна.

    ``expected_attempt`` — fencing-токен, полученный из ``claim_next``: при
    заданном значении строка обновляется только если она всё ещё
    ``processing`` с этим номером попытки. Иначе возвращается ``False``, и
    вызывающий код не должен считать проверку завершённой. ``None`` сохраняет
    поведение для ручных запусков без очереди.

    Переданные счётчики и пути сохраняются; ``None`` означает «не трогать»
    и оставляет значение, записанное пайплайном или умолчанием БД.
    """
    values: dict[str, object] = {
        "status": STATUS_COMPLETED,
        "stage": None,
        "finished_at": func.now(),
        "next_attempt_at": None,
        "error_code": None,
        "error_message": None,
    }
    optional_fields = {
        "total_findings": total_findings,
        "error_count": error_count,
        "warning_count": warning_count,
        "advice_count": advice_count,
        "unchecked_count": unchecked_count,
        "report_path": report_path,
        "annotated_path": annotated_path,
        "parse_mode": parse_mode,
        "ruleset_id": ruleset_id,
    }
    values.update(
        {name: value for name, value in optional_fields.items() if value is not None}
    )
    statement = update(UploadedCheck).where(UploadedCheck.id == check_id)
    if expected_attempt is not None:
        statement = statement.where(
            UploadedCheck.status == STATUS_PROCESSING,
            UploadedCheck.attempts == expected_attempt,
        )
    result = session.execute(statement.values(**values))
    return result.rowcount > 0


def mark_failed(
    session: Session,
    check_id: str,
    code: str,
    message: str,
    *,
    expected_attempt: int | None = None,
) -> bool:
    """Переводит проверку в терминальный ``failed`` с кодом и текстом ошибки.

    ``expected_attempt`` работает так же, как в ``mark_completed``: при
    заданном токене обновляется только своя попытка в ``processing``. Стадия
    пайплайна не сбрасывается: у ``failed`` сохраняется последняя стадия, на
    которой исполнитель остановился.
    """
    statement = update(UploadedCheck).where(UploadedCheck.id == check_id)
    if expected_attempt is not None:
        statement = statement.where(
            UploadedCheck.status == STATUS_PROCESSING,
            UploadedCheck.attempts == expected_attempt,
        )
    result = session.execute(
        statement.values(
            status=STATUS_FAILED,
            finished_at=func.now(),
            next_attempt_at=None,
            error_code=str(code)[:64],
            error_message=message,
        )
    )
    return result.rowcount > 0


def requeue_stale(
    session: Session,
    timeout: timedelta | float,
    *,
    max_attempts: int = MAX_ATTEMPTS,
) -> StaleRecovery:
    """Возвращает в очередь задачи, зависшие в ``processing`` дольше ``timeout``.

    Задача, исчерпавшая ``max_attempts``, закрывается терминальным ``failed``
    с кодом ``timeout``; остальные получают статус ``queued`` и время
    следующей попытки, рассчитанное с экспоненциальной паузой.
    """
    if not isinstance(timeout, timedelta):
        timeout = timedelta(seconds=float(timeout))
    if timeout <= timedelta(0):
        raise ValueError("timeout должен быть положительным")

    deadline = func.now() - timeout
    statement = (
        select(UploadedCheck)
        .where(
            UploadedCheck.status == STATUS_PROCESSING,
            UploadedCheck.started_at.is_not(None),
            UploadedCheck.started_at < deadline,
        )
        .order_by(UploadedCheck.started_at)
        .with_for_update(skip_locked=True)
    )
    stale = session.scalars(statement).all()

    requeued: list[str] = []
    failed: list[str] = []
    for check in stale:
        attempts = check.attempts or 0
        if attempts >= max_attempts:
            check.status = STATUS_FAILED
            check.finished_at = func.now()
            check.next_attempt_at = None
            check.error_code = STALE_ERROR_CODE
            check.error_message = (
                f"Проверка не завершилась за отведённое время "
                f"и исчерпала {max_attempts} попытки обработки"
            )
            failed.append(check.id)
        else:
            check.status = STATUS_QUEUED
            check.stage = None
            check.started_at = None
            check.finished_at = None
            check.next_attempt_at = func.now() + retry_delay(attempts)
            requeued.append(check.id)

    session.flush()
    return StaleRecovery(requeued=tuple(requeued), failed=tuple(failed))
